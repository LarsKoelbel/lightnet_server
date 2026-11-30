import json
import os
import shutil
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet.config import ConfigStore, ValidationError, validate_config  # noqa: E402
from lightnet.dhcp import packet as P  # noqa: E402
from lightnet.dhcp.leases import LeaseStore  # noqa: E402
from lightnet.dhcp.server import DhcpLogic, free_addresses  # noqa: E402
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402

MAC1 = "00:0a:95:9d:68:16"
MAC2 = "00:0a:95:9d:68:17"


def make_req(msg, mac=MAC1, xid=0x1234, ciaddr="0.0.0.0", requested=None, server_id=None,
             hostname=None):
    p = P.DhcpPacket()
    p.xid = xid
    p.chaddr = bytes.fromhex(mac.replace(":", ""))
    p.ciaddr = ciaddr
    p.options[P.OPT_MSG_TYPE] = bytes((msg,))
    if requested:
        p.set_ip(P.OPT_REQUESTED_IP, requested)
    if server_id:
        p.set_ip(P.OPT_SERVER_ID, server_id)
    if hostname:
        p.set_str(P.OPT_HOSTNAME, hostname)
    # round-trip through bytes so the parser is exercised too
    return P.DhcpPacket.parse(p.build())


class TmpDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class ConfigTests(TmpDir):
    def test_defaults_created_and_reloaded(self):
        s = ConfigStore(self.dir)
        s.load()
        self.assertTrue(os.path.exists(os.path.join(self.dir, "config.json")))
        s.add_device({"mac": "00-0A-95-9D-68-16", "ip": "10.201.0.5"})
        s2 = ConfigStore(self.dir)
        s2.load()
        self.assertEqual(s2.devices()[0]["mac"], MAC1)

    def test_duplicates_rejected(self):
        s = ConfigStore(self.dir)
        s.load()
        s.add_device({"mac": MAC1, "ip": "10.201.0.5", "hostname": "foh"})
        with self.assertRaises(ValidationError):
            s.add_device({"mac": MAC1, "ip": "10.201.0.6"})
        with self.assertRaises(ValidationError):
            s.add_device({"mac": MAC2, "ip": "10.201.0.5"})
        with self.assertRaises(ValidationError):
            s.add_device({"mac": MAC2, "ip": "10.201.0.6", "hostname": "FOH"})
        with self.assertRaises(ValidationError):
            s.add_device({"mac": MAC2, "ip": "10.0.0.2"})  # server address

    def test_ip_outside_pool_and_subnet_warns(self):
        s = ConfigStore(self.dir)
        s.load()
        _, w = s.add_device({"mac": MAC1, "ip": "10.0.0.50"})
        self.assertTrue(any("outside the DHCP pool" in x for x in w))
        _, w = s.add_device({"mac": MAC2, "ip": "192.168.1.5"})
        self.assertTrue(any("outside the lighting network" in x for x in w))

    def test_device_overrides(self):
        s = ConfigStore(self.dir)
        s.load()
        d, _ = s.add_device({"mac": MAC1, "ip": "10.201.0.5", "gateway": "none",
                             "dns_servers": "10.0.0.9, 10.0.0.10", "lease_time": 600})
        self.assertEqual(d["gateway"], "")
        self.assertEqual(d["dns_servers"], ["10.0.0.9", "10.0.0.10"])
        self.assertEqual(d["lease_time"], 600)
        d, _ = s.update_device(d["id"], {"gateway": None, "lease_time": None})
        self.assertIsNone(d["gateway"])
        self.assertIsNone(d["lease_time"])

    def test_settings_validation(self):
        s = ConfigStore(self.dir)
        s.load()
        with self.assertRaises(ValidationError):
            s.update_settings({"dhcp": {"pool_start": "10.201.1.0", "pool_end": "10.201.0.0"}})
        with self.assertRaises(ValidationError):
            s.update_settings({"web": {"pin": "12"}})
        with self.assertRaises(ValidationError):
            s.update_settings({"dhcp": {"bogus": 1}})
        s.update_settings({"dhcp": {"lease_time": 3600}})
        self.assertEqual(s.section("dhcp")["lease_time"], 3600)

    def test_corrupt_config_recovers(self):
        with open(os.path.join(self.dir, "config.json"), "w") as f:
            f.write("{ not json")
        s = ConfigStore(self.dir)
        s.load()
        self.assertEqual(s.devices(), [])
        self.assertTrue(any(n.startswith("config.json.broken") for n in os.listdir(self.dir)))

    def test_import_roundtrip(self):
        s = ConfigStore(self.dir)
        s.load()
        s.add_device({"mac": MAC1, "ip": "10.201.0.5", "tags": ["a", "b"]})
        data = s.get()
        cfg = validate_config(json.loads(json.dumps(data)))
        self.assertEqual(cfg, data)


