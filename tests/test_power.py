"""Shutdown / reboot from the web UI."""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet import power  # noqa: E402
from lightnet.power import Power, PowerError  # noqa: E402
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402


class Recorder:
    def __init__(self, fail=()):
        self.calls, self.fail, self.done = [], set(fail), threading.Event()

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd[0] in self.fail:
            return subprocess.CompletedProcess(cmd, 1, "", "%s: permission denied" % cmd[0])
        self.done.set()
        return subprocess.CompletedProcess(cmd, 0, "", "")


def which_all(name):
    return "/usr/bin/" + name


class PowerTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(power, "DELAY", 0.01)
        p.start()
        self.addCleanup(p.stop)

    def wait(self, pw):
        for t in threading.enumerate():
            if isinstance(t, threading.Timer):
                t.join(2)

    def test_shutdown_saves_first_then_systemctl(self):
        order = []
        rec = Recorder()
        pw = Power(True, flush=lambda: order.append("flush"),
                   run=lambda c: (order.append(c), rec(c))[1], which=which_all)
        pw.request("shutdown")
        self.assertEqual(pw.status()["state"], "shutdown")
        self.assertTrue(rec.done.wait(2))
        self.assertEqual(order, ["flush", ["systemctl", "poweroff"]])

    def test_reboot(self):
        rec = Recorder()
        Power(True, run=rec, which=which_all).request("reboot")
        self.assertTrue(rec.done.wait(2))
        self.assertEqual(rec.calls, [["systemctl", "reboot"]])

    def test_fallback_and_error(self):
        rec = Recorder(fail={"systemctl"})
        pw = Power(True, run=rec, which=which_all)
        pw.request("shutdown")
        self.assertTrue(rec.done.wait(2))
        self.assertEqual(rec.calls, [["systemctl", "poweroff"], ["shutdown", "-h", "now"]])

        rec = Recorder(fail={"systemctl", "shutdown"})
        pw = Power(True, run=rec, which=which_all)
        pw.request("shutdown")
        self.wait(pw)
        self.assertEqual(pw.status()["state"], "error")
        self.assertIn("permission denied", pw.status()["error"])

    def test_flush_failure_does_not_block(self):
        def bad_flush():
            raise OSError("disk full")
        rec = Recorder()
        Power(True, flush=bad_flush, run=rec, which=which_all).request("shutdown")
        self.assertTrue(rec.done.wait(2))

    def test_refusals(self):
        rec = Recorder()
        with self.assertRaises(PowerError):
            Power(False, run=rec, which=which_all).request("shutdown")  # never the dev PC
        with self.assertRaises(PowerError):
            Power(True, run=rec, which=which_all).request("format")
        with self.assertRaises(PowerError):
            Power(True, run=rec, which=lambda n: None).request("shutdown")
        pw = Power(True, run=rec, which=which_all)
        pw.request("shutdown")
        with self.assertRaises(PowerError):  # double click
            pw.request("reboot")
        self.wait(pw)
        self.assertEqual(rec.calls, [["systemctl", "poweroff"]])


class RestartTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(power, "DELAY", 0.01)
        p.start()
        self.addCleanup(p.stop)

    def test_restart_only_lightnet(self):
        done, rec = threading.Event(), Recorder()
        pw = Power(False, run=rec, which=which_all, restart=done.set)  # also in config-only mode
        self.assertTrue(pw.status()["can_restart"])
        pw.request("restart")
        self.assertTrue(done.wait(2))
        self.assertEqual(rec.calls, [])  # the machine is not touched
        self.assertEqual(pw.status()["state"], "restart")
        with self.assertRaises(PowerError):
            pw.request("restart")
        live = Power(True, run=rec, which=which_all, restart=lambda: None)
        live.request("restart")
        with self.assertRaises(PowerError):  # no shutdown while restarting
            live.request("shutdown")
        self.assertEqual(rec.calls, [])

    def test_restart_unavailable(self):
        pw = Power(True)
        self.assertFalse(pw.status()["can_restart"])
        with self.assertRaises(PowerError):
            pw.request("restart")

    def test_instance_changes_per_start(self):
        self.assertNotEqual(Power(True).status()["instance"], Power(True).status()["instance"])


class PowerApiTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.rt = Runtime(self.dir, config_only=True)
        self.rt.start()
        self.c = create_app(self.rt).test_client()

    def tearDown(self):
        self.rt.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_api(self):
        self.assertEqual(self.c.post("/api/system/power", json={"action": "shutdown"}).status_code, 401)
        self.c.post("/api/login", json={"pin": "1234"})
        r = self.c.post("/api/system/power", json={"action": "shutdown"})
        self.assertEqual(r.status_code, 409)  # config-only: refused
        self.assertIn("config-only", r.json["error"])
        self.assertEqual(self.c.get("/api/system/power").json["state"], "idle")

        rec = Recorder()
        self.rt.power = Power(True, run=rec, which=which_all)
        with mock.patch.object(power, "DELAY", 0.01):
            r = self.c.post("/api/system/power", json={"action": "reboot"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(rec.done.wait(2))
        self.assertEqual(rec.calls, [["systemctl", "reboot"]])
        self.assertEqual(self.c.get("/api/system/power").json["state"], "reboot")


if __name__ == "__main__":
    unittest.main()
