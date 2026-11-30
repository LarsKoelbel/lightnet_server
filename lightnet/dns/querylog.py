"""DNS query log: recent queries (in memory) and per-client name statistics (persisted).

Clients are keyed like the gateway statistics: 'dev:<id>' for known devices, 'ip:<addr>' else.
Only external names are counted per client - that is the "what did it try to reach" view.
"""
from __future__ import annotations

import collections
import copy
import itertools
import json
import os
import threading
import time

MAX_NAMES_PER_CLIENT = 500


class QueryLog:
    def __init__(self, path: str | None, recent_size: int = 1000):
        self.path = path
        self._lock = threading.Lock()
        self._recent = collections.deque(maxlen=recent_size)
        self._ids = itertools.count(1)
        self._names = {}   # key -> {name: [count, last, blocked]}
        self._dirty = False

    def add(self, key, client_ip, label, name, qtype, result, external):
        now = time.time()
        with self._lock:
            self._recent.append({"id": next(self._ids), "time": now, "client": client_ip,
                                 "key": key, "label": label, "name": name, "type": qtype,
                                 "result": result})
            if external and name:
                names = self._names.setdefault(key, {})
                e = names.setdefault(name, [0, 0, 0])
                e[0] += 1
                e[1] = now
                if result == "blocked":
                    e[2] += 1
                if len(names) > MAX_NAMES_PER_CLIENT:
                    for old, _ in sorted(names.items(), key=lambda kv: kv[1][1])[:50]:
                        del names[old]
                self._dirty = True

    def recent(self, limit=300, key=None):
        with self._lock:
            items = [r for r in self._recent if key is None or r["key"] == key]
        return list(reversed(items[-limit:]))

    def top(self, key, limit=50):
        with self._lock:
            names = copy.deepcopy(self._names.get(key, {}))
        rows = [{"name": n, "count": v[0], "last": v[1], "blocked": v[2]} for n, v in names.items()]
        rows.sort(key=lambda r: (-r["count"], -r["last"]))
        return rows[:limit]

    def reset(self):
        with self._lock:
            self._recent.clear()
            self._names = {}
            self._dirty = True

    def load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("names"), dict):
                with self._lock:
                    self._names = data["names"]
        except (OSError, ValueError):
            pass

    def save(self):
        if not self.path:
            return
        with self._lock:
            if not self._dirty:
                return
            snapshot = json.dumps({"names": self._names})
            self._dirty = False
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(snapshot)
        os.replace(tmp, self.path)
