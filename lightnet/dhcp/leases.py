"""Runtime DHCP lease state (kept apart from config.json: it changes often).

Persisted to <config dir>/leases.json at most every few seconds, so lease
information survives a restart without wearing out the SD card.
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time

CONFLICT_HOLD = 3600   # seconds an address reported as "in use" is not handed out
OFFER_HOLD = 60        # seconds an offered address is held for the client


class LeaseStore:
    def __init__(self, path: str | None):
        self.path = path
        self._lock = threading.RLock()
        self._leases: dict[str, dict] = {}     # mac -> lease
        self._conflicts: dict[str, float] = {}  # ip -> time detected
        self._dirty = False

    # -- persistence -----------------------------------------------------------
    def load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            with self._lock:
                self._leases = dict(data.get("leases", {}))
                self._conflicts = {k: float(v) for k, v in data.get("conflicts", {}).items()}
        except (OSError, ValueError, AttributeError):
            pass

    def save(self, force=False):
        if not self.path:
            return
        with self._lock:
            if not (self._dirty or force):
                return
            data = {"leases": self._leases, "conflicts": self._conflicts}
            self._dirty = False
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, self.path)

    # -- leases ----------------------------------------------------------------
    def _touch(self, mac, **fields):
        now = time.time()
        lease = self._leases.setdefault(mac, {"first_seen": now})
        lease.update(fields)
        lease["last_seen"] = now
        self._dirty = True
        return lease

    def seen(self, mac, hostname="", vendor_class="", msg=""):
        with self._lock:
            extra = {"last_msg": msg}
            if hostname:
                extra["hostname"] = hostname
            if vendor_class:
                extra["vendor_class"] = vendor_class
            self._touch(mac, **extra)

    def offer(self, mac, ip):
        with self._lock:
            cur = self._leases.get(mac, {})
            if cur.get("state") == "bound" and cur.get("ip") == ip and cur.get("expires", 0) > time.time():
                return  # renewal via DISCOVER - keep the bound lease
            self._touch(mac, ip=ip, state="offered", expires=time.time() + OFFER_HOLD)

    def bind(self, mac, ip, lease_time):
        with self._lock:
            self._touch(mac, ip=ip, state="bound", expires=time.time() + lease_time,
                        bound_at=time.time())

    def release(self, mac):
        with self._lock:
            if mac in self._leases:
                self._touch(mac, state="released", expires=time.time())

    def forget(self, mac):
        with self._lock:
            if self._leases.pop(mac, None) is not None:
                self._dirty = True

    def get(self, mac) -> dict | None:
        with self._lock:
            lease = self._leases.get(mac)
            return self._view(lease) if lease else None

    def all(self) -> dict:
        with self._lock:
            return {mac: self._view(l) for mac, l in self._leases.items()}

    @staticmethod
    def _view(lease):
        v = copy.deepcopy(lease)
        if v.get("state") in ("bound", "offered") and v.get("expires", 0) < time.time():
            v["state"] = "expired"
        return v

    # -- conflicts -------------------------------------------------------------
    def add_conflict(self, ip):
        with self._lock:
            self._conflicts[ip] = time.time()
            self._dirty = True

    def conflicts(self) -> set:
        now = time.time()
        with self._lock:
            for ip in [ip for ip, t in self._conflicts.items() if now - t > CONFLICT_HOLD]:
                del self._conflicts[ip]
                self._dirty = True
            return set(self._conflicts)

    def conflict_list(self) -> list:
        self.conflicts()
        with self._lock:
            return [{"ip": ip, "time": t} for ip, t in sorted(self._conflicts.items())]

    def clear_conflicts(self):
        with self._lock:
            self._conflicts.clear()
            self._dirty = True
