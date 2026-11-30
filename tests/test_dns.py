import os
import random
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet.config import ConfigStore, ValidationError  # noqa: E402
from lightnet.dns import message as M  # noqa: E402
from lightnet.dns.querylog import QueryLog  # noqa: E402
from lightnet.dns.server import (DnsLogic, DnsService, Forwarder, clean_upstreams,  # noqa: E402
                                 ptr_to_ip)
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402

MAC1, MAC2 = "00:0a:95:9d:68:16", "00:0a:95:9d:68:17"


def query(name, qtype=M.A, qid=None, edns=None):
    qid = random.randint(0, 0xFFFF) if qid is None else qid
    msg = struct.pack("!HHHHHH", qid, M.RD, 1, 0, 0, 1 if edns else 0) + M.encode_name(name) \
        + struct.pack("!HH", qtype, 1)
    if edns:
        msg += b"\x00" + struct.pack("!HHIH", M.OPT, edns, 0, 0)
    return msg


def answer(resp):
    return M.describe_response(resp)


class FakeUpstream:
    """Tiny authoritative-ish upstream on localhost: every name -> 93.184.216.34 (TTL 300).
    'big.example' returns 40 A records (too large for plain 512-byte UDP)."""

    def __init__(self):
        for _ in range(50):  # same port number for UDP and TCP (may be reserved for TCP on Windows)
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.bind(("127.0.0.1", 0))
            self.port = self.sock.getsockname()[1]
            self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                self.tcp.bind(("127.0.0.1", self.port))
                break
            except OSError:
                self.sock.close()
                self.tcp.close()
        self.tcp.listen(4)
        self.count = 0
        self.stop = False
        threading.Thread(target=self._udp, daemon=True).start()
        threading.Thread(target=self._tcp, daemon=True).start()

    def reply(self, data, udp):
        q = M.parse_query(data)
        self.count += 1
        if q.qname == "nx.example":
            return M.build_response(q, M.NXDOMAIN, authoritative=False)
        n = 40 if q.qname == "big.example" else 1
        resp = M.build_response(q, M.NOERROR, [(M.A, 300, socket.inet_aton("93.184.216.%d" % (34 + i)))
                                              for i in range(n)], authoritative=False)
        if udp and len(resp) > q.udp_size:
            return M.truncated(q)
        return resp

    def _udp(self):
        while not self.stop:
            try:
                data, addr = self.sock.recvfrom(4096)
                self.sock.sendto(self.reply(data, True), addr)
            except OSError:
                return

    def _tcp(self):
        while not self.stop:
            try:
                c, _ = self.tcp.accept()
            except OSError:
                return
            with c:
                n = struct.unpack("!H", c.recv(2))[0]
                data = c.recv(n)
                r = self.reply(data, False)
                c.sendall(struct.pack("!H", len(r)) + r)

    def close(self):
        self.stop = True
        self.sock.close()
        self.tcp.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = ConfigStore(self.dir)
        self.store.load()
        self.foh, _ = self.store.add_device({"mac": MAC1, "ip": "10.201.0.1", "hostname": "foh",
                                             "allow_internet": True})
        self.node, _ = self.store.add_device({"mac": MAC2, "ip": "10.201.0.2", "hostname": "node",
                                              "allow_internet": False})
        self.store.update_settings({"dns": {"extra_records": [{"name": "alias", "ip": "10.0.5.5"},
                                                              {"name": "files.venue.lan", "ip": "10.0.5.6"}]}})
        self.up = FakeUpstream()
        self.online = True
        self.fwd = Forwarder(lambda: ["127.0.0.1"], lambda: self.online, port=self.up.port)
        self.qlog = QueryLog(None)

        def access(ip):
            d = next((d for d in self.store.devices() if d["ip"] == ip), None)
            return bool(d and d["allow_internet"])
        self.logic = DnsLogic(self.store, self.fwd, self.qlog, access)

    def tearDown(self):
        self.up.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def ask(self, name, qtype=M.A, client="10.201.0.1", **kw):
        q = query(name, qtype, **kw)
        r = self.logic.resolve(q, client)
        self.assertEqual(r[:2], q[:2])  # id echoed
        return r


