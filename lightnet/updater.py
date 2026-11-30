"""Self-update from a git repository (the install directory is a `git clone`).

check:   ask the remote for the newest commit of the branch (and fetch it for the changelog)
install: fetch -> reset --hard to the new commit -> self-test the new code in a separate
         python process -> restart. If the self-test fails, the previous commit is restored.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from .config import ConfigStore
from .events import events

GIT_TIMEOUT = 90
AUTO_CHECK_INTERVAL = 6 * 3600
SELF_TEST = "import lightnet.web, lightnet.runtime, lightnet.dhcp.server; print('ok')"


class UpdateError(Exception):
    pass


def normalize_repo_url(url: str) -> str:
    """'owner/repo' -> https://github.com/owner/repo.git; https URLs are kept."""
    url = (url or "").strip()
    if not url:
        return ""
    if re.match(r"^[\w.-]+/[\w.-]+$", url):
        url = "https://github.com/%s" % url
    if not re.match(r"^https?://[^\s]+$", url):
        raise ValueError("repository must be an https URL (or owner/repo for GitHub)")
    return url


class Updater:
    def __init__(self, store: ConfigStore, install_dir: str, live: bool, restart=None):
        self.store = store
        self.dir = os.path.abspath(install_dir)
        self.live = live
        self.restart = restart  # callable that restarts the process (set by run.py)
        self._lock = threading.Lock()
        self._job = None
        self._stop = threading.Event()
        self._local_cache = (0.0, None)
        self.result = {"available": None, "checked_at": None, "remote_sha": None,
                       "commits": [], "error": ""}

    # -- git helpers -----------------------------------------------------------
    def git_available(self) -> bool:
        return shutil.which("git") is not None

    def is_repo(self) -> bool:
        return os.path.isdir(os.path.join(self.dir, ".git"))

    def _git(self, *args, auth=False, timeout=GIT_TIMEOUT) -> str:
        cmd = ["git", "-c", "safe.directory=%s" % self.dir.replace("\\", "/")]
        token = self.store.section("update")["token"]
        if auth and token:
            basic = base64.b64encode(("x-access-token:%s" % token).encode()).decode()
            cmd += ["-c", "http.extraHeader=Authorization: Basic %s" % basic]
        cmd += list(args)
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        try:
            p = subprocess.run(cmd, cwd=self.dir, capture_output=True, text=True,
                               timeout=timeout, env=env)
        except FileNotFoundError:
            raise UpdateError("git is not installed (sudo apt install git)")
        except subprocess.TimeoutExpired:
            raise UpdateError("git %s timed out (no internet?)" % args[0])
        if p.returncode != 0:
            msg = (p.stderr or p.stdout).strip().splitlines()
            raise UpdateError("git %s failed: %s" % (args[0], msg[-1] if msg else p.returncode))
        return p.stdout

    def repo_url(self) -> str:
        url = self.store.section("update")["repo_url"]
        if url:
            return url
        if self.is_repo():
            try:
                return self._git("remote", "get-url", "origin").strip()
            except UpdateError:
                pass
        return ""

    def _branch(self):
        return self.store.section("update")["branch"]

    def local_version(self, max_age=60.0):
        """Installed commit (cached: the status endpoint is polled often)."""
        ts_cached, cached = self._local_cache
        if time.time() - ts_cached < max_age:
            return dict(cached) if cached else None
        info = None
        if self.is_repo() and self.git_available():
            try:
                out = self._git("log", "-1", "--format=%H%x1f%ct%x1f%s").strip()
                sha, ts, subject = (out.split("\x1f") + ["", "", ""])[:3]
                info = {"sha": sha, "time": int(ts) if ts.isdigit() else None, "subject": subject}
            except UpdateError:
                pass
        self._local_cache = (time.time(), info)
        return dict(info) if info else None

    def _local_changes(self) -> list:
        out = self._git("status", "--porcelain", "--untracked-files=no")
        return [line[3:] for line in out.splitlines() if line.strip()]

    def _remote_sha(self) -> str:
        url = self.repo_url()
        if not url:
            raise UpdateError("no repository URL configured (Settings > Software update)")
        out = self._git("ls-remote", url, "refs/heads/%s" % self._branch(), auth=True)
        if not out.strip():
            raise UpdateError("branch '%s' not found in %s" % (self._branch(), url))
        return out.split()[0]

    def _fetch(self) -> str:
        self._git("fetch", "--quiet", self.repo_url(), self._branch(), auth=True)
        return self._git("rev-parse", "FETCH_HEAD").strip()

    def _commits_between(self, old, new) -> list:
        rng = "%s..%s" % (old, new) if old else new
        out = self._git("log", "-n", "50", "--format=%H%x1f%an%x1f%ct%x1f%s", rng)
        commits = []
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                commits.append({"sha": parts[0], "author": parts[1],
                                "time": int(parts[2]) if parts[2].isdigit() else None,
                                "subject": parts[3]})
        return commits

    # -- status ---------------------------------------------------------------
    def status(self) -> dict:
        local = self.local_version()
        return {
            "live": self.live,
            "install_dir": self.dir,
            "git": self.git_available(),
            "is_repo": self.is_repo(),
            "repo_url": self.repo_url() if self.git_available() else "",
            "branch": self._branch(),
            "local": local,
            "job": self.job(),
            **self.result,
        }

    def job(self):
        with self._lock:
            return dict(self._job, log=list(self._job["log"])) if self._job else None

    def _start(self, kind, target):
        with self._lock:
            if self._job and self._job["state"] == "running":
                raise UpdateError("an update job is already running")
            self._job = {"kind": kind, "state": "running", "log": [], "started": time.time(),
                         "message": ""}
        threading.Thread(target=self._run_job, args=(target,), name="update", daemon=True).start()
        return self.job()

    def _log(self, msg):
        with self._lock:
            self._job["log"].append(msg)

    def _finish(self, state, message):
        with self._lock:
            self._job.update(state=state, message=message, finished=time.time())

    def _run_job(self, target):
        try:
            target()
        except UpdateError as e:
            self.result["error"] = str(e)
            self._finish("error", str(e))
            events.add("update", str(e), "error")
        except Exception as e:  # never kill the server
            self._finish("error", "unexpected error: %s" % e)
            events.add("update", "unexpected error: %s" % e, "error")

    # -- check ----------------------------------------------------------------
    def check(self):
        return self._start("check", self._do_check)

    def _do_check(self):
        self._log("asking %s for the newest commit on '%s'" % (self.repo_url() or "?", self._branch()))
        remote = self._remote_sha()
        local = self.local_version(max_age=0)
        available = not local or local["sha"] != remote
        commits = []
        if available and self.live and self.is_repo():
            self._log("downloading changes")
            fetched = self._fetch()
            commits = self._commits_between(local["sha"] if local else None, fetched)
            if local and not commits:
                # the local checkout already contains everything on the remote branch
                available = False
        self.result.update(available=available, remote_sha=remote, commits=commits,
                           checked_at=time.time(), error="")
        msg = ("update available: %d new commit(s)" % len(commits) if commits else "update available") \
            if available else "up to date"
        self._finish("ok", msg)
        events.add("update", msg)

    # -- install --------------------------------------------------------------
    def install(self):
        if not self.live:
            raise UpdateError("updates are only installed on the server itself (not in config-only mode)")
        if not self.is_repo():
            raise UpdateError("%s is not a git checkout - install with 'git clone' (see README)" % self.dir)
        return self._start("install", self._do_install)

    def _do_install(self):
        old = self.local_version(max_age=0)
        old_sha = old["sha"] if old else None
        changed = self._local_changes()
        if changed:
            self._log("local changes will be overwritten: %s" % ", ".join(changed))
        self._log("fetching %s (%s)" % (self.repo_url(), self._branch()))
        new_sha = self._fetch()
        if new_sha == old_sha:
            self.result.update(available=False, commits=[], checked_at=time.time())
            self._finish("ok", "already up to date")
            return
        self._log("installing %s" % new_sha[:10])
        self._git("reset", "--hard", "--quiet", new_sha)
        self._local_cache = (0.0, None)
        self._log("testing the new version")
        ok, output = self._self_test()
        if not ok:
            if old_sha:
                self._git("reset", "--hard", "--quiet", old_sha)
                self._local_cache = (0.0, None)
                self._log("self-test failed, restored %s" % old_sha[:10])
            raise UpdateError("new version failed its self-test and was rolled back: %s" % output)
        self.result.update(available=False, commits=[], remote_sha=new_sha, checked_at=time.time())
        events.add("update", "updated %s -> %s, restarting" % ((old_sha or "?")[:10], new_sha[:10]),
                   "warn")
        self._finish("restarting", "updated to %s - restarting" % new_sha[:10])
        if self.restart:
            threading.Timer(1.5, self.restart).start()

    def _self_test(self):
        try:
            p = subprocess.run([sys.executable, "-c", SELF_TEST], cwd=self.dir, capture_output=True,
                               text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e)
        out = (p.stdout + p.stderr).strip()
        return p.returncode == 0 and out.endswith("ok"), out.splitlines()[-1] if out else ""

    # -- periodic check ---------------------------------------------------------
    def start_auto_check(self, first_delay=120):
        def run():
            if self._stop.wait(first_delay):
                return
            while True:
                if self.store.section("update")["auto_check"] and self.repo_url():
                    try:
                        remote = self._remote_sha()
                        local = self.local_version()
                        avail = not local or local["sha"] != remote
                        if avail and not self.result.get("available"):
                            events.add("update", "a software update is available")
                        self.result.update(available=avail, remote_sha=remote,
                                           checked_at=time.time(), error="")
                    except UpdateError as e:
                        self.result["error"] = str(e)
                if self._stop.wait(AUTO_CHECK_INTERVAL):
                    return
        threading.Thread(target=run, name="update-check", daemon=True).start()

    def stop(self):
        self._stop.set()
