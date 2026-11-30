"""Venue WiFi (wlan0) management through NetworkManager, plus an internet
reachability monitor. WiFi passwords are handed to NetworkManager and never
stored or logged by lightnet."""
from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time

from .config import ConfigStore
from .events import events
from .nm import Nmcli, NmError

WIFI_TYPE = "802-11-wireless"
CONNECT_WAIT = 45


class WifiError(ValueError):
    pass


def _validate_ssid(ssid):
    ssid = str(ssid or "")
    if not 1 <= len(ssid.encode("utf-8")) <= 32:
        raise WifiError("SSID must be 1-32 bytes")
    return ssid


def _validate_password(pw):
    pw = str(pw or "")
    if not pw:
        return ""
    if len(pw) == 64 and all(c in "0123456789abcdefABCDEF" for c in pw):
        return pw
    if not 8 <= len(pw) <= 63:
        raise WifiError("WPA password must be 8-63 characters")
    return pw


class WifiManager:
    def __init__(self, store: ConfigStore, nm: Nmcli, live: bool):
        self.store = store
        self.nm = nm
        self.live = live
        self._lock = threading.Lock()
        self._job = None
        self._cache = (0.0, None)

    @property
    def ifname(self):
        return self.store.section("network")["wan_interface"]

    def available(self) -> bool:
        return self.live and self.nm.available()

    def _require(self):
        if not self.live:
            raise WifiError("WiFi control is not available in config-only mode")
        if not self.nm.available():
            raise WifiError("NetworkManager (nmcli) is not installed")

    # -- reading -------------------------------------------------------------
    def status(self, max_age=3.0) -> dict:
        if not self.available():
            return {"available": False,
                    "reason": "config-only mode" if not self.live else "NetworkManager not found"}
        ts, cached = self._cache
        if cached and time.time() - ts < max_age:
            return dict(cached, job=self.job())
        out = {"available": True, "interface": self.ifname, "radio": None, "device": None,
               "ssid": "", "signal": None, "error": ""}
        try:
            out["radio"] = self.nm.run("radio", "wifi").strip() == "enabled"
            out["device"] = self.nm.device_show(self.ifname)
            if out["device"]["state"].startswith("connected"):
                for row in self._list(rescan=False):
                    if row["in_use"]:
                        out["ssid"], out["signal"] = row["ssid"], row["signal"]
                        break
                if not out["ssid"]:
                    out["ssid"] = out["device"]["connection"]
        except NmError as e:
            out["error"] = str(e)
        self._cache = (time.time(), out)
        return dict(out, job=self.job())

    def _list(self, rescan: bool) -> list:
        args = ["device", "wifi", "list", "ifname", self.ifname, "--rescan"]
        fields = "IN-USE,SSID,BSSID,SIGNAL,SECURITY,CHAN,FREQ"
        try:
            rows = self.nm.terse(fields, *args, "yes" if rescan else "no", timeout=30)
        except NmError:
            if not rescan:
                raise
            rows = self.nm.terse(fields, *args, "auto", timeout=30)  # scanning too often
        out = []
        for r in rows:
            if len(r) < 7:
                continue
            freq = "".join(ch for ch in r[6] if ch.isdigit())
            out.append({"in_use": r[0].strip() == "*", "ssid": r[1], "bssid": r[2],
                        "signal": int(r[3]) if r[3].isdigit() else 0,
                        "security": r[4] if r[4] not in ("", "--") else "",
                        "channel": r[5], "band": "5 GHz" if freq and int(freq) >= 4900 else "2.4 GHz"})
        return out

    def scan(self) -> list:
        self._require()
        saved = {s["ssid"] for s in self.saved()}
        best = {}
        for row in self._list(rescan=True):
            if not row["ssid"]:
                continue  # hidden network
            cur = best.get(row["ssid"])
            if cur is None or row["signal"] > cur["signal"]:
                merged = dict(row)
                if cur:
                    merged["in_use"] = cur["in_use"] or row["in_use"]
                    merged["bands"] = sorted(set(cur["bands"]) | {row["band"]})
                else:
                    merged["bands"] = [row["band"]]
                best[row["ssid"]] = merged
            else:
                cur["in_use"] = cur["in_use"] or row["in_use"]
                cur["bands"] = sorted(set(cur["bands"]) | {row["band"]})
        for v in best.values():
            v["saved"] = v["ssid"] in saved
        return sorted(best.values(), key=lambda x: (not x["in_use"], -x["signal"]))

    def saved(self) -> list:
        self._require()
        out = []
        for c in self.nm.connections():
            if c["type"] != WIFI_TYPE:
                continue
            try:
                ssid = "".join(self.nm.connection_get(c["uuid"], "802-11-wireless.ssid"))
            except NmError:
                ssid = c["name"]
            out.append(dict(c, ssid=ssid))
        return sorted(out, key=lambda x: (not x["active"], -x["priority"], x["name"].lower()))

    def _wifi_connection(self, uuid):
        c = next((c for c in self.nm.connections() if c["uuid"] == uuid), None)
        if not c or c["type"] != WIFI_TYPE:
            raise WifiError("saved WiFi network not found")
        return c

    # -- connecting (background job) -----------------------------------------
    def job(self):
        with self._lock:
            return dict(self._job) if self._job else None

    def connect(self, ssid=None, password=None, hidden=False, uuid=None):
        self._require()
        if uuid:
            c = self._wifi_connection(uuid)
            label = c["name"]
        else:
            ssid = _validate_ssid(ssid)
            password = _validate_password(password)
            label = ssid
        with self._lock:
            if self._job and self._job["state"] == "running":
                raise WifiError("already connecting to %s" % self._job["ssid"])
            self._job = {"state": "running", "ssid": label, "message": "", "started": time.time()}
        threading.Thread(target=self._connect_job, args=(ssid, password, bool(hidden), uuid),
                         name="wifi-connect", daemon=True).start()
        return self.job()

    def _connect_job(self, ssid, password, hidden, uuid):
        label = self._job["ssid"]
        created_before = None  # uuids that existed before we created a profile
        try:
            if not uuid:
                existing = [s for s in self.saved() if s["ssid"] == ssid]
                if existing and not password and not hidden:
                    uuid = existing[0]["uuid"]  # use the saved credentials
                else:
                    for s in existing:  # replace old credentials
                        self.nm.run("connection", "delete", "uuid", s["uuid"])
                created_before = {c["uuid"] for c in self.nm.connections()}
            if uuid:
                self.nm.run("--wait", str(CONNECT_WAIT), "connection", "up", "uuid", uuid,
                            "ifname", self.ifname, timeout=CONNECT_WAIT + 15)
            else:
                args = ["--wait", str(CONNECT_WAIT), "device", "wifi", "connect", ssid]
                if password:
                    args += ["password", password]
                args += ["ifname", self.ifname, "name", ssid]
                if hidden:
                    args += ["hidden", "yes"]
                self.nm.run(*args, timeout=CONNECT_WAIT + 15)
            msg = "connected to %s" % label
            ok = True
        except NmError as e:
            ok, msg = False, str(e)
            if "Secrets were required" in msg or "802-1x" in msg.lower():
                msg = "wrong password (or the network needs a login that is not supported)"
            # don't leave a broken profile behind
            if created_before is not None:
                try:
                    for c in self.nm.connections():
                        if c["uuid"] not in created_before and c["type"] == WIFI_TYPE \
                                and not c["active"]:
                            self.nm.run("connection", "delete", "uuid", c["uuid"])
                except NmError:
                    pass
        self._cache = (0.0, None)
        with self._lock:
            self._job.update(state="ok" if ok else "error", message=msg, finished=time.time())
        events.add("wifi", msg if ok else "connecting to %s failed: %s" % (label, msg),
                   "info" if ok else "error")

    # -- other actions ---------------------------------------------------------
    def disconnect(self):
        self._require()
        self.nm.run("device", "disconnect", self.ifname)
        self._cache = (0.0, None)
        events.add("wifi", "disconnected %s" % self.ifname)

    def set_radio(self, on: bool):
        self._require()
        self.nm.run("radio", "wifi", "on" if on else "off")
        self._cache = (0.0, None)
        events.add("wifi", "WiFi radio %s" % ("on" if on else "off"))

    def update_saved(self, uuid, autoconnect=None, priority=None):
        self._require()
        c = self._wifi_connection(uuid)
        args = []
        if autoconnect is not None:
            args += ["connection.autoconnect", "yes" if autoconnect else "no"]
        if priority is not None:
            try:
                priority = int(priority)
            except (TypeError, ValueError):
                raise WifiError("priority must be a number")
            if not -999 <= priority <= 999:
                raise WifiError("priority must be between -999 and 999")
            args += ["connection.autoconnect-priority", str(priority)]
        if args:
            self.nm.run("connection", "modify", "uuid", uuid, *args)
            events.add("wifi", "updated saved network %s" % c["name"])

    def forget(self, uuid):
        self._require()
        c = self._wifi_connection(uuid)
        self.nm.run("connection", "delete", "uuid", uuid)
        self._cache = (0.0, None)
        events.add("wifi", "forgot network %s" % c["name"])

    def apply_country(self, country: str):
        """Set the WiFi regulatory domain (live mode only)."""
        if not self.live:
            return
        if shutil.which("raspi-config"):
            cmd = ["raspi-config", "nonint", "do_wifi_country", country]
        elif shutil.which("iw"):
            cmd = ["iw", "reg", "set", country]
        else:
            events.add("wifi", "cannot set WiFi country: neither raspi-config nor iw found", "warn")
            return
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if p.returncode == 0:
                events.add("wifi", "WiFi country set to %s" % country)
            else:
                events.add("wifi", "setting WiFi country failed: %s" % (p.stderr or p.stdout).strip(),
                           "error")
        except (OSError, subprocess.TimeoutExpired) as e:
            events.add("wifi", "setting WiFi country failed: %s" % e, "error")


class UplinkMonitor:
    """Periodically checks whether the internet is reachable (live mode only)."""

    TARGETS = (("1.1.1.1", 53), ("8.8.8.8", 53), ("9.9.9.9", 53))

    def __init__(self, interval=20):
        self.interval = interval
        self.online = None
        self.checked_at = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name="uplink", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def check_now(self):
        ok = False
        for host, port in self.TARGETS:
            try:
                socket.create_connection((host, port), timeout=3).close()
                ok = True
                break
            except OSError:
                continue
        if ok != self.online and self.online is not None:
            events.add("uplink", "internet is %s" % ("reachable" if ok else "NOT reachable"),
                       "info" if ok else "warn")
        elif self.online is None:
            events.add("uplink", "internet is %s" % ("reachable" if ok else "not reachable"))
        self.online, self.checked_at = ok, time.time()
        return ok

    def _run(self):
        while not self._stop.is_set():
            self.check_now()
            self._stop.wait(self.interval)

    def status(self):
        return {"online": self.online, "checked_at": self.checked_at}
