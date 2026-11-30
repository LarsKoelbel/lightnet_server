import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lightnet.config import ConfigStore, ValidationError  # noqa: E402
from lightnet.updater import UpdateError, Updater, normalize_repo_url  # noqa: E402

HAVE_GIT = shutil.which("git") is not None


def rmtree(path):
    """rmtree that also removes git's read-only object files (Windows)."""
    import stat

    def onerror(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onerror=onerror)


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class UrlTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_repo_url("me/lightnet"), "https://github.com/me/lightnet")
        self.assertEqual(normalize_repo_url(""), "")
        with self.assertRaises(ValueError):
            normalize_repo_url("ftp://x")

    def test_branch_validation(self):
        d = tempfile.mkdtemp()
        try:
            s = ConfigStore(d)
            s.load()
            with self.assertRaises(ValidationError):
                s.update_settings({"update": {"branch": "a..b"}})
            s.update_settings({"update": {"branch": "release/1"}})
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(HAVE_GIT, "git not installed")
class UpdaterGitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.remote = os.path.join(self.tmp, "remote")
        self.install = os.path.join(self.tmp, "install")
        os.makedirs(self.remote)
        shutil.copytree(os.path.join(ROOT, "lightnet"), os.path.join(self.remote, "lightnet"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(os.path.join(ROOT, "run.py"), self.remote)
        git(self.remote, "init", "-q", "-b", "master")
        git(self.remote, "add", "-A")
        git(self.remote, "commit", "-q", "-m", "initial")
        git(self.tmp, "clone", "-q", self.remote, self.install)
        self.store = ConfigStore(os.path.join(self.tmp, "cfg"))
        self.store.load()
        self.restarted = threading.Event()
        self.up = Updater(self.store, self.install, live=True, restart=self.restarted.set)

    def tearDown(self):
        rmtree(self.tmp)

    def wait(self):
        for _ in range(600):
            j = self.up.job()
            if j and j["state"] != "running":
                return j
            time.sleep(0.05)
        self.fail("job did not finish")

    def remote_commit(self, msg, path="lightnet/CHANGELOG.txt", content=None):
        with open(os.path.join(self.remote, path), "a") as f:
            f.write(content if content is not None else msg + "\n")
        git(self.remote, "add", "-A")
        git(self.remote, "commit", "-q", "-m", msg)
        return git(self.remote, "rev-parse", "HEAD")

    def test_up_to_date(self):
        self.up.check()
        j = self.wait()
        self.assertEqual(j["state"], "ok", j)
        self.assertFalse(self.up.result["available"])

    def test_check_and_install(self):
        new = self.remote_commit("add changelog")
        self.up.check()
        self.wait()
        self.assertTrue(self.up.result["available"])
        self.assertEqual([c["subject"] for c in self.up.result["commits"]], ["add changelog"])
        self.up.install()
        j = self.wait()
        self.assertEqual(j["state"], "restarting", j)
        self.assertEqual(self.up.local_version(max_age=0)["sha"], new)
        self.assertTrue(self.restarted.wait(5))

    def test_broken_update_rolls_back(self):
        old = git(self.install, "rev-parse", "HEAD")
        self.remote_commit("break it", "lightnet/web.py", "\nthis is not python(\n")
        self.up.install()
        j = self.wait()
        self.assertEqual(j["state"], "error")
        self.assertIn("rolled back", j["message"])
        self.assertEqual(git(self.install, "rev-parse", "HEAD"), old)
        self.assertFalse(self.restarted.is_set())

    def test_config_only_refuses_install(self):
        up = Updater(self.store, self.install, live=False)
        with self.assertRaises(UpdateError):
            up.install()

    def test_not_a_clone(self):
        rmtree(os.path.join(self.install, ".git"))
        with self.assertRaises(UpdateError):
            self.up.install()


if __name__ == "__main__":
    unittest.main()
