import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet.config import ConfigStore, ValidationError  # noqa: E402
from lightnet.lan import LanManager, PROFILE  # noqa: E402
from lightnet.nm import Nmcli, NmError, split_terse  # noqa: E402
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402
from lightnet.wifi import WifiError, WifiManager  # noqa: E402


class FakeNm:
    """Minimal stateful stand-in for nmcli."""

    def __init__(self):
        self.calls = []
        self.conns = {}  # name -> dict(uuid, type, props, active, autoconnect, priority)
        self.wifi_password = "correct-horse"
        self.scan_rows = [
            "*:Venue:AA\\:BB\\:CC\\:00\\:00\\:01:70:WPA2:6:2437 MHz",
            " :Venue:AA\\:BB\\:CC\\:00\\:00\\:02:85:WPA2:36:5180 MHz",
            " :Open Cafe:AA\\:BB\\:CC\\:00\\:00\\:03:40::11:2462 MHz",
            " ::AA\\:BB\\:CC\\:00\\:00\\:04:30:WPA2:1:2412 MHz",
        ]
        self._n = 0

    def _uuid(self):
        self._n += 1
        return "uuid-%d" % self._n

    def _by(self, ident):
        for name, c in self.conns.items():
            if ident in (name, c["uuid"]):
                return name, c
        raise NmError("unknown connection '%s'" % ident)

    def __call__(self, args, timeout):
        self.calls.append(args)
        a = list(args)
        if a[:2] == ["--wait", a[1] if len(a) > 1 else ""]:
            a = a[2:]
        if a[:2] == ["radio", "wifi"]:
            return "enabled\n" if len(a) == 2 else ""
        if a[0] == "-t" and a[3:5] == ["connection", "show"]:
            return "".join("%s:%s:%s:%s:%d:%s:%s\n" % (
                n, c["uuid"], c["type"], "yes" if c["autoconnect"] else "no", c["priority"],
                "yes" if c["active"] else "no", c.get("device", "--")) for n, c in self.conns.items())
        if a[0] == "-g":
            _, c = self._by(a[-1])
            return c["props"].get(a[1], "") + "\n"
        if a[0] == "-t" and "device" in a and "show" in a:
            return ("GENERAL.STATE:100 (connected)\nGENERAL.CONNECTION:Venue\n"
                    "GENERAL.HWADDR:B8\\:27\\:EB\\:00\\:00\\:02\nIP4.ADDRESS[1]:192.168.5.20/24\n"
                    "IP4.GATEWAY:192.168.5.1\nIP4.DNS[1]:192.168.5.1\n")
        if a[0] == "-t" and "wifi" in a and "list" in a:
            return "\n".join(self.scan_rows) + "\n"
        if a[:2] == ["connection", "add"]:
            name = a[a.index("con-name") + 1]
            props = dict(zip(a[8::2], a[9::2]))
            self.conns[name] = {"uuid": self._uuid(), "type": "802-3-ethernet", "props": props,
                                "active": False, "autoconnect": True, "priority": 100}
            return ""
        if a[:2] == ["connection", "modify"]:
            rest = a[2:]
            if rest[0] == "uuid":
                rest = rest[1:]
            _, c = self._by(rest[0])
            c["props"].update(dict(zip(rest[1::2], rest[2::2])))
            return ""
        if a[:2] == ["connection", "up"]:
            ident = a[3] if a[2] == "uuid" else a[2]
            _, c = self._by(ident)
            c["active"] = True
            return ""
        if a[:2] == ["connection", "delete"]:
            name, _ = self._by(a[-1])
            del self.conns[name]
            return ""
        if a[:3] == ["device", "wifi", "connect"]:
            ssid = a[3]
            pw = a[a.index("password") + 1] if "password" in a else ""
            name = a[a.index("name") + 1]
            self.conns[name] = {"uuid": self._uuid(), "type": "802-11-wireless",
                                "props": {"802-11-wireless.ssid": ssid}, "active": False,
                                "autoconnect": True, "priority": 0}
            if pw != self.wifi_password:
                raise NmError("Connection activation failed: Secrets were required, but not provided.")
            for c in self.conns.values():
                if c["type"] == "802-11-wireless":
                    c["active"] = False
            self.conns[name]["active"] = True
            return ""
        if a[:2] == ["device", "disconnect"]:
            return ""
        raise NmError("fake nmcli: unhandled %r" % (args,))


class TmpDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class ParserTests(unittest.TestCase):
    def test_split_terse(self):
        self.assertEqual(split_terse("a:b\\:c:d\\\\e:"), ["a", "b:c", "d\\e", ""])

    def test_device_show(self):
        nm = Nmcli(FakeNm())
        d = nm.device_show("wlan0")
        self.assertEqual(d["state"], "connected")
        self.assertEqual(d["mac"], "b8:27:eb:00:00:02")
        self.assertEqual(d["addresses"], ["192.168.5.20/24"])
        self.assertEqual(d["dns"], ["192.168.5.1"])


class ConfigMigrationTests(TmpDir):
    def test_old_wifi_key_dropped(self):
        with open(os.path.join(self.dir, "config.json"), "w") as f:
            json.dump({"wifi": {"country": "AT", "wpa_supplicant_path": "/x"}}, f)
        s = ConfigStore(self.dir)
        s.load()
        self.assertEqual(s.section("wifi"), {"country": "AT"})

    def test_extra_addresses(self):
        s = ConfigStore(self.dir)
        s.load()
        s.update_settings({"network": {"extra_addresses": "2.0.0.10/8, 192.168.1.2/255.255.255.0"}})
        self.assertEqual(s.section("network")["extra_addresses"], ["2.0.0.10/8", "192.168.1.2/24"])
        with self.assertRaises(ValidationError):
            s.update_settings({"network": {"extra_addresses": ["2.0.0.10"]}})
        with self.assertRaises(ValidationError):
            s.update_settings({"network": {"wan_interface": "eth0"}})


class LanTests(TmpDir):
    def setUp(self):
        super().setUp()
        self.store = ConfigStore(self.dir)
        self.store.load()
        self.fake = FakeNm()
        self.lan = LanManager(self.store, Nmcli(self.fake), live=True)

    def test_ensure_creates_then_noop(self):
        self.assertTrue(self.lan.ensure())
        c = self.fake.conns[PROFILE]
        self.assertEqual(c["props"]["ipv4.addresses"], "10.0.0.2/8")
        self.assertEqual(c["props"]["ipv4.never-default"], "yes")
        self.assertTrue(c["active"])
        self.assertFalse(self.lan.ensure())

    def test_not_live_does_nothing(self):
        lan = LanManager(self.store, Nmcli(self.fake), live=False)
        self.assertFalse(lan.ensure())
        self.assertEqual(self.fake.calls, [])

    def test_apply_with_rollback(self):
        self.lan.ensure()
        res = self.lan.apply({"server_ip": "10.0.0.5", "extra_addresses": ["2.0.0.5/8"]})
        self.assertEqual(res["pending"]["new_ip"], "10.0.0.5")
        self.assertEqual(self.store.section("dhcp")["gateway"], "10.0.0.5")
        self.assertEqual(self.store.section("dhcp")["dns_servers"], ["10.0.0.5"])
        self.lan.ensure()
        self.assertEqual(self.fake.conns[PROFILE]["props"]["ipv4.addresses"], "10.0.0.5/8,2.0.0.5/8")
        self.assertTrue(self.lan.revert())
        self.assertEqual(self.store.section("network")["server_ip"], "10.0.0.2")
        self.assertEqual(self.store.section("network")["extra_addresses"], [])
        self.assertEqual(self.store.section("dhcp")["gateway"], "10.0.0.2")
        self.assertIsNone(self.lan.pending())

    def test_confirm(self):
        self.lan.apply({"server_ip": "10.0.0.5"})
        self.assertTrue(self.lan.confirm())
        self.assertIsNone(self.lan.pending())
        self.assertEqual(self.store.section("network")["server_ip"], "10.0.0.5")

    def test_non_address_change_needs_no_confirm(self):
        res = self.lan.apply({"wan_interface": "wlan1"})
        self.assertIsNone(res["pending"])

    def test_invalid_rejected_without_pending(self):
        with self.assertRaises(ValidationError):
            self.lan.apply({"server_ip": "999.1.1.1"})
        self.assertIsNone(self.lan.pending())