class PoolTests(unittest.TestCase):
    def test_free_addresses_skip_rules(self):
        cfg = validate_config({"dhcp": {
            "pool_start": "10.201.0.254", "pool_end": "10.201.1.3",
            "excluded_ranges": [{"start": "10.201.1.1", "end": "10.201.1.1"}]},
            "devices": [{"mac": MAC1, "ip": "10.201.0.254"}]})
        self.assertEqual(list(free_addresses(cfg)), ["10.201.1.2", "10.201.1.3"])
        self.assertEqual(list(free_addresses(cfg, {"10.201.1.2"})), ["10.201.1.3"])


class DhcpLogicTests(TmpDir):
    def setUp(self):
        super().setUp()
        self.store = ConfigStore(self.dir)
        self.store.load()
        self.leases = LeaseStore(None)
        self.in_use = set()
        self.logic = DhcpLogic(self.store, self.leases, "b8:27:eb:00:00:01",
                               probe=lambda ip: ip in self.in_use)

    def dora(self, mac=MAC1, hostname=None):
        [(offer, dest)] = self.logic.handle(make_req(P.DISCOVER, mac, hostname=hostname))
        self.assertEqual(offer.msg_type, P.OFFER)
        self.assertEqual(dest, "255.255.255.255")
        [(ack, _)] = self.logic.handle(make_req(P.REQUEST, mac, requested=offer.yiaddr,
                                                server_id="10.0.0.2"))
        self.assertEqual(ack.msg_type, P.ACK)
        return P.DhcpPacket.parse(ack.build())

    def test_new_device_gets_registered_and_options(self):
        ack = self.dora(hostname="grandMA3")
        self.assertEqual(ack.yiaddr, "10.201.0.1")
        self.assertEqual(ack.opt_ip(P.OPT_SUBNET_MASK), "255.0.0.0")
        self.assertEqual(ack.opt_ip(P.OPT_ROUTER), "10.0.0.2")
        self.assertEqual(ack.opt_ip(P.OPT_DNS), "10.0.0.2")
        self.assertEqual(ack.opt_ip(P.OPT_SERVER_ID), "10.0.0.2")
        self.assertEqual(ack.opt_str(P.OPT_DOMAIN), "internal")
        lt = int.from_bytes(ack.options[P.OPT_LEASE_TIME], "big")
        self.assertEqual(lt, 43200)
        dev = self.store.device_by_mac(MAC1)
        self.assertEqual(dev["own_name"], "grandMA3")
        self.assertEqual(dev["source"], "dhcp")
        self.assertEqual(self.leases.get(MAC1)["state"], "bound")

    def test_same_mac_same_ip(self):
        a = self.dora(MAC1)
        b = self.dora(MAC2)
        self.assertNotEqual(a.yiaddr, b.yiaddr)
        self.assertEqual(self.dora(MAC1).yiaddr, a.yiaddr)

    def test_device_overrides_in_reply(self):
        self.store.add_device({"mac": MAC1, "ip": "10.5.5.5", "hostname": "foh", "gateway": "",
                               "dns_servers": ["1.1.1.1"], "lease_time": 300})
        ack = self.dora()
        self.assertEqual(ack.yiaddr, "10.5.5.5")
        self.assertNotIn(P.OPT_ROUTER, ack.options)
        self.assertEqual(ack.opt_ip(P.OPT_DNS), "1.1.1.1")
        self.assertEqual(ack.opt_str(P.OPT_HOSTNAME), "foh")
        self.assertEqual(int.from_bytes(ack.options[P.OPT_LEASE_TIME], "big"), 300)

    def test_offer_gateway_off(self):
        self.store.update_settings({"dhcp": {"offer_gateway": False}})
        ack = self.dora()
        self.assertNotIn(P.OPT_ROUTER, ack.options)

    def test_ip_change_naks_renewal(self):
        ack = self.dora()
        dev = self.store.device_by_mac(MAC1)
        self.store.update_device(dev["id"], {"ip": "10.0.50.1"})
        # renewing with old address -> NAK
        [(nak, dest)] = self.logic.handle(make_req(P.REQUEST, ciaddr=ack.yiaddr))
        self.assertEqual(nak.msg_type, P.NAK)
        self.assertEqual(dest, "255.255.255.255")
        # restart -> new address
        self.assertEqual(self.dora().yiaddr, "10.0.50.1")

    def test_renewal_is_unicast(self):
        ack = self.dora()
        [(r, dest)] = self.logic.handle(make_req(P.REQUEST, ciaddr=ack.yiaddr))
        self.assertEqual(r.msg_type, P.ACK)
        self.assertEqual(dest, ack.yiaddr)

    def test_unknown_devices_ignored_when_disabled(self):
        self.store.update_settings({"dhcp": {"serve_unknown": False}})
        self.assertEqual(self.logic.handle(make_req(P.DISCOVER)), [])
        self.assertIsNone(self.store.device_by_mac(MAC1))

    def test_dhcp_disabled_device_ignored(self):
        self.store.add_device({"mac": MAC1, "ip": "10.201.0.9", "dhcp_enabled": False})
        self.assertEqual(self.logic.handle(make_req(P.DISCOVER)), [])

    def test_other_server_selected(self):
        self.logic.handle(make_req(P.DISCOVER))
        self.assertEqual(self.logic.handle(make_req(P.REQUEST, requested="192.168.0.10",
                                                    server_id="192.168.0.1")), [])

    def test_conflict_probe_skips_address(self):
        self.in_use.add("10.201.0.1")
        self.assertEqual(self.dora().yiaddr, "10.201.0.2")
        self.assertIn("10.201.0.1", self.leases.conflicts())

    def test_decline_reassigns(self):
        ack = self.dora()
        self.logic.handle(make_req(P.DECLINE, requested=ack.yiaddr, server_id="10.0.0.2"))
        self.assertEqual(self.store.device_by_mac(MAC1)["ip"], "10.201.0.2")
        self.assertEqual(self.dora().yiaddr, "10.201.0.2")

    def test_pool_exhausted(self):
        self.store.update_settings({"dhcp": {"pool_start": "10.201.0.1", "pool_end": "10.201.0.1"}})
        self.dora(MAC1)
        self.assertEqual(self.logic.handle(make_req(P.DISCOVER, MAC2)), [])

    def test_release_and_inform(self):
        ack = self.dora()
        self.logic.handle(make_req(P.RELEASE, ciaddr=ack.yiaddr, server_id="10.0.0.2"))
        self.assertEqual(self.leases.get(MAC1)["state"], "released")
        [(r, dest)] = self.logic.handle(make_req(P.INFORM, ciaddr=ack.yiaddr))
        self.assertEqual(r.msg_type, P.ACK)
        self.assertNotIn(P.OPT_LEASE_TIME, r.options)

    def test_garbage_packet(self):
        with self.assertRaises(ValueError):
            P.DhcpPacket.parse(b"\x01" * 100)


