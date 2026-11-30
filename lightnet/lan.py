"""Lighting network interface (eth0) management through NetworkManager.

lightnet owns one NetworkManager profile ("lightnet-lan") bound to the
lighting interface and keeps it in line with the `network` settings: static
server IP (+ extra addresses), never the default route, no IPv6.

Address changes made from the web UI are applied with a safety net: unless
the change is confirmed within ROLLBACK_SECONDS, the previous settings are
restored. That way a typo can't lock you out of the management UI.
"""
from __future__ import annotations

import threading
import time

from . import netutil
from .config import ConfigStore
from .events import events
from .nm import Nmcli, NmError

PROFILE = "lightnet-lan"
ROLLBACK_SECONDS = 120
LAN_KEYS = ("lan_interface", "server_ip", "netmask", "extra_addresses", "manage_lan")


def prefix_len(netmask: str) -> int:
    return netutil.network_of("0.0.0.0", netmask).prefixlen


def lan_addresses(net: dict) -> list:
    return ["%s/%d" % (net["server_ip"], prefix_len(net["netmask"]))] + list(net["extra_addresses"])


class LanManager:
    def __init__(self, store: ConfigStore, nm: Nmcli, live: bool):
        self.store = store
        self.nm = nm
        self.live = live
        self._lock = threading.RLock()
        self._pending = None
        self._timer = None
        self.last_error = ""

    @property
    def active(self) -> bool:
        """True if lightnet actually configures the interface."""
        return self.live and self.store.section("network")["manage_lan"] and self.nm.available()

    # -- applying ------------------------------------------------------------
    def ensure(self) -> bool:
        """Make the NetworkManager profile match the settings. Returns True if changed."""
        if not self.active:
            return False
        net = self.store.section("network")
        ifname = net["lan_interface"]
        addrs = ",".join(lan_addresses(net))
        props = ["connection.interface-name", ifname,
                 "connection.autoconnect", "yes",
                 "connection.autoconnect-priority", "100",
                 "ipv4.method", "manual",
                 "ipv4.addresses", addrs,
                 "ipv4.gateway", "",
                 "ipv4.dns", "",
                 "ipv4.never-default", "yes",
                 "ipv6.method", "disabled"]
        try:
            names = {c["name"]: c for c in self.nm.connections()}
            changed = False
            if PROFILE not in names:
                self.nm.run("connection", "add", "type", "ethernet", "con-name", PROFILE,
                            "ifname", ifname, *props)
                events.add("network", "created NetworkManager profile %s for %s" % (PROFILE, ifname))
                changed = True
            else:
                cur_addrs = ",".join(self.nm.connection_get(PROFILE, "ipv4.addresses"))
                cur_if = "".join(self.nm.connection_get(PROFILE, "connection.interface-name"))
                if cur_addrs.replace(" ", "") != addrs or cur_if != ifname:
                    self.nm.run("connection", "modify", PROFILE, *props)
                    changed = True
            prof = next((c for c in self.nm.connections() if c["name"] == PROFILE), None)
            if changed or not (prof and prof["active"]):
                try:
                    self.nm.run("--wait", "15", "connection", "up", PROFILE, timeout=25)
                    events.add("network", "%s configured: %s" % (ifname, addrs.replace(",", ", ")))
                except NmError as e:
                    # typically: no cable. NetworkManager activates it when the link comes up.
                    events.add("network", "%s profile saved, but not active yet (%s). It is applied "
                               "automatically when the link comes up." % (ifname, e), "warn")
            self.last_error = ""
            return changed
        except NmError as e:
            self.last_error = str(e)
            events.add("network", "could not configure %s: %s" % (ifname, e), "error")
            return False

    def ensure_later(self, delay=1.0):
        """Apply in the background (lets the HTTP response leave before the IP changes)."""
        def run():
            time.sleep(delay)
            with self._lock:
                self.ensure()
        threading.Thread(target=run, name="lan-apply", daemon=True).start()

    # -- web UI flow with rollback ---------------------------------------------
    def apply(self, values: dict) -> dict:
        """Save new network settings. Returns {"pending": ...} if a rollback timer runs."""
        with self._lock:
            old = self.store.get()
            old_net = old["network"]
            merged = dict(old_net)
            merged.update(values or {})
            changes = {"network": values}
            restore = {"network": old_net}
            new_ip = merged.get("server_ip", old_net["server_ip"])
            if new_ip != old_net["server_ip"]:
                # global DHCP options that point to this server follow the new address
                d = old["dhcp"]
                dhcp_changes = {}
                if d["gateway"] == old_net["server_ip"]:
                    dhcp_changes["gateway"] = new_ip
                if old_net["server_ip"] in d["dns_servers"]:
                    dhcp_changes["dns_servers"] = [new_ip if x == old_net["server_ip"] else x
                                                   for x in d["dns_servers"]]
                if dhcp_changes:
                    changes["dhcp"] = dhcp_changes
                    restore["dhcp"] = {k: d[k] for k in dhcp_changes}
            self.store.update_settings(changes)  # validates; triggers ensure_later()
            new_net = self.store.section("network")
            needs_rollback = self.live and self.nm.available() and \
                (old_net["manage_lan"] or new_net["manage_lan"]) and \
                any(new_net[k] != old_net[k] for k in LAN_KEYS)
            if needs_rollback:
                self._start_pending(restore, old_net["server_ip"], new_net["server_ip"])
            return {"pending": self.pending()}

    def _start_pending(self, restore, old_ip, new_ip):
        self._cancel_timer()
        if self._pending:
            restore = self._pending["restore"]  # keep the original known-good state
            old_ip = self._pending["old_ip"]
        self._pending = {"restore": restore, "old_ip": old_ip, "new_ip": new_ip,
                         "deadline": time.time() + ROLLBACK_SECONDS}
        self._timer = threading.Timer(ROLLBACK_SECONDS, self._expired)
        self._timer.daemon = True
        self._timer.start()
        events.add("network", "network change applied - confirm within %d s or it is reverted"
                   % ROLLBACK_SECONDS, "warn")

    def _cancel_timer(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def pending(self):
        with self._lock:
            if not self._pending:
                return None
            p = self._pending
            return {"old_ip": p["old_ip"], "new_ip": p["new_ip"], "deadline": p["deadline"],
                    "seconds_left": max(0, int(p["deadline"] - time.time()))}

    def confirm(self):
        with self._lock:
            if not self._pending:
                return False
            self._cancel_timer()
            self._pending = None
        events.add("network", "network change confirmed")
        return True

    def revert(self, reason="reverted by user"):
        with self._lock:
            if not self._pending:
                return False
            self._cancel_timer()
            restore = self._pending["restore"]
            self._pending = None
            self.store.update_settings(restore)
        events.add("network", "network change %s - previous settings restored" % reason, "warn")
        return True

    def _expired(self):
        self.revert("not confirmed in time")

    # -- status ---------------------------------------------------------------
    def status(self) -> dict:
        net = self.store.section("network")
        out = {"managed": net["manage_lan"], "nm_available": self.nm.available() if self.live else None,
               "profile": PROFILE, "device": None, "error": self.last_error,
               "pending": self.pending(), "addresses": lan_addresses(net)}
        if self.live and self.nm.available():
            try:
                out["device"] = self.nm.device_show(net["lan_interface"])
            except NmError as e:
                out["error"] = str(e)
        return out
