import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet import connection, netutil  # noqa: E402
from lightnet.config import ConfigStore, ValidationError  # noqa: E402
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402


def dev(mac="00:1b:21:aa:bb:cc", own_name="", connection_=""):
    return {"mac": mac, "own_name": own_name, "connection": connection_}


class DetectTests(unittest.TestCase):
    def test_random_mac(self):
        self.assertTrue(netutil.is_random_mac("da:a1:19:22:33:44"))   # locally administered
        self.assertFalse(netutil.is_random_mac("00:1b:21:aa:bb:cc"))  # vendor (OUI) address

    def test_indicators(self):
        self.assertEqual(connection.detect(dev("da:a1:19:22:33:44"), None)[0], "wifi")
        self.assertEqual(connection.detect(dev(), {"vendor_class": "android-dhcp-14"})[0], "wifi")
        self.assertEqual(connection.detect(dev(own_name="Lars-iPad"), None)[0], "wifi")
        self.assertEqual(connection.detect(dev(own_name="grandMA3-onPC"), None), (None, ""))

    def test_effective(self):
        self.assertEqual(connection.effective(dev(), None)["source"], "default")
        self.assertEqual(connection.effective(dev(), None)["value"], "ethernet")
        e = connection.effective(dev("da:a1:19:22:33:44", connection_="ethernet"), None)
        self.assertEqual((e["value"], e["source"]), ("ethernet", "manual"))  # manual wins
        e = connection.effective(dev(connection_="wifi"), None)
        self.assertEqual((e["value"], e["source"]), ("wifi", "manual"))


class StoreAndApiTests(unittest.TestCase):
    def test_field_and_view(self):
        d = tempfile.mkdtemp()
        try:
            s = ConfigStore(d)
            s.load()
            with self.assertRaises(ValidationError):
                s.add_device({"mac": "00:1b:21:aa:bb:cc", "ip": "10.201.0.1", "connection": "radio"})
            rt = Runtime(os.path.join(d, "rt"), config_only=True)
            rt.start()
            c = create_app(rt).test_client()
            c.post("/api/login", json={"pin": "1234"})
            c.post("/api/devices", json={"mac": "da:a1:19:22:33:44"})
            c.post("/api/devices", json={"mac": "00:1b:21:aa:bb:cc"})
            views = {v["mac"]: v for v in c.get("/api/devices").json}
            self.assertEqual(views["da:a1:19:22:33:44"]["conn"]["value"], "wifi")
            self.assertEqual(views["00:1b:21:aa:bb:cc"]["conn"]["source"], "default")
            r = c.post("/api/devices/bulk", json={"ids": [views["00:1b:21:aa:bb:cc"]["id"]],
                                                   "action": "set", "values": {"connection": "wifi"}})
            self.assertEqual(r.json["done"], 1)
            views = {v["mac"]: v for v in c.get("/api/devices").json}
            self.assertEqual(views["00:1b:21:aa:bb:cc"]["conn"], {"value": "wifi", "source": "manual",
                                                                 "reason": "set manually"})
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
