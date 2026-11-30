"""In-memory event log shown in the web UI (also forwarded to the python logger)."""
from __future__ import annotations

import collections
import itertools
import logging
import threading
import time

log = logging.getLogger("lightnet")


class EventLog:
    def __init__(self, maxlen: int = 1000):
        self._events = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._ids = itertools.count(1)

    def add(self, source: str, message: str, level: str = "info", **data) -> None:
        ev = {
            "id": next(self._ids),
            "time": time.time(),
            "source": source,
            "level": level,
            "message": message,
            "data": data,
        }
        with self._lock:
            self._events.append(ev)
        getattr(log, "warning" if level == "warn" else level, log.info)("[%s] %s", source, message)

    def since(self, last_id: int = 0, limit: int = 500) -> list:
        with self._lock:
            items = [e for e in self._events if e["id"] > last_id]
        return items[-limit:]


events = EventLog()
