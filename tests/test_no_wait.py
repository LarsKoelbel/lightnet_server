"""Unreachable or slow devices must never delay answers for others."""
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

from lightnet.config import ConfigStore  # noqa: E402
from lightnet.dhcp import packet as P  # noqa: E402
from lightnet.dhcp.leases import LeaseStore  # noqa: E402
from lightnet.dhcp.server import DhcpLogic, DhcpService  # noqa: E402
from lightnet.dns import message as M  # noqa: E402
from lightnet.dns.querylog import QueryLog  # noqa: E402
from lightnet.dns.server import DnsLogic, DnsService, Forwarder  # noqa: E402

KNOWN = "00:1b:21:00:00:01"


def discover(mac):
    p = P.DhcpPacket()
    p.xid = random.randint(0, 0xFFFFFFFF)
    p.chaddr = bytes.fromhex(mac.replace(":", ""))
    p.options[P.OPT_MSG_TYPE] = bytes((P.DISCOVER,))
    return P.DhcpPacket.parse(p.build())


class FakeSock:
    def __init__(self):
        self.sent = []  # (time, packet)
        self.lock = threading.Lock()

    def sendto(self, data, addr):
        with self.lock:
            self.sent.append((time.time(), P.DhcpPacket.parse(data)))


class DhcpNoWaitTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = ConfigStore(self.dir)
        self.store.load()
        self.store.add_device({"mac": KNOWN, "ip": "10.201.0.200"})
        self.probes = 0

        def slow_probe(ip):  # like an ARP probe of a free address: nobody answers, full timeout
            self.probes += 1
            time.sleep(0.4)
            return False

        self.svc = DhcpService(self.store, LeaseStore(None))
        self.sock = FakeSock()
        self.svc._setup_dispatch(DhcpLogic(self.store, self.svc.leases, None, slow_probe), self.sock)

    def tearDown(self):
        self.svc._pool.shutdown(wait=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_known_device_not_delayed_by_new_ones(self):
        new_macs = ["00:1b:21:10:00:%02x" % i for i in range(20)]
        for m in new_macs:                      # 20 new fixtures power up at the same moment
            self.svc._dispatch(discover(m))
        t0 = time.time()
        self.svc._dispatch(discover(KNOWN))     # ... and a known console asks right after
        known = [t for t, p in self.sock.sent if p.mac == KNOWN]
        self.assertEqual(len(known), 1)
        self.assertLess(known[0] - t0, 0.05)    # answered at once, not after 20 x 0.4 s

        self.svc._pool.shutdown(wait=True)      # all new devices still get an address ...
        offers = {p.mac: p.yiaddr for _, p in self.sock.sent if p.mac != KNOWN}
        self.assertEqual(sorted(offers), sorted(new_macs))
        self.assertEqual(len(set(offers.values())), 20)  # ... each a different one
        last = max(t for t, p in self.sock.sent)
        self.assertLess(last - t0, 3.0)         # in parallel: ~1 s instead of 8 s

    def test_retransmission_while_probing(self):
        m = "00:1b:21:20:00:01"
        for _ in range(5):
            self.svc._dispatch(discover(m))
        self.svc._pool.shutdown(wait=True)
        self.assertEqual(len([d for d in self.store.devices() if d["mac"] == m]), 1)
        self.assertEqual(len([p for _, p in self.sock.sent if p.mac == m]), 1)
        self.assertEqual(self.probes, 1)


def dns_query(name):
    return struct.pack("!HHHHHH", random.randint(0, 0xFFFF), M.RD, 1, 0, 0, 0) + M.encode_name(name) \
        + struct.pack("!HH", M.A, 1)


class DnsNoWaitTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = ConfigStore(self.dir)
        self.store.load()
        self.store.add_device({"mac": KNOWN, "ip": "10.201.0.200", "hostname": "foh"})
        # an upstream that swallows every query (internet link dead, not yet noticed)
        self.blackhole = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.blackhole.bind(("127.0.0.1", 0))
        fwd = Forwarder(lambda: ["127.0.0.1"], lambda: True, port=self.blackhole.getsockname()[1])
        self.logic = DnsLogic(self.store, fwd, QueryLog(None), lambda ip: True)
        self.port = random.randint(20000, 40000)
        self.svc = DnsService(self.store, self.logic, port=self.port)
        self.svc.start()
        self.assertEqual(self.svc.state, "running", self.svc.detail)

    def tearDown(self):
        self.svc.stop()
        self.blackhole.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def ask(self, name, timeout=5):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            t = time.time()
            s.sendto(dns_query(name), ("127.0.0.1", self.port))
            return M.describe_response(s.recv(4096)), time.time() - t
        finally:
            s.close()

    def test_local_names_not_delayed_by_dead_upstream(self):
        sockets = []
        for i in range(40):  # lots of internet lookups that will all hang for the timeout
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.sendto(dns_query("site%d.example.com" % i), ("127.0.0.1", self.port))
            sockets.append(s)
        time.sleep(0.1)
        r, took = self.ask("foh.internal")
        self.assertEqual(r["answers"][0]["data"], "10.201.0.200")
        self.assertLess(took, 0.3)
        for s in sockets:
            s.close()

    def test_fail_fast_after_upstream_stopped_answering(self):
        r, took = self.ask("first.example.com")
        self.assertEqual(r["rcode"], "SERVFAIL")  # the first one waits for the timeout ...
        r, took = self.ask("second.example.com")
        self.assertEqual(r["rcode"], "SERVFAIL")
        self.assertLess(took, 0.3)                 # ... the following ones fail at once


if __name__ == "__main__":
    unittest.main()
