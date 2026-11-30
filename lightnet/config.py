"""Configuration storage: one JSON file in a dedicated directory, with validation,
atomic writes and rolling backups.

Device field conventions (also used by the API):
    gateway       None -> use global default, ""  -> send no gateway, "a.b.c.d" -> override
    dns_servers   None -> use global default, []  -> send no DNS,     [ips]     -> override
    lease_time    None -> use global default, int seconds              -> override
"""
from __future__ import annotations

import copy
import datetime
import glob
import ipaddress
import json
import os
import re
import threading
import time
import uuid

from . import netutil
from .events import events

CONFIG_VERSION = 1
CONFIG_FILE = "config.json"
BACKUP_DIR = "backups"
MAX_BACKUPS = 30
BACKUP_MIN_INTERVAL = 300  # seconds between automatic backups

DEFAULT_CONFIG = {
    "version": CONFIG_VERSION,
    "network": {
        "lan_interface": "eth0",
        "server_ip": "10.0.0.2",
        "netmask": "255.0.0.0",
        "extra_addresses": [],          # more "ip/prefix" addresses on the lighting interface
        "manage_lan": True,             # lightnet configures the lighting interface via NetworkManager
        "wan_interface": "wlan0",
    },
    "web": {
        "pin": "1234",
        "session_hours": 24,
        "allow_wan_access": False,      # allow the UI from the venue wifi side
    },
    "dhcp": {
        "enabled": True,
        "pool_start": "10.201.0.1",
        "pool_end": "10.201.255.254",
        "excluded_ranges": [],          # [{"start": ip, "end": ip, "note": str}]
        "lease_time": 43200,            # seconds (12 h)
        "serve_unknown": True,          # give addresses to (and register) unknown devices
        "authoritative": True,          # NAK requests for addresses we did not assign
        "conflict_check": True,         # ARP-probe pool addresses before offering them
        "skip_dot0_dot255": True,       # do not hand out x.x.x.0 / x.x.x.255 (confuses some devices)
        "offer_gateway": True,
        "gateway": "10.0.0.2",
        "offer_dns": True,
        "dns_servers": ["10.0.0.2"],
        "send_domain": True,            # DHCP option 15 = dns.domain
        "send_hostname": True,          # DHCP option 12 = device hostname (if set)
    },
    "dns": {
        "enabled": True,
        "domain": "internal",
        "server_hostname": "lightnet",  # name of this server, e.g. lightnet.internal ("" = none)
        "resolve_bare_names": True,     # "foh" resolves as well as "foh.internal"
        "extra_records": [],            # [{"name": "alias" or "full.name", "ip": ip}]
        "forward_for_blocked": False,   # resolve public names for devices without internet access
        "log_queries": True,            # keep a log of queried names per device
        "upstream_mode": "auto",        # auto = resolvers of the WAN side, custom = list below
        "upstream_servers": [],
        "ttl": 60,
    },
    "gateway": {
        "enabled": True,
        "default_allow_internet": True,  # value for newly registered devices
        "allow_unlisted": False,        # sources that are not in the device list (static IPs)
        "rate_limit_kbit": 0,           # per device, both directions; 0 = unlimited
        "metering": True,
        "log_blocked": True,
        "history_days": 30,
    },
    "wifi": {
        "country": "DE",
    },
    "update": {
        "repo_url": "",                 # empty = the 'origin' remote of the installed clone
        "branch": "master",
        "token": "",                    # optional GitHub token for private repositories
        "auto_check": True,             # check for updates every few hours
    },
    "groups": [],                       # [{"id", "name", "color"}] in display order
    "devices": [],
}

# colours offered in the UI (any #rrggbb is accepted)
GROUP_COLORS = ("#f5a524", "#f2555a", "#3ccf7a", "#5aa9f2", "#a78bfa", "#f472b6", "#2dd4bf", "#8b93a3")

SECTIONS = ("network", "web", "dhcp", "dns", "gateway", "wifi", "update")

DEVICE_FIELDS = (
    "id", "mac", "ip", "own_name", "internal_name", "hostname", "gateway",
    "dns_servers", "lease_time", "allow_internet", "dhcp_enabled", "note",
    "tags", "group", "connection", "created", "source",
)


