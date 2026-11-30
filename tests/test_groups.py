import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet.config import ConfigStore, ValidationError  # noqa: E402
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402

MAC1, MAC2 = "00:0a:95:9d:68:16", "00:0a:95:9d:68:17"


class GroupStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.s = ConfigStore(self.dir)
        self.s.load()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_crud_and_device_assignment(self):
        foh = self.s.add_group({"name": "FOH", "color": "#F5A524"})
        self.assertEqual(foh["color"], "#f5a524")
        lights = self.s.add_group({"name": "Lights"})
        dev, _ = self.s.add_device({"mac": MAC1, "ip": "10.201.0.1", "group": foh["id"]})
        self.assertEqual(dev["group"], foh["id"])
        with self.assertRaises(ValidationError):
            self.s.add_device({"mac": MAC2, "ip": "10.201.0.2", "group": "nope"})
        self.s.update_group(foh["id"], {"name": "Front of house"})
        self.assertEqual(self.s.groups()[0]["name"], "Front of house")
        self.s.order_groups([lights["id"], foh["id"]])
        self.assertEqual([g["name"] for g in self.s.groups()], ["Lights", "Front of house"])
        with self.assertRaises(ValidationError):
            self.s.order_groups([lights["id"]])
        self.s.delete_group(foh["id"])
        self.assertEqual(self.s.devices()[0]["group"], "")

    def test_validation(self):
        self.s.add_group({"name": "FOH"})
        with self.assertRaises(ValidationError):
            self.s.add_group({"name": "foh"})       # names are unique (case-insensitive)
        with self.assertRaises(ValidationError):
            self.s.add_group({"name": "  "})
        with self.assertRaises(ValidationError):
            self.s.add_group({"name": "X", "color": "red"})

    def test_persist_and_old_configs(self):
        g = self.s.add_group({"name": "Video"})
        self.s.add_device({"mac": MAC1, "ip": "10.201.0.1", "group": g["id"]})
        s2 = ConfigStore(self.dir)
        s2.load()
        self.assertEqual(s2.groups()[0]["id"], g["id"])
        self.assertEqual(s2.devices()[0]["group"], g["id"])
        # a config from before groups existed loads fine
        d2 = tempfile.mkdtemp()
        try:
            with open(os.path.join(d2, "config.json"), "w") as f:
                json.dump({"devices": [{"mac": MAC1, "ip": "10.201.0.1"}]}, f)
            s3 = ConfigStore(d2)
            s3.load()
            self.assertEqual((s3.groups(), s3.devices()[0]["group"]), ([], ""))
        finally:
            shutil.rmtree(d2, ignore_errors=True)


class GroupApiTests(unittest.TestCase):
    def test_api(self):
        d = tempfile.mkdtemp()
        try:
            rt = Runtime(d, config_only=True)
            rt.start()
            c = create_app(rt).test_client()
            c.post("/api/login", json={"pin": "1234"})
            g = c.post("/api/groups", json={"name": "FOH"}).json
            self.assertEqual(c.get("/api/groups").json["groups"][0]["name"], "FOH")
            self.assertEqual(len(c.get("/api/groups").json["colors"]), 8)
            dev = c.post("/api/devices", json={"mac": MAC1}).json["device"]
            r = c.post("/api/devices/bulk", json={"ids": [dev["id"]], "action": "set",
                                                   "values": {"group": g["id"]}})
            self.assertEqual(r.json["done"], 1)
            self.assertEqual(c.get("/api/devices").json[0]["group"], g["id"])
            self.assertEqual(c.post("/api/groups", json={"name": "foh"}).status_code, 400)
            self.assertEqual(c.put("/api/groups/" + g["id"], json={"color": "#3ccf7a"}).status_code, 200)
            self.assertEqual(c.delete("/api/groups/" + g["id"], json={}).status_code, 200)
            self.assertEqual(c.get("/api/devices").json[0]["group"], "")
            self.assertEqual(c.delete("/api/groups/" + g["id"], json={}).status_code, 404)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