class LocalTests(Base):
    def test_hostnames(self):
        a = answer(self.ask("foh.internal"))
        self.assertEqual((a["rcode"], a["answers"][0]["data"]), ("NOERROR", "10.201.0.1"))
        self.assertTrue(a["authoritative"])
        self.assertEqual(answer(self.ask("FOH"))["answers"][0]["data"], "10.201.0.1")
        self.assertEqual(answer(self.ask("lightnet.internal"))["answers"][0]["data"], "10.0.0.2")
        self.assertEqual(answer(self.ask("alias"))["answers"][0]["data"], "10.0.5.5")
        self.assertEqual(answer(self.ask("files.venue.lan"))["answers"][0]["data"], "10.0.5.6")

    def test_nodata_and_nxdomain(self):
        a = answer(self.ask("foh.internal", M.AAAA))
        self.assertEqual((a["rcode"], a["answers"]), ("NOERROR", []))
        self.assertEqual(answer(self.ask("nope.internal"))["rcode"], "NXDOMAIN")
        self.assertEqual(answer(self.ask("wpad"))["rcode"], "NXDOMAIN")  # single label never forwarded
        self.assertEqual(self.up.count, 0)

    def test_bare_names_off(self):
        self.store.update_settings({"dns": {"resolve_bare_names": False}})
        self.assertEqual(answer(self.ask("foh"))["rcode"], "NXDOMAIN")

    def test_reverse(self):
        a = answer(self.ask("1.0.201.10.in-addr.arpa", M.PTR))
        self.assertEqual(a["answers"][0]["data"], "foh.internal")
        self.assertEqual(answer(self.ask("9.9.168.192.in-addr.arpa", M.PTR))["rcode"], "NXDOMAIN")
        self.assertEqual(self.up.count, 0)
        self.assertEqual(ptr_to_ip("4.3.2.1.in-addr.arpa"), "1.2.3.4")

    def test_hostname_change_applies(self):
        self.store.update_device(self.foh["id"], {"hostname": "desk"})
        self.assertEqual(answer(self.ask("desk"))["answers"][0]["data"], "10.201.0.1")
        self.assertEqual(answer(self.ask("foh"))["rcode"], "NXDOMAIN")

    def test_malformed(self):
        self.assertIsNone(self.logic.resolve(b"\x01", "10.201.0.1"))
        r = self.logic.resolve(b"\x12\x34" + b"\x00" * 4 + b"\xff", "10.201.0.1")
        self.assertEqual(struct.unpack("!H", r[:2])[0], 0x1234)


class ForwardTests(Base):
    def test_forward_and_cache(self):
        a = answer(self.ask("example.com"))
        self.assertEqual(a["answers"][0]["data"], "93.184.216.34")
        self.assertEqual(self.up.count, 1)
        time.sleep(1.1)
        b = answer(self.ask("example.com"))
        self.assertEqual(self.up.count, 1)  # from cache
        self.assertLess(b["answers"][0]["ttl"], 300)  # aged
        self.assertEqual(self.logic.stats["cached"], 1)

    def test_negative_answers_relayed(self):
        self.assertEqual(answer(self.ask("nx.example"))["rcode"], "NXDOMAIN")

    def test_blocked_device_refused_and_logged(self):
        a = answer(self.ask("whatsapp.net", client="10.201.0.2"))
        self.assertEqual(a["rcode"], "REFUSED")
        self.assertEqual(self.up.count, 0)
        top = self.qlog.top("dev:%s" % self.node["id"])
        self.assertEqual((top[0]["name"], top[0]["blocked"]), ("whatsapp.net", 1))
        self.store.update_settings({"dns": {"forward_for_blocked": True}})
        self.assertEqual(answer(self.ask("whatsapp.net", client="10.201.0.2"))["rcode"], "NOERROR")

    def test_offline_fails_fast(self):
        self.online = False
        t = time.time()
        self.assertEqual(answer(self.ask("example.org"))["rcode"], "SERVFAIL")
        self.assertLess(time.time() - t, 0.5)
        self.assertEqual(self.up.count, 0)

    def test_upstream_dead(self):
        self.fwd.upstreams_fn = lambda: ["127.0.0.1"]
        self.fwd.port = 9  # nothing listens there
        self.assertEqual(answer(self.ask("example.net"))["rcode"], "SERVFAIL")

    def test_large_answer_truncated_then_tcp(self):
        q = query("big.example")
        r = self.logic.resolve(q, "10.201.0.1", udp=True)
        self.assertTrue(struct.unpack("!H", r[2:4])[0] & M.TC)   # client must retry with TCP
        r = self.logic.resolve(q, "10.201.0.1", udp=False)
        self.assertEqual(len(answer(r)["answers"]), 40)
        # EDNS client with a big buffer gets it over UDP
        r = self.logic.resolve(query("big.example", edns=4096), "10.201.0.1", udp=True)
        self.assertEqual(len(answer(r)["answers"]), 40)

    def test_query_log(self):
        self.ask("example.com")
        self.ask("foh")
        recent = self.qlog.recent()
        self.assertEqual([r["result"] for r in recent], ["local", "forwarded"])
        self.assertEqual(recent[0]["label"], "foh")
        names = [r["name"] for r in self.qlog.top("dev:%s" % self.foh["id"])]
        self.assertEqual(names, ["example.com"])  # local names are not counted as internet use

    def test_clean_upstreams(self):
        self.assertEqual(clean_upstreams(["127.0.0.53", "10.0.0.2", "192.168.5.1", "fe80::1",
                                          "192.168.5.1"], {"10.0.0.2"}), ["192.168.5.1"])