class WebTests(TmpDir):
    def setUp(self):
        super().setUp()
        self.rt = Runtime(self.dir, config_only=True)
        self.rt.start()
        self.app = create_app(self.rt)
        self.c = self.app.test_client()

    def login(self, pin="1234"):
        return self.c.post("/api/login", json={"pin": pin})

    def test_auth_required(self):
        self.assertEqual(self.c.get("/api/status").status_code, 401)
        self.assertEqual(self.login("0000").status_code, 403)
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.c.get("/api/status").json["mode"], "config-only")

    def test_login_lockout(self):
        for _ in range(5):
            self.login("0000")
        self.assertEqual(self.login().status_code, 429)

    def test_device_crud(self):
        self.login()
        r = self.c.post("/api/devices", json={"mac": MAC1, "hostname": "foh"})
        self.assertEqual(r.status_code, 201, r.json)
        dev = r.json["device"]
        self.assertEqual(dev["ip"], "10.201.0.1")
        r = self.c.put("/api/devices/" + dev["id"], json={"ip": "10.0.0.1"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json["warnings"])
        lst = self.c.get("/api/devices").json
        self.assertEqual(lst[0]["effective"]["fqdn"], "foh.internal")
        self.assertEqual(lst[0]["effective"]["gateway"], "10.0.0.2")
        r = self.c.post("/api/devices", json={"mac": MAC1})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/devices/bulk", json={"ids": [dev["id"]], "action": "set",
                                                    "values": {"allow_internet": False},
                                                    "add_tags": ["console"]})
        self.assertEqual(r.json["done"], 1)
        d = self.c.get("/api/devices").json[0]
        self.assertFalse(d["allow_internet"])
        self.assertEqual(d["tags"], ["console"])
        self.assertEqual(self.c.delete("/api/devices/" + dev["id"], json={}).status_code, 200)
        self.assertEqual(self.c.get("/api/devices").json, [])

    def test_writes_need_json(self):
        self.login()
        r = self.c.post("/api/devices", data="mac=x")
        self.assertEqual(r.status_code, 415)

    def test_pin_change_keeps_own_session(self):
        self.login()
        r = self.c.put("/api/settings", json={"web": {"pin": "5678"}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get("/api/status").status_code, 200)
        other = self.app.test_client()
        self.assertEqual(other.post("/api/login", json={"pin": "1234"}).status_code, 403)

    def test_export_import_backup(self):
        self.login()
        self.c.post("/api/devices", json={"mac": MAC1})
        exported = json.loads(self.c.get("/api/config/export").data)
        self.c.delete("/api/devices/" + exported["devices"][0]["id"], json={})
        self.assertEqual(self.c.post("/api/config/import", json=exported).status_code, 200)
        self.assertEqual(len(self.c.get("/api/devices").json), 1)
        self.assertTrue(self.c.get("/api/backups").json)
        bad = dict(exported, dhcp={"pool_start": "nope"})
        self.assertEqual(self.c.post("/api/config/import", json=bad).status_code, 400)

    def test_static_ui(self):
        self.assertEqual(self.c.get("/").status_code, 200)
        self.assertEqual(self.c.get("/static/app.js").status_code, 200)


if __name__ == "__main__":
    unittest.main()
