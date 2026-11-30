"""Runtime: owns the config store, lease store and network services.

In config-only mode everything can be configured, but no DHCP/DNS/gateway is
started and no ports apart from the web UI are opened.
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

LIVE, CONFIG_ONLY = "live", "config-only"


class Runtime:
    def __init__(self, config_dir: str, config_only: bool):
        self.mode = CONFIG_ONLY if config_only else LIVE
        self.config_dir = os.path.abspath(config_dir)
        self.store = ConfigStore(self.config_dir)
        self.leases = LeaseStore(None if config_only else os.path.join(self.config_dir, "leases.json"))
        self.dhcp = DhcpService(self.store, self.leases)
        self.started_at = time.time()

    @property
    def live(self):
        return self.mode == LIVE

    def start(self):
        self.store.load()
        self.store.on_change(self._config_changed)
        if not self.live:
            events.add("system", "config-only mode: DHCP, DNS and gateway are NOT started", "warn")
            return
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            events.add("system", "not running as root: network services will fail", "warn")
        self.leases.load()
        if self.store.section("dhcp")["enabled"]:
            self.dhcp.start()
        else:
            events.add("dhcp", "DHCP server is disabled in the settings")

    def stop(self):
        if self.live:
            self.dhcp.stop()
            self.leases.save(force=True)

    def _config_changed(self, sections):
        if not self.live:
            return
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
            enabled = cfg[section]["enabled"]
            return {"state": "not_implemented", "enabled": enabled,
                    "detail": "coming in a later step"}

        if not self.live:
            dhcp = {"state": "config_only", "enabled": cfg["dhcp"]["enabled"],
                    "detail": "not started (config-only mode)"}
        elif not cfg["dhcp"]["enabled"]:
            dhcp = {"state": "disabled", "enabled": False, "detail": "disabled in settings"}
        else:
            dhcp = dict(self.dhcp.status(), enabled=True)
        return {"dhcp": dhcp, "dns": planned("dns"), "gateway": planned("gateway"),
                "wifi": {"state": "not_implemented", "enabled": True,
                         "detail": "coming in a later step"}}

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
            "devices": len(cfg["devices"]),
            "pool": pool_stats(cfg),
            "conflicts": self.leases.conflict_list(),
        }
