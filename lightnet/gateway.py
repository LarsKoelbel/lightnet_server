"""Internet gateway: NAT from the lighting network to the WAN (venue wifi) with per-device
access control and traffic metering, built on nftables.

lightnet owns one nftables table ("ip lightnet") and replaces it atomically whenever devices or
settings change. Every device gets its own rules with counters:

    lan_out  (lighting -> internet)  allowed: count + mark for NAT + accept,  blocked: count + drop
    wan_in   (internet -> lighting)  only replies to connections opened from the lighting side

Sources that are not in the device list are counted per IP in dynamic sets. The counters are
polled every few seconds into TrafficStats (totals, per-day history, current rate).
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import subprocess
import threading
import time

from .config import ConfigStore, device_label
from .events import events

TABLE = "lightnet"
MARK = "0x4c4e0001"
POLL_INTERVAL = 5
SAVE_INTERVAL = 60
COMMENT_PREFIX = "lightnet:"


class NftError(Exception):
    pass


def _iface(name: str) -> str:
    return '"%s"' % "".join(ch for ch in name if ch.isalnum() or ch in "._-")


def _kbytes(kbit: int) -> int:
    return max(1, (int(kbit) + 7) // 8)


def build_ruleset(cfg: dict, dynamic: bool = True) -> str:
    """The complete nftables script for the current config (applied atomically)."""
    net, gw = cfg["network"], cfg["gateway"]
    lan, wan = _iface(net["lan_interface"]), _iface(net["wan_interface"])
    limit = gw["rate_limit_kbit"]
    allow_unlisted = gw["allow_unlisted"]
    out, inc = [], []
    for d in cfg["devices"]:
        ip, key = d["ip"], "dev:%s" % d["id"]
        if d["allow_internet"]:
            if limit:
                out.append('ip saddr %s limit rate over %d kbytes/second drop comment "%s%s:lim"'
                           % (ip, _kbytes(limit), COMMENT_PREFIX, key))
                inc.append('ip daddr %s limit rate over %d kbytes/second drop comment "%s%s:lim"'
                           % (ip, _kbytes(limit), COMMENT_PREFIX, key))
            out.append('ip saddr %s counter meta mark set %s accept comment "%s%s:up"'
                       % (ip, MARK, COMMENT_PREFIX, key))
            inc.append('ct state established,related ip daddr %s counter accept comment "%s%s:down"'
                       % (ip, COMMENT_PREFIX, key))
        else:
            out.append('ip saddr %s counter drop comment "%s%s:blk"' % (ip, COMMENT_PREFIX, key))

    sets = []
    if allow_unlisted:
        if limit:
            out.append("limit rate over %d kbytes/second drop" % _kbytes(limit))
        if dynamic:
            out.append("update @unl_up { ip saddr counter } meta mark set %s accept" % MARK)
            inc.append("ct state established,related update @unl_down { ip daddr counter } accept")
            sets += ["unl_up", "unl_down"]
        else:
            out.append('counter meta mark set %s accept comment "%sunlisted:up"' % (MARK, COMMENT_PREFIX))
            inc.append('ct state established,related counter accept comment "%sunlisted:down"'
                       % COMMENT_PREFIX)
    else:
        if dynamic:
            out.append("update @unl_blk { ip saddr counter } drop")
            sets.append("unl_blk")
        else:
            out.append('counter drop comment "%sunlisted:blk"' % COMMENT_PREFIX)
    inc.append("drop")

    L = ["table ip %s" % TABLE, "delete table ip %s" % TABLE, "table ip %s {" % TABLE]
    for s in sets:
        L.append("\tset %s { type ipv4_addr; size 4096; flags dynamic; }" % s)
    L += ["\tchain forward {",
          "\t\ttype filter hook forward priority 0; policy accept;",
          "\t\tiifname %s oifname %s jump lan_out" % (lan, wan),
          "\t\tiifname %s oifname %s jump wan_in" % (wan, lan),
          # nothing else is routed into or out of the lighting network
          "\t\tiifname %s drop" % lan,
          "\t\toifname %s drop" % lan,
          "\t}",
          "\tchain lan_out {"]
    L += ["\t\t" + r for r in out]
    L += ["\t}", "\tchain wan_in {"]
    L += ["\t\t" + r for r in inc]
    L += ["\t}",
          "\tchain postrouting {",
          "\t\ttype nat hook postrouting priority 100; policy accept;",
          "\t\toifname %s meta mark %s masquerade" % (wan, MARK),
          "\t}",
          "}"]
    return "\n".join(L) + "\n"


def parse_counters(nft_json: str) -> dict:
    """Map 'dev:<id>:up' / 'unlisted:blk' / ('unl_up', ip) ... -> (packets, bytes)."""
    data = json.loads(nft_json or "{}")
    out = {}
    for item in data.get("nftables", []):
        rule = item.get("rule")
        if rule:
            comment = rule.get("comment", "")
            if not comment.startswith(COMMENT_PREFIX):
                continue
            for e in rule.get("expr", []):
                if isinstance(e, dict) and "counter" in e and isinstance(e["counter"], dict):
                    out[comment[len(COMMENT_PREFIX):]] = (int(e["counter"].get("packets", 0)),
                                                         int(e["counter"].get("bytes", 0)))
            continue
        s = item.get("set")
        if s and s.get("name", "").startswith("unl_"):
            for el in s.get("elem", []) or []:
                if not isinstance(el, dict):
                    continue
                el = el.get("elem", el)
                ip, counter = el.get("val"), el.get("counter")
                if isinstance(ip, str) and isinstance(counter, dict):
                    out[(s["name"], ip)] = (int(counter.get("packets", 0)),
                                            int(counter.get("bytes", 0)))
    return out


def read_arp_table() -> dict:
    """ip -> mac from the kernel neighbour table (Linux)."""
    out = {}
    try:
        with open("/proc/net/arp") as f:
            next(f)
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[3] != "00:00:00:00:00:00":
                    out[parts[0]] = parts[3].lower()
    except (OSError, StopIteration):
        pass
    return out


# ---------------------------------------------------------------------------
# statistics
# ---------------------------------------------------------------------------

def _today():
    return datetime.date.today().isoformat()


class TrafficStats:
    """Accumulates counter deltas. Keys: 'dev:<id>' or 'ip:<a.b.c.d>' (unlisted sources)."""

    def __init__(self, path: str | None):
        self.path = path
        self._lock = threading.Lock()
        self.data = {"since": time.time(), "entries": {}}
        self._prev = {}
        self._last_poll = None
        self.rates = {}
        self.total_rate = {"up": 0.0, "down": 0.0}
        self._dirty = False

    def load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d.get("entries"), dict):
                with self._lock:
                    self.data = {"since": float(d.get("since", time.time())), "entries": d["entries"]}
        except (OSError, ValueError):
            pass

    def save(self, force=False):
        if not self.path:
            return
        with self._lock:
            if not (self._dirty or force):
                return
            snapshot = json.dumps(self.data)
            self._dirty = False
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(snapshot)
        os.replace(tmp, self.path)

    def reset_baseline(self):
        """Call after the ruleset was replaced (all counters start at 0 again)."""
        with self._lock:
            self._prev = {}

    def reset(self):
        with self._lock:
            self.data = {"since": time.time(), "entries": {}}
            self.rates = {}
            self._dirty = True

    def _entry(self, key):
        e = self.data["entries"].get(key)
        if e is None:
            e = self.data["entries"][key] = {"up": 0, "down": 0, "blk_pkts": 0, "blk_bytes": 0,
                                             "last_active": None, "last_blocked": None,
                                             "label": "", "ip": "", "daily": {}}
        return e

    def ingest(self, counters: dict, labels: dict, record_traffic=True, record_blocked=True,
               now=None):
        """counters: {(key, kind): (packets, bytes)} with kind in up/down/blk."""
        now = now or time.time()
        day = _today()
        with self._lock:
            elapsed = (now - self._last_poll) if self._last_poll else None
            self._last_poll = now
            rates = {}
            tot_up = tot_down = 0
            for ck, (pk, by) in counters.items():
                ppk, pby = self._prev.get(ck, (0, 0))
                if pk < ppk or by < pby:  # counter was reset
                    ppk, pby = 0, 0
                dpk, dby = pk - ppk, by - pby
                self._prev[ck] = (pk, by)
                if not dpk:
                    continue
                key, kind = ck
                if kind in ("up", "down") and not record_traffic:
                    continue
                if kind == "blk" and not record_blocked:
                    continue
                e = self._entry(key)
                lab = labels.get(key)
                if lab:
                    e["label"], e["ip"] = lab
                dd = e["daily"].setdefault(day, [0, 0, 0])
                if kind == "up":
                    e["up"] += dby
                    dd[0] += dby
                    e["last_active"] = now
                    tot_up += dby
                elif kind == "down":
                    e["down"] += dby
                    dd[1] += dby
                    e["last_active"] = now
                    tot_down += dby
                elif kind == "blk":
                    e["blk_pkts"] += dpk
                    e["blk_bytes"] += dby
                    dd[2] += dpk
                    e["last_blocked"] = now
                if elapsed and kind in ("up", "down"):
                    r = rates.setdefault(key, {"up": 0.0, "down": 0.0})
                    r[kind] = dby / elapsed
                self._dirty = True
            if elapsed:
                self.rates = rates
                self.total_rate = {"up": tot_up / elapsed, "down": tot_down / elapsed}

    def prune(self, keep_days: int):
        cutoff = (datetime.date.today() - datetime.timedelta(days=keep_days)).isoformat()
        with self._lock:
            for e in self.data["entries"].values():
                for day in [d for d in e["daily"] if d < cutoff]:
                    del e["daily"][day]
                    self._dirty = True

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self.data), copy.deepcopy(self.rates), dict(self.total_rate)


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------

def _default_runner(args, stdin=None):
    try:
        p = subprocess.run(["nft", *args], input=stdin, capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        raise NftError("nftables is not installed (sudo apt install nftables)")
    except subprocess.TimeoutExpired:
        raise NftError("nft timed out")
    if p.returncode != 0:
        raise NftError((p.stderr or p.stdout).strip() or "nft failed")
    return p.stdout


def _default_forward(on: bool):
    with open("/proc/sys/net/ipv4/ip_forward", "w") as f:
        f.write("1" if on else "0")


class Gateway:
    def __init__(self, store: ConfigStore, live: bool, uplink=None, stats_path=None,
                 runner=None, forward=None):
        self.store = store
        self.live = live
        self.uplink = uplink
        self.run_nft = runner or _default_runner
        self.set_forward = forward or _default_forward
        self.stats = TrafficStats(stats_path if live else None)
        self.state = "stopped"
        self.detail = ""
        self.dynamic = True
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._apply_timer = None
        self._thread = None

    # -- lifecycle ---------------------------------------------------------------
    def start(self):
        if not self.live:
            return
        self.stats.load()
        self.apply()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gateway", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self.live:
            self.poll()
            self._save()

    def _loop(self):
        last_save = time.time()
        while not self._stop.wait(POLL_INTERVAL):
            self.poll()
            if time.time() - last_save > SAVE_INTERVAL:
                self.stats.prune(self.store.section("gateway")["history_days"])
                self._save()
                last_save = time.time()

    def _save(self):
        try:
            self.stats.save()
        except OSError as e:
            events.add("gateway", "could not save traffic statistics: %s" % e, "error")

    # -- applying ----------------------------------------------------------------
    def schedule_apply(self, delay=0.5):
        """Coalesce bursts of changes (e.g. several devices registering at once)."""
        if not self.live:
            return
        with self._lock:
            if self._apply_timer:
                self._apply_timer.cancel()
            self._apply_timer = threading.Timer(delay, self.apply)
            self._apply_timer.daemon = True
            self._apply_timer.start()

    def apply(self):
        if not self.live:
            return
        with self._lock:
            cfg = self.store.get()
            if not cfg["gateway"]["enabled"]:
                self._disable()
                return
            self.poll()  # fold counters before they are reset
            try:
                script = build_ruleset(cfg, dynamic=True)
                try:
                    self.run_nft(["-c", "-f", "/dev/stdin"], script)
                    self.dynamic = True
                except NftError as e:
                    if self.dynamic:
                        events.add("gateway", "nftables has no dynamic set support (%s); unlisted "
                                   "sources are counted together" % e, "warn")
                    self.dynamic = False
                    script = build_ruleset(cfg, dynamic=False)
                self.run_nft(["-f", "/dev/stdin"], script)
                self.stats.reset_baseline()
                self.set_forward(True)
            except (NftError, OSError) as e:
                self.state, self.detail = "error", str(e)
                events.add("gateway", "could not apply gateway rules: %s" % e, "error")
                return
            was = self.state
            allowed = sum(1 for d in cfg["devices"] if d["allow_internet"])
            self.state = "running"
            self.detail = "%d of %d devices allowed" % (allowed, len(cfg["devices"]))
            if was != "running":
                events.add("gateway", "internet gateway active via %s (%s)"
                           % (cfg["network"]["wan_interface"], self.detail))

    def _disable(self):
        self.poll()
        try:
            self.run_nft(["delete", "table", "ip", TABLE])
        except NftError:
            pass  # table did not exist
        try:
            self.set_forward(False)
        except OSError:
            pass
        if self.state == "running":
            events.add("gateway", "internet gateway disabled")
        self.state, self.detail = "disabled", "disabled in settings"
        self.stats.reset_baseline()

    def on_config_change(self, sections):
        if sections & {"devices", "gateway", "network"}:
            self.schedule_apply()

    # -- metering ----------------------------------------------------------------
    def poll(self):
        if not self.live or self.state != "running":
            return
        try:
            raw = parse_counters(self.run_nft(["-j", "list", "table", "ip", TABLE]))
        except (NftError, ValueError) as e:
            self.detail = "cannot read counters: %s" % e
            return
        cfg = self.store.get()
        labels = {"dev:%s" % d["id"]: (device_label(d), d["ip"]) for d in cfg["devices"]}
        counters = {}
        for k, v in raw.items():
            if isinstance(k, tuple):  # dynamic set element
                set_name, ip = k
                kind = {"unl_up": "up", "unl_down": "down", "unl_blk": "blk"}[set_name]
                key = "ip:%s" % ip
                labels.setdefault(key, ("", ip))
            else:
                parts = k.split(":")
                if parts[0] == "dev" and len(parts) == 3:
                    key, kind = "dev:%s" % parts[1], parts[2]
                elif parts[0] == "unlisted" and len(parts) == 2:
                    key, kind = "unlisted", parts[1]
                    labels.setdefault(key, ("unlisted sources", ""))
                else:
                    continue
                if kind == "lim":
                    continue
            counters[(key, kind)] = v
        gw = cfg["gateway"]
        self.stats.ingest(counters, labels, gw["metering"], gw["log_blocked"])

    # -- reporting ---------------------------------------------------------------
    def status(self):
        if not self.live:
            return {"state": "config_only", "enabled": self.store.section("gateway")["enabled"],
                    "detail": "not started (config-only mode)"}
        st = {"state": self.state, "enabled": self.store.section("gateway")["enabled"],
              "detail": self.detail}
        if self.state == "running" and self.uplink and self.uplink.online is False:
            st["detail"] += " - no internet uplink right now"
        return st

    def report(self, days=14):
        """Usage per device/unlisted source plus daily totals for the UI."""
        cfg = self.store.get()
        data, rates, total_rate = self.stats.snapshot()
        today = _today()
        arp = read_arp_table() if self.live else {}
        rows = []
        known = set()
        for d in cfg["devices"]:
            key = "dev:%s" % d["id"]
            known.add(key)
            rows.append(self._row(key, data["entries"].get(key), rates.get(key), today,
                                  device=d))
        for key, e in data["entries"].items():
            if key in known:
                continue
            if key.startswith("ip:"):
                ip = key[3:]
                dev = next((d for d in cfg["devices"] if d["ip"] == ip), None)
                rows.append(self._row(key, e, rates.get(key), today, unlisted_ip=ip,
                                      mac=arp.get(ip), now_listed=bool(dev)))
            else:
                rows.append(self._row(key, e, rates.get(key), today, deleted=key.startswith("dev:")))
        daily = []
        for i in range(days):
            day = (datetime.date.today() - datetime.timedelta(days=i)).isoformat()
            up = down = blk = active = 0
            for e in data["entries"].values():
                v = e["daily"].get(day)
                if v:
                    up, down, blk = up + v[0], down + v[1], blk + v[2]
                    active += 1 if (v[0] or v[1]) else 0
            daily.append({"day": day, "up": up, "down": down, "blocked": blk, "active": active})
        return {"since": data["since"], "rows": rows, "daily": daily, "rate": total_rate,
                "dynamic": self.dynamic}

    @staticmethod
    def _row(key, e, rate, today, device=None, unlisted_ip=None, mac=None, now_listed=False,
             deleted=False):
        e = e or {}
        dd = (e.get("daily") or {}).get(today, [0, 0, 0])
        row = {"key": key, "up": e.get("up", 0), "down": e.get("down", 0),
               "blocked": e.get("blk_pkts", 0), "today_up": dd[0], "today_down": dd[1],
               "today_blocked": dd[2], "last_active": e.get("last_active"),
               "last_blocked": e.get("last_blocked"), "rate": rate or {"up": 0, "down": 0}}
        if device:
            row.update(kind="device", id=device["id"], label=device_label(device), ip=device["ip"],
                       allow=device["allow_internet"])
        elif unlisted_ip:
            row.update(kind="unlisted", label="", ip=unlisted_ip, mac=mac, now_listed=now_listed)
        else:
            row.update(kind="deleted" if deleted else "other", label=e.get("label") or key,
                       ip=e.get("ip", ""))
        return row

    def device_summary(self, dev_id):
        data, rates, _ = self.stats.snapshot()
        e = data["entries"].get("dev:%s" % dev_id)
        if not e:
            return None
        dd = e["daily"].get(_today(), [0, 0, 0])
        return {"up": e["up"], "down": e["down"], "blocked": e["blk_pkts"], "today_up": dd[0],
                "today_down": dd[1], "today_blocked": dd[2], "last_active": e["last_active"],
                "last_blocked": e["last_blocked"]}