class WifiTests(TmpDir):
    def setUp(self):
        super().setUp()
        self.store = ConfigStore(self.dir)
        self.store.load()
        self.fake = FakeNm()
        self.wifi = WifiManager(self.store, Nmcli(self.fake), live=True)

    def wait_job(self):
        for _ in range(200):
            j = self.wifi.job()
            if j and j["state"] != "running":
                return j
            time.sleep(0.01)
        self.fail("job did not finish")

    def test_scan_groups_by_ssid(self):
        nets = self.wifi.scan()
        self.assertEqual([n["ssid"] for n in nets], ["Venue", "Open Cafe"])
        self.assertTrue(nets[0]["in_use"])
        self.assertEqual(nets[0]["signal"], 85)
        self.assertEqual(nets[0]["bands"], ["2.4 GHz", "5 GHz"])
        self.assertEqual(nets[1]["security"], "")

    def test_connect_ok_and_saved(self):
        self.wifi.connect("Venue", "correct-horse")
        self.assertEqual(self.wait_job()["state"], "ok")
        saved = self.wifi.saved()
        self.assertEqual(saved[0]["ssid"], "Venue")
        self.assertTrue(saved[0]["active"])
        flat = " ".join(" ".join(c) for c in self.fake.calls)
        self.assertIn("ifname wlan0", flat)

    def test_wrong_password_cleans_up(self):
        self.wifi.connect("Venue", "wrong-password")
        j = self.wait_job()
        self.assertEqual(j["state"], "error")
        self.assertIn("wrong password", j["message"])
        self.assertEqual(self.wifi.saved(), [])

    def test_validation(self):
        with self.assertRaises(WifiError):
            self.wifi.connect("Venue", "short")
        with self.assertRaises(WifiError):
            self.wifi.connect("x" * 33, "")

    def test_cannot_touch_ethernet_profile(self):
        LanManager(self.store, Nmcli(self.fake), live=True).ensure()
        uuid = self.fake.conns[PROFILE]["uuid"]
        with self.assertRaises(WifiError):
            self.wifi.forget(uuid)
        self.assertIn(PROFILE, self.fake.conns)

    def test_config_only_unavailable(self):
        w = WifiManager(self.store, Nmcli(self.fake), live=False)
        self.assertFalse(w.status()["available"])
        with self.assertRaises(WifiError):
            w.scan()


class WebNetworkTests(TmpDir):
    def test_config_only_network_and_wifi(self):
        rt = Runtime(self.dir, config_only=True, nm=Nmcli(FakeNm()))
        rt.start()
        c = create_app(rt).test_client()
        c.post("/api/login", json={"pin": "1234"})
        r = c.post("/api/network/apply", json={"server_ip": "10.0.0.7"})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertIsNone(r.json["pending"])
        self.assertEqual(rt.store.section("network")["server_ip"], "10.0.0.7")
        self.assertEqual(rt.store.section("dhcp")["gateway"], "10.0.0.7")
        self.assertFalse(c.get("/api/wifi").json["available"])
        self.assertEqual(c.post("/api/wifi/scan", json={}).status_code, 400)
        # generic settings endpoint routes network through the same path
        r = c.put("/api/settings", json={"network": {"server_ip": "10.0.0.8"}, "dns": {"ttl": 30}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(rt.store.section("network")["server_ip"], "10.0.0.8")
        self.assertEqual(rt.store.section("dns")["ttl"], 30)
        self.assertEqual(fake_calls(rt), [])


def fake_calls(rt):
    return rt.nm._runner.calls


if __name__ == "__main__":
    unittest.main()
