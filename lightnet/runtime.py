"""Runtime: owns the config store, lease store and network services.

In config-only mode everything can be configured, but no DHCP/DNS/gateway is
started, no ports apart from the web UI are opened and the OS network
configuration (NetworkManager) is not touched.
"""
from __future__ import annotations

import os
import sys
import time

from . import __version__, netutil
from .config import ConfigStore
from .dhcp.leases import LeaseStore
from .dhcp.server import DhcpService, pool_stats
from .events import events
from .gateway import Gateway
from .lan import LanManager
from .nm import Nmcli
from .updater import Updater
from .wifi import UplinkMonitor, WifiManager

LIVE, CONFIG_ONLY = "live", "config-only"


class Runtime:
    def __init__(self, config_dir: str, config_only: bool, nm: Nmcli | None = None,
                 install_dir: str | None = None):
        self.mode = CONFIG_ONLY if config_only else LIVE
        self.config_dir = os.path.abspath(config_dir)
        self.store = ConfigStore(self.config_dir)
        self.leases = LeaseStore(None if config_only else os.path.join(self.config_dir, "leases.json"))
        self.dhcp = DhcpService(self.store, self.leases)
        self.nm = nm or Nmcli()
        self.lan = LanManager(self.store, self.nm, self.live)
        self.wifi = WifiManager(self.store, self.nm, self.live)
        self.uplink = UplinkMonitor()
        self.gateway = Gateway(self.store, self.live, self.uplink,
                               os.path.join(self.config_dir, "traffic.json"))
        default_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.updater = Updater(self.store, install_dir or default_dir, self.live)
        self.started_at = time.time()

    @property
    def live(self):
        return self.mode == LIVE

    def start(self):
        self.store.load()
        self.store.on_change(self._config_changed)
        if not self.live:
            events.add("system", "config-only mode: DHCP, DNS, gateway and network configuration "
                       "are NOT applied", "warn")
            return
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            events.add("system", "not running as root: network services will fail", "warn")
        if not self.nm.available():
            events.add("system", "NetworkManager (nmcli) not found: ethernet and WiFi settings "
                       "cannot be applied", "warn")
        self.lan.ensure()
        self.uplink.start()
        self.updater.start_auto_check()
        self.leases.load()
        self.gateway.start()
        if self.store.section("dhcp")["enabled"]:
            self.dhcp.start()
        else:
            events.add("dhcp", "DHCP server is disabled in the settings")

    def stop(self):
        self.updater.stop()
        if self.live:
            self.uplink.stop()
            self.gateway.stop()
            self.dhcp.stop()
            self.leases.save(force=True)

    def _config_changed(self, sections):
        if not self.live:
            return
        if "network" in sections:
            self.lan.ensure_later()
        self.gateway.on_config_change(sections)
        if "wifi" in sections:
            self.wifi.apply_country(self.store.section("wifi")["country"])
        if sections & {"network", "dhcp"}:
            if self.store.section("dhcp")["enabled"]:
                if sections & {"network"} or self.dhcp.state != "running":
                    events.add("dhcp", "restarting DHCP server to apply settings")
                    self.dhcp.restart()
            elif self.dhcp.state == "running":
                self.dhcp.stop()

    # -- status ----------------------------------------------------------------
    def service_status(self):
        cfg = self.store.get()

        def planned(section):
            return {"state": "not_implemented", "enabled": cfg[section]["enabled"],
                    "detail": "coming in a later step"}

        if not self.live:
            dhcp = {"state": "config_only", "enabled": cfg["dhcp"]["enabled"],
                    "detail": "not started (config-only mode)"}
        elif not cfg["dhcp"]["enabled"]:
            dhcp = {"state": "disabled", "enabled": False, "detail": "disabled in settings"}
        else:
            dhcp = dict(self.dhcp.status(), enabled=True)

        if not self.live:
            wifi = {"state": "config_only", "enabled": True, "detail": "not managed in config-only mode"}
        elif not self.nm.available():
            wifi = {"state": "error", "enabled": True, "detail": "NetworkManager not found"}
        else:
            ws = self.wifi.status()
            dev = ws.get("device") or {}
            if ws.get("ssid") and dev.get("state", "").startswith("connected"):
                wifi = {"state": "running", "enabled": True, "detail": "connected to %s" % ws["ssid"]}
            elif ws.get("radio") is False:
                wifi = {"state": "disabled", "enabled": False, "detail": "radio off"}
            else:
                wifi = {"state": "stopped", "enabled": True, "detail": dev.get("state", "not connected")}
        return {"dhcp": dhcp, "dns": planned("dns"), "gateway": self.gateway.status(), "wifi": wifi}

    def interfaces(self):
        net = self.store.section("network")
        out = {}
        for role, key in (("lan", "lan_interface"), ("wan", "wan_interface")):
            name = net[key]
            if self.live:
                out[role] = {"name": name, "ip": netutil.interface_ipv4(name),
                             "mac": netutil.interface_mac(name), "up": netutil.interface_is_up(name)}
            else:
                out[role] = {"name": name, "ip": None, "mac": None, "up": None}
        return out

    def status(self):
        cfg = self.store.get()
        return {
            "version": __version__,
            "mode": self.mode,
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "config_dir": self.config_dir,
            "started_at": self.started_at,
            "time": time.time(),
            "services": self.service_status(),
            "interfaces": self.interfaces(),
            "uplink": self.uplink.status() if self.live else None,
            "network_pending": self.lan.pending(),
            "update": {"available": self.updater.result["available"],
                       "local": (self.updater.local_version() or {}).get("sha", "")[:7]},
            "devices": len(cfg["devices"]),
            "pool": pool_stats(cfg),
            "conflicts": self.leases.conflict_list(),
        }