class ValidationError(ValueError):
    pass


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _bool(v, name):
    if isinstance(v, bool):
        return v
    raise ValidationError("%s must be true or false" % name)


def _int(v, name, lo=None, hi=None):
    try:
        if isinstance(v, bool):
            raise ValueError
        v = int(v)
    except (TypeError, ValueError):
        raise ValidationError("%s must be a whole number" % name)
    if lo is not None and v < lo:
        raise ValidationError("%s must be >= %s" % (name, lo))
    if hi is not None and v > hi:
        raise ValidationError("%s must be <= %s" % (name, hi))
    return v


def _str(v, name, maxlen=500):
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ValidationError("%s must be text" % name)
    v = v.strip()
    if len(v) > maxlen:
        raise ValidationError("%s is too long (max %d)" % (name, maxlen))
    return v


def _ip(v, name):
    try:
        return str(netutil.parse_ip(v))
    except ValueError:
        raise ValidationError("%s: invalid IPv4 address %r" % (name, v))


def _ip_list(v, name):
    if isinstance(v, str):
        v = [x for x in v.replace(";", ",").replace(" ", ",").split(",") if x]
    if not isinstance(v, list):
        raise ValidationError("%s must be a list of IPv4 addresses" % name)
    return [_ip(x, name) for x in v]


def _merge_defaults(data: dict, defaults: dict) -> dict:
    """Fill keys missing from data with defaults (recursively, dicts only)."""
    out = copy.deepcopy(defaults)
    for k, v in data.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_defaults(v, out[k])
        else:
            out[k] = v
    return out


def _now_iso():
    return datetime.datetime.now().replace(microsecond=0).isoformat()


# ---------------------------------------------------------------------------
# section validation
# ---------------------------------------------------------------------------