class ServiceSocketTests(Base):
    def test_udp_and_tcp(self):
        port = random.randint(20000, 40000)
        svc = DnsService(self.store, self.logic, port=port)
        svc.start()
        try:
            self.assertEqual(svc.state, "running", svc.detail)
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(3)
            s.sendto(query("foh.internal"), ("127.0.0.1", port))
            self.assertEqual(answer(s.recv(4096))["answers"][0]["data"], "10.201.0.1")
            s.close()
            with socket.create_connection(("127.0.0.1", port), timeout=3) as c:
                # 127.0.0.1 is not in the device list: local names yes, internet names refused
                for name, rcode in (("node.internal", "NOERROR"), ("example.com", "REFUSED")):
                    q = query(name)
                    c.sendall(struct.pack("!H", len(q)) + q)
                    n = struct.unpack("!H", c.recv(2))[0]
                    data = b""
                    while len(data) < n:
                        data += c.recv(n - len(data))
                    self.assertEqual(answer(data)["rcode"], rcode)
        finally:
            svc.stop()
        self.assertEqual(svc.state, "stopped")


class ConfigAndWebTests(unittest.TestCase):
    def test_record_validation(self):
        d = tempfile.mkdtemp()
        try:
            s = ConfigStore(d)
            s.load()
            with self.assertRaises(ValidationError):
                s.update_settings({"dns": {"extra_records": [{"name": "bad name", "ip": "10.0.0.9"}]}})
            with self.assertRaises(ValidationError):
                s.update_settings({"dns": {"extra_records": [{"name": "a", "ip": "10.0.0.9"},
                                                             {"name": "A", "ip": "10.0.0.8"}]}})
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_test_endpoint_config_only(self):
        d = tempfile.mkdtemp()
        try:
            rt = Runtime(d, config_only=True)
            rt.start()
            c = create_app(rt).test_client()
            c.post("/api/login", json={"pin": "1234"})
            c.post("/api/devices", json={"mac": MAC1, "hostname": "foh"})
            r = c.post("/api/dns/test", json={"name": "foh"}).json
            self.assertEqual(r["answers"][0]["data"], "10.201.0.1")
            r = c.post("/api/dns/test", json={"name": "10.201.0.1", "type": "PTR"}).json
            self.assertEqual(r["answers"][0]["data"], "foh.internal")
            r = c.post("/api/dns/test", json={"name": "example.com"}).json
            self.assertEqual(r["rcode"], "SERVFAIL")
            self.assertTrue(r["local_only"])
            info = c.get("/api/dns").json
            self.assertEqual(info["status"]["state"], "config_only")
            self.assertIn("lightnet.internal", [x["name"] for x in info["records"]])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
