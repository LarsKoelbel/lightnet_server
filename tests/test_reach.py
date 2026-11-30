import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet.config import validate_config  # noqa: E402
from lightnet.reach import check_device  # noqa: E402
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402

MAC = "00:0a:95:9d:68:16"
OTHER = "00:0a:95:9d:68:99"


class CheckDeviceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = validate_config({"devices": [{"mac": MAC, "ip": "10.201.0.5"}]})
        self.dev = self.cfg["devices"][0]

    def run_check(self, ping, arp, dev=None):
        return check_device(self.cfg, dev or self.dev, ping_fn=lambda ip: ping,
                            arp_fn=lambda ip: arp)

    def test_ok(self):
        r = self.run_check((True, 1.4), MAC)
        self.assertEqual(r["status"], "ok")
        self.assertIn("1.4 ms", r["message"])

    def test_icmp_blocked_but_present(self):
        self.assertEqual(self.run_check((False, None), MAC)["status"], "present")

    def test_down(self):
        self.assertEqual(self.run_check((False, None), None)["status"], "down")

    def test_other_device_answers(self):
        r = self.run_check((True, 2.0), OTHER)
        self.assertEqual(r["status"], "conflict")
        self.assertIn(OTHER, r["message"])

    def test_outside_subnet_skips_arp(self):
        dev = dict(self.dev, ip="192.168.1.10")
        called = []
        r = check_device(self.cfg, dev, ping_fn=lambda ip: (True, 3.0),
                         arp_fn=lambda ip: called.append(ip))
        self.assertEqual(r["status"], "ok")
        self.assertFalse(r["arp_checked"])
        self.assertEqual(called, [])


class PingEndpointTests(unittest.TestCase):
    def test_refused_in_config_only(self):
        d = tempfile.mkdtemp()
        try:
            rt = Runtime(d, config_only=True)
            rt.start()
            c = create_app(rt).test_client()
            c.post("/api/login", json={"pin": "1234"})
            dev = c.post("/api/devices", json={"mac": MAC}).json["device"]
            r = c.post("/api/devices/%s/ping" % dev["id"], json={})
            self.assertEqual(r.status_code, 400)
            self.assertIn("config-only", r.json["error"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
