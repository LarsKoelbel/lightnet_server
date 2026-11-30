"""Shut down or reboot the machine from the web UI.

Leases, statistics and the DNS name log are saved first; then systemd does the
orderly shutdown (it stops lightnet with SIGTERM, which runs Runtime.stop(),
and syncs and unmounts the SD card), so pulling the plug afterwards is safe.
"""
from __future__ import annotations

import shutil
import subprocess
import threading
import time

from .events import events

ACTIONS = {
    # action: (systemctl verb, fallback command, log text)
    "shutdown": ("poweroff", ["shutdown", "-h", "now"], "shutting down the machine"),
    "reboot": ("reboot", ["shutdown", "-r", "now"], "rebooting the machine"),
}
DELAY = 1.0  # let the HTTP response reach the browser first


class PowerError(Exception):
    pass


class Power:
    def __init__(self, live: bool, flush=None, run=None, which=None):
        self.live = live
        self.flush = flush or (lambda: None)  # saves state before the machine goes down
        self._run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=30))
        self._which = which or shutil.which
        self._lock = threading.Lock()
        self.state = "idle"  # idle | shutdown | reboot | error
        self.error = ""
        self.requested_at = None

    def status(self):
        return {"live": self.live, "state": self.state, "error": self.error,
                "requested_at": self.requested_at}

    def request(self, action: str):
        if action not in ACTIONS:
            raise PowerError("unknown action %r" % action)
        if not self.live:
            raise PowerError("config-only mode: this computer is not shut down or rebooted from here")
        if not (self._which("systemctl") or self._which("shutdown")):
            raise PowerError("neither systemctl nor shutdown found on this machine")
        with self._lock:
            if self.state in ACTIONS:
                raise PowerError("already %s" % ACTIONS[self.state][2])
            self.state, self.error, self.requested_at = action, "", time.time()
        events.add("system", "%s (requested in the web UI)" % ACTIONS[action][2], "warn")
        threading.Timer(DELAY, self._execute, args=(action,)).start()

    def _execute(self, action):
        verb, fallback, _ = ACTIONS[action]
        try:
            self.flush()
        except Exception as e:  # never let a save problem block the shutdown
            events.add("system", "saving state before %s failed: %s" % (verb, e), "error")
        problems = []
        for cmd in (["systemctl", verb], fallback):
            if not self._which(cmd[0]):
                continue
            try:
                r = self._run(cmd)
            except (OSError, subprocess.SubprocessError) as e:
                problems.append("%s: %s" % (" ".join(cmd), e))
                continue
            if r.returncode == 0:
                return  # systemd takes over from here and stops us with SIGTERM
            problems.append("%s: %s" % (" ".join(cmd), (r.stderr or r.stdout or "exit %d" % r.returncode).strip()))
        with self._lock:
            self.state, self.error = "error", "; ".join(problems) or "no shutdown command available"
        events.add("system", "%s failed: %s" % (verb, self.error), "error")