def validate_section(name: str, data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValidationError("section %s must be an object" % name)
    base = copy.deepcopy(DEFAULT_CONFIG[name])
    unknown = set(data) - set(base)
    if unknown:
        raise ValidationError("unknown %s setting(s): %s" % (name, ", ".join(sorted(unknown))))
    base.update(data)
    d = base
    p = name + "."

    if name == "network":
        d["lan_interface"] = _str(d["lan_interface"], p + "lan_interface", 15) or "eth0"
        d["wan_interface"] = _str(d["wan_interface"], p + "wan_interface", 15) or "wlan0"
        d["server_ip"] = _ip(d["server_ip"], p + "server_ip")
        try:
            d["netmask"] = netutil.validate_netmask(d["netmask"])
        except ValueError as e:
            raise ValidationError(str(e))
        d["manage_lan"] = _bool(d["manage_lan"], p + "manage_lan")
        if d["lan_interface"] == d["wan_interface"]:
            raise ValidationError("lighting and internet interface must be different")
        extra = d["extra_addresses"]
        if isinstance(extra, str):
            extra = [x for x in extra.replace(";", ",").replace(" ", ",").split(",") if x]
        if not isinstance(extra, list):
            raise ValidationError("extra addresses must be a list")
        clean = []
        for a in extra:
            a = str(a).strip()
            if "/" not in a:
                raise ValidationError("extra address %r needs a prefix, e.g. %s/8" % (a, a))
            try:
                iface = ipaddress.IPv4Interface(a)
            except ValueError:
                raise ValidationError("invalid extra address %r (use e.g. 2.0.0.10/8)" % a)
            if str(iface.ip) == d["server_ip"]:
                raise ValidationError("extra address %s is the server IP" % iface.ip)
            if iface.with_prefixlen not in clean:
                clean.append(iface.with_prefixlen)
        d["extra_addresses"] = clean

    elif name == "web":
        pin = _str(str(d["pin"]), p + "pin", 32)
        if len(pin) < 4:
            raise ValidationError("PIN must have at least 4 characters")
        d["pin"] = pin
        d["session_hours"] = _int(d["session_hours"], p + "session_hours", 1, 24 * 30)
        d["allow_wan_access"] = _bool(d["allow_wan_access"], p + "allow_wan_access")

    elif name == "dhcp":
        for k in ("enabled", "serve_unknown", "authoritative", "conflict_check", "skip_dot0_dot255",
                  "offer_gateway", "offer_dns", "send_domain", "send_hostname"):
            d[k] = _bool(d[k], p + k)
        d["pool_start"] = _ip(d["pool_start"], p + "pool_start")
        d["pool_end"] = _ip(d["pool_end"], p + "pool_end")
        if netutil.ip_to_int(d["pool_start"]) > netutil.ip_to_int(d["pool_end"]):
            raise ValidationError("pool start must not be after pool end")
        d["lease_time"] = _int(d["lease_time"], p + "lease_time", 60, 365 * 86400)
        d["gateway"] = _ip(d["gateway"], p + "gateway") if d["gateway"] else ""
        if d["offer_gateway"] and not d["gateway"]:
            raise ValidationError("a default gateway is required while 'offer gateway' is on")
        d["dns_servers"] = _ip_list(d["dns_servers"], p + "dns_servers")
        ranges = []
        if not isinstance(d["excluded_ranges"], list):
            raise ValidationError("excluded ranges must be a list")
        for r in d["excluded_ranges"]:
            if not isinstance(r, dict):
                raise ValidationError("excluded range must be an object")
            start = _ip(r.get("start"), "excluded range start")
            end = _ip(r.get("end") or start, "excluded range end")
            if netutil.ip_to_int(start) > netutil.ip_to_int(end):
                raise ValidationError("excluded range %s - %s: start is after end" % (start, end))
            ranges.append({"start": start, "end": end, "note": _str(r.get("note"), "note", 200)})
        d["excluded_ranges"] = ranges

    elif name == "dns":
        for k in ("enabled", "resolve_bare_names", "forward_for_blocked", "log_queries"):
            d[k] = _bool(d[k], p + k)
        sh = _str(d["server_hostname"], p + "server_hostname", 63)
        if sh:
            try:
                sh = netutil.validate_hostname(sh)
            except ValueError as e:
                raise ValidationError(str(e))
        d["server_hostname"] = sh
        if not isinstance(d["extra_records"], list):
            raise ValidationError("extra records must be a list")
        recs, seen = [], set()
        for r in d["extra_records"]:
            if not isinstance(r, dict):
                raise ValidationError("extra record must be an object")
            name = _str(r.get("name"), "record name", 253).lower().strip(".")
            try:
                if "." in name:
                    netutil.validate_domain(name)
                else:
                    netutil.validate_hostname(name)
            except ValueError as e:
                raise ValidationError("record %r: %s" % (name, e))
            if name in seen:
                raise ValidationError("record %r is defined twice" % name)
            seen.add(name)
            recs.append({"name": name, "ip": _ip(r.get("ip"), "record %s" % name)})
        d["extra_records"] = recs
        try:
            d["domain"] = netutil.validate_domain(d["domain"])
        except ValueError as e:
            raise ValidationError(str(e))
        if d["upstream_mode"] not in ("auto", "custom"):
            raise ValidationError("upstream mode must be 'auto' or 'custom'")
        d["upstream_servers"] = _ip_list(d["upstream_servers"], p + "upstream_servers")
        d["ttl"] = _int(d["ttl"], p + "ttl", 0, 86400)

    elif name == "gateway":
        for k in ("enabled", "default_allow_internet", "allow_unlisted", "metering", "log_blocked"):
            d[k] = _bool(d[k], p + k)
        d["rate_limit_kbit"] = _int(d["rate_limit_kbit"], p + "rate_limit_kbit", 0, 1000000)
        d["history_days"] = _int(d["history_days"], p + "history_days", 1, 366)

    elif name == "wifi":
        c = _str(d["country"], p + "country", 2).upper()
        if len(c) != 2 or not c.isalpha():
            raise ValidationError("wifi country must be a 2-letter code (e.g. DE)")
        d["country"] = c

    elif name == "update":
        from .updater import normalize_repo_url
        try:
            d["repo_url"] = normalize_repo_url(_str(d["repo_url"], p + "repo_url"))
        except ValueError as e:
            raise ValidationError(str(e))
        branch = _str(d["branch"], p + "branch", 100) or "master"
        if not re.match(r"^[A-Za-z0-9._/-]+$", branch) or ".." in branch or branch.startswith("-"):
            raise ValidationError("invalid branch name %r" % branch)
        d["branch"] = branch
        d["token"] = _str(d["token"], p + "token", 300)
        d["auto_check"] = _bool(d["auto_check"], p + "auto_check")

    return d


def validate_device(data: dict, cfg: dict, existing_id: str | None = None) -> tuple[dict, list]:
    """Validate/normalize a device against the current config. Returns (device, warnings)."""
    if not isinstance(data, dict):
        raise ValidationError("device must be an object")
    warnings = []
    others = [d for d in cfg["devices"] if d["id"] != existing_id]
    old = next((d for d in cfg["devices"] if d["id"] == existing_id), None) or {}

    dev = {
        "id": old.get("id") or uuid.uuid4().hex[:12],
        "created": old.get("created") or _now_iso(),
        "source": old.get("source") or data.get("source") or "manual",
        "own_name": old.get("own_name", ""),
    }
    if "own_name" in data and existing_id is None:
        dev["own_name"] = _str(data.get("own_name"), "own name", 255)

    try:
        dev["mac"] = netutil.normalize_mac(data.get("mac", old.get("mac")))
    except ValueError as e:
        raise ValidationError(str(e))
    for o in others:
        if o["mac"] == dev["mac"]:
            raise ValidationError("MAC %s is already used by %s" % (dev["mac"], _label(o)))

    dev["ip"] = _ip(data.get("ip", old.get("ip")), "IP")
    for o in others:
        if o["ip"] == dev["ip"]:
            raise ValidationError("IP %s is already used by %s" % (dev["ip"], _label(o)))
    net = cfg["network"]
    if dev["ip"] == net["server_ip"]:
        raise ValidationError("IP %s is the address of this server" % dev["ip"])
    subnet = netutil.network_of(net["server_ip"], net["netmask"])
    ipobj = netutil.parse_ip(dev["ip"])
    if ipobj not in subnet:
        warnings.append("IP %s is outside the lighting network %s" % (dev["ip"], subnet))
    elif ipobj in (subnet.network_address, subnet.broadcast_address):
        raise ValidationError("IP %s is the network or broadcast address" % dev["ip"])
    pool_lo = netutil.ip_to_int(cfg["dhcp"]["pool_start"])
    pool_hi = netutil.ip_to_int(cfg["dhcp"]["pool_end"])
    if not pool_lo <= int(ipobj) <= pool_hi:
        warnings.append("IP %s is outside the DHCP pool (allowed, fixed assignment)" % dev["ip"])

    def field(key, default):
        return data[key] if key in data else old.get(key, default)

    dev["internal_name"] = _str(field("internal_name", ""), "name", 100)
    hn = _str(field("hostname", ""), "hostname", 63)
    if hn:
        try:
            hn = netutil.validate_hostname(hn)
        except ValueError as e:
            raise ValidationError(str(e))
        for o in others:
            if o.get("hostname") == hn:
                raise ValidationError("hostname %r is already used by %s" % (hn, _label(o)))
    dev["hostname"] = hn

    gw = field("gateway", None)
    if gw is None:
        dev["gateway"] = None
    elif isinstance(gw, str) and gw.strip().lower() in ("", "none"):
        dev["gateway"] = ""
    else:
        dev["gateway"] = _ip(gw, "gateway")

    dns = field("dns_servers", None)
    dev["dns_servers"] = None if dns is None else _ip_list(dns, "DNS servers")

    lt = field("lease_time", None)
    dev["lease_time"] = None if lt in (None, "") else _int(lt, "lease time", 60, 365 * 86400)

    dev["allow_internet"] = _bool(field("allow_internet", cfg["gateway"]["default_allow_internet"]),
                                  "allow internet")
    dev["dhcp_enabled"] = _bool(field("dhcp_enabled", True), "DHCP enabled")
    dev["note"] = _str(field("note", ""), "note", 2000)
    tags = field("tags", [])
    if isinstance(tags, str):
        tags = tags.split(",")
    if not isinstance(tags, list):
        raise ValidationError("tags must be a list")
    clean = []
    for t in tags:
        t = _str(t, "tag", 40)
        if t and t not in clean:
            clean.append(t)
    dev["tags"] = clean
    group = _str(field("group", "") or "", "group", 32)
    if group and group not in {g["id"] for g in cfg.get("groups", [])}:
        raise ValidationError("unknown group %r" % group)
    dev["group"] = group
    conn = field("connection", "") or ""
    if conn not in ("", "ethernet", "wifi"):
        raise ValidationError("connection must be '', 'ethernet' or 'wifi'")
    dev["connection"] = conn  # "" = automatic
    return {k: dev[k] for k in DEVICE_FIELDS}, warnings


def validate_group(data: dict, cfg: dict, existing_id: str | None = None) -> dict:
    if not isinstance(data, dict):
        raise ValidationError("group must be an object")
    old = next((g for g in cfg.get("groups", []) if g["id"] == existing_id), None) or {}
    name = _str(data.get("name", old.get("name", "")), "group name", 40)
    if not name:
        raise ValidationError("group name must not be empty")
    for g in cfg.get("groups", []):
        if g["id"] != existing_id and g["name"].lower() == name.lower():
            raise ValidationError("a group named %r already exists" % name)
    color = _str(data.get("color", old.get("color", GROUP_COLORS[0])), "group color", 7).lower()
    if not re.match(r"^#[0-9a-f]{6}$", color):
        raise ValidationError("group colour must look like #rrggbb")
    return {"id": old.get("id") or uuid.uuid4().hex[:8], "name": name, "color": color}


def _label(dev):
    return dev.get("internal_name") or dev.get("hostname") or dev.get("own_name") or dev["mac"]


def device_label(dev):
    return _label(dev)


def validate_config(data: dict) -> dict:
    """Validate a complete config (used for load and import)."""
    if not isinstance(data, dict):
        raise ValidationError("config must be a JSON object")
    data = _merge_defaults(data, DEFAULT_CONFIG)
    cfg = {"version": CONFIG_VERSION}
    for s in SECTIONS:
        if not isinstance(data[s], dict):
            raise ValidationError("section %s must be an object" % s)
        # drop settings from older versions that no longer exist
        known = {k: v for k, v in data[s].items() if k in DEFAULT_CONFIG[s]}
        cfg[s] = validate_section(s, known)
    cfg["groups"] = []
    if not isinstance(data["groups"], list):
        raise ValidationError("groups must be a list")
    for g in data["groups"]:
        grp = validate_group(g, cfg)
        if isinstance(g, dict) and g.get("id"):
            grp["id"] = str(g["id"])[:32]
        if any(x["id"] == grp["id"] for x in cfg["groups"]):
            raise ValidationError("duplicate group id %r" % grp["id"])
        cfg["groups"].append(grp)
    cfg["devices"] = []
    if not isinstance(data["devices"], list):
        raise ValidationError("devices must be a list")
    for d in data["devices"]:
        dev, _ = validate_device(d, cfg)
        if isinstance(d, dict) and d.get("id"):
            dev["id"] = str(d["id"])[:32]
            for k in ("created", "source"):
                if d.get(k):
                    dev[k] = str(d[k])
            dev["own_name"] = _str(d.get("own_name"), "own name", 255)
        cfg["devices"].append(dev)
    return cfg


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------

class ConfigStore:
    def __init__(self, directory: str):
        self.directory = os.path.abspath(directory)
        self.path = os.path.join(self.directory, CONFIG_FILE)
        self.backup_dir = os.path.join(self.directory, BACKUP_DIR)
        self._lock = threading.RLock()
        self._cfg = None
        self._listeners = []
        self._last_backup = 0.0

    # -- listeners ---------------------------------------------------------
    def on_change(self, callback):
        """callback(changed_sections: set[str]) - called after a successful save."""
        self._listeners.append(callback)

    def _notify(self, sections):
        for cb in self._listeners:
            try:
                cb(set(sections))
            except Exception:  # never let a listener break saving
                events.add("config", "change listener failed", "error")

    # -- load / save -------------------------------------------------------
    def load(self):
        os.makedirs(self.backup_dir, exist_ok=True)
        with self._lock:
            if not os.path.exists(self.path):
                self._cfg = validate_config({})
                self._write()
                events.add("config", "created new config at %s" % self.path)
                return
            try:
                with open(self.path, encoding="utf-8") as f:
                    self._cfg = validate_config(json.load(f))
                events.add("config", "loaded %s (%d devices)" % (self.path, len(self._cfg["devices"])))
            except (OSError, ValueError) as e:
                broken = self.path + ".broken-" + time.strftime("%Y%m%d-%H%M%S")
                try:
                    os.replace(self.path, broken)
                except OSError:
                    pass
                events.add("config", "config unreadable (%s), moved to %s" % (e, broken), "error")
                for b in self.list_backups():
                    try:
                        with open(os.path.join(self.backup_dir, b["name"]), encoding="utf-8") as f:
                            self._cfg = validate_config(json.load(f))
                        events.add("config", "restored from backup %s" % b["name"], "warn")
                        break
                    except (OSError, ValueError):
                        continue
                else:
                    self._cfg = validate_config({})
                    events.add("config", "started with default config", "warn")
                self._write()

    def _write(self, backup=True):
        if backup:
            self._maybe_backup()
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._cfg, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def _maybe_backup(self, force=False):
        if not os.path.exists(self.path):
            return None
        now = time.time()
        if not force and now - self._last_backup < BACKUP_MIN_INTERVAL:
            return None
        self._last_backup = now
        name = "config-%s.json" % time.strftime("%Y%m%d-%H%M%S")
        dst = os.path.join(self.backup_dir, name)
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            out.write(src.read())
        for old in self.list_backups()[MAX_BACKUPS:]:
            try:
                os.remove(os.path.join(self.backup_dir, old["name"]))
            except OSError:
                pass
        return name

    def list_backups(self):
        files = sorted(glob.glob(os.path.join(self.backup_dir, "config-*.json")), reverse=True)
        return [{"name": os.path.basename(f), "size": os.path.getsize(f),
                 "time": os.path.getmtime(f)} for f in files]

    def create_backup(self):
        with self._lock:
            return self._maybe_backup(force=True)

    def restore_backup(self, name):
        if os.path.basename(name) != name or not name.startswith("config-"):
            raise ValidationError("invalid backup name")
        path = os.path.join(self.backup_dir, name)
        if not os.path.exists(path):
            raise ValidationError("backup not found")
        with open(path, encoding="utf-8") as f:
            self.replace_all(json.load(f), "restored backup %s" % name)

    def replace_all(self, data, reason="config imported"):
        cfg = validate_config(data)
        with self._lock:
            self._maybe_backup(force=True)
            self._cfg = cfg
            self._write(backup=False)
        events.add("config", reason)
        self._notify(SECTIONS + ("devices",))

    # -- reading -----------------------------------------------------------
    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._cfg)

    def section(self, name) -> dict:
        with self._lock:
            return copy.deepcopy(self._cfg[name])

    # -- settings ----------------------------------------------------------
    def update_settings(self, sections: dict) -> dict:
        if not isinstance(sections, dict):
            raise ValidationError("settings must be an object")
        changed = {}
        with self._lock:
            for name, data in sections.items():
                if name not in SECTIONS:
                    raise ValidationError("unknown settings section %r" % name)
                merged = dict(self._cfg[name])
                merged.update(data or {})
                new = validate_section(name, merged)
                if new != self._cfg[name]:
                    changed[name] = new
            if changed:
                self._cfg.update(changed)
                self._write()
        if changed:
            events.add("config", "settings changed: %s" % ", ".join(sorted(changed)))
            self._notify(changed)
        return {k: copy.deepcopy(self._cfg[k]) for k in SECTIONS}

    # -- devices -----------------------------------------------------------
    def devices(self) -> list:
        with self._lock:
            return copy.deepcopy(self._cfg["devices"])

    def device(self, dev_id) -> dict | None:
        with self._lock:
            d = next((d for d in self._cfg["devices"] if d["id"] == dev_id), None)
            return copy.deepcopy(d)

    def device_by_mac(self, mac) -> dict | None:
        mac = netutil.normalize_mac(mac)
        with self._lock:
            d = next((d for d in self._cfg["devices"] if d["mac"] == mac), None)
            return copy.deepcopy(d)

    def add_device(self, data, source="manual"):
        with self._lock:
            data = dict(data)
            data["source"] = source
            dev, warnings = validate_device(data, self._cfg)
            self._cfg["devices"].append(dev)
            self._write()
        events.add("devices", "added %s (%s -> %s)" % (_label(dev), dev["mac"], dev["ip"]),
                   device=dev["id"])
        self._notify({"devices"})
        return copy.deepcopy(dev), warnings

    def update_device(self, dev_id, data):
        with self._lock:
            idx = next((i for i, d in enumerate(self._cfg["devices"]) if d["id"] == dev_id), None)
            if idx is None:
                raise KeyError(dev_id)
            old = self._cfg["devices"][idx]
            dev, warnings = validate_device(data, self._cfg, existing_id=dev_id)
            if dev == old:
                return copy.deepcopy(dev), warnings
            self._cfg["devices"][idx] = dev
            self._write()
        if old["ip"] != dev["ip"]:
            events.add("devices", "%s: IP changed %s -> %s (applies at the device's next DHCP "
                       "renewal or reconnect)" % (_label(dev), old["ip"], dev["ip"]), device=dev_id)
        else:
            events.add("devices", "updated %s" % _label(dev), device=dev_id)
        self._notify({"devices"})
        return copy.deepcopy(dev), warnings

    def set_own_name(self, dev_id, name):
        """Store the hostname a device reports itself (DHCP option 12). No backup/event."""
        with self._lock:
            for d in self._cfg["devices"]:
                if d["id"] == dev_id and d["own_name"] != name:
                    d["own_name"] = name
                    self._write(backup=False)
                    return True
        return False

    # -- groups ------------------------------------------------------------
    def groups(self) -> list:
        with self._lock:
            return copy.deepcopy(self._cfg["groups"])

    def add_group(self, data):
        with self._lock:
            grp = validate_group(data, self._cfg)
            self._cfg["groups"].append(grp)
            self._write()
        events.add("devices", "group %s created" % grp["name"])
        self._notify({"groups"})
        return copy.deepcopy(grp)

    def update_group(self, group_id, data):
        with self._lock:
            idx = next((i for i, g in enumerate(self._cfg["groups"]) if g["id"] == group_id), None)
            if idx is None:
                raise KeyError(group_id)
            grp = validate_group(data, self._cfg, existing_id=group_id)
            self._cfg["groups"][idx] = grp
            self._write()
        self._notify({"groups"})
        return copy.deepcopy(grp)

    def delete_group(self, group_id):
        """Delete a group; its devices become ungrouped."""
        with self._lock:
            idx = next((i for i, g in enumerate(self._cfg["groups"]) if g["id"] == group_id), None)
            if idx is None:
                raise KeyError(group_id)
            grp = self._cfg["groups"].pop(idx)
            moved = 0
            for d in self._cfg["devices"]:
                if d["group"] == group_id:
                    d["group"] = ""
                    moved += 1
            self._write()
        events.add("devices", "group %s deleted (%d devices ungrouped)" % (grp["name"], moved))
        self._notify({"groups", "devices"})
        return grp

    def order_groups(self, ids):
        with self._lock:
            by_id = {g["id"]: g for g in self._cfg["groups"]}
            if sorted(ids) != sorted(by_id):
                raise ValidationError("the new order must contain every group exactly once")
            self._cfg["groups"] = [by_id[i] for i in ids]
            self._write()
        self._notify({"groups"})

    def delete_device(self, dev_id):
        with self._lock:
            idx = next((i for i, d in enumerate(self._cfg["devices"]) if d["id"] == dev_id), None)
            if idx is None:
                raise KeyError(dev_id)
            dev = self._cfg["devices"].pop(idx)
            self._write()
        events.add("devices", "deleted %s (%s, %s)" % (_label(dev), dev["mac"], dev["ip"]))
        self._notify({"devices"})
        return dev
