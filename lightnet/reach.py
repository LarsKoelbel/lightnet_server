"""Reachability check for a device: ICMP ping plus an ARP cross-check.

Many lighting devices don't answer ping, but every device on the wire answers ARP. Comparing the
MAC that answers ARP with the device's MAC tells the cases apart:

    ok        answers ping (and ARP, if checked, from the right MAC)
    present   no ping reply, but the device answers ARP (ICMP blocked)
    conflict  the address is answered by a different MAC
    down      no answer at all
"""
from __future__ import annotations

import re
import subprocess
import sys

from . import netutil
from .dhcp.probe import arp_query

_RTT = re.compile(r"time[=<]\s*([\d.]+)\s*ms")


def ping(ip: str, timeout: float = 1.0):
    """One ICMP echo. Returns (reachable, rtt_ms or None)."""
    if sys.platform.startswith("win"):
        cmd = ["ping", "-n", "1", "-w", str(int(timeout * 1000)), ip]
    else:
        cmd = ["ping", "-c", "1", "-n", "-W", str(max(1, int(round(timeout)))), ip]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 3)
    except (OSError, subprocess.TimeoutExpired):
        return False, None
    m = _RTT.search(p.stdout)
    ok = p.returncode == 0 and (m is not None or not sys.platform.startswith("win"))
    return ok, (float(m.group(1)) if (ok and m) else None)


def check_device(cfg: dict, dev: dict, ping_fn=ping, arp_fn=None) -> dict:
    """Ping the device's address and (if it is on the lighting subnet) cross-check with ARP."""
    ip = dev["ip"]
    net = cfg["network"]
    ok, rtt = ping_fn(ip)
    arp_mac = None
    arp_checked = False
    if netutil.parse_ip(ip) in netutil.network_of(net["server_ip"], net["netmask"]):
        if arp_fn is None:
            server_mac = netutil.interface_mac(net["lan_interface"])
            if server_mac:
                def arp_fn(target):
                    return arp_query(net["lan_interface"], target, net["server_ip"], server_mac,
                                     timeout=0.6)
        if arp_fn is not None:
            arp_checked = True
            arp_mac = arp_fn(ip)

    other = arp_mac is not None and arp_mac != dev["mac"]
    if other:
        status = "conflict"
        msg = "%s is answered by a different device (MAC %s)" % (ip, arp_mac)
        if ok:
            msg += " - IP conflict or the device was replaced?"
    elif ok:
        status = "ok"
        msg = "reachable" + (" (%.1f ms)" % rtt if rtt is not None else "")
    elif arp_mac:
        status = "present"
        msg = "no ping reply, but the device is on the network (answers ARP)"
    else:
        status = "down"
        msg = "not reachable"
    return {"status": status, "reachable": ok, "rtt_ms": rtt, "arp_checked": arp_checked,
            "arp_mac": arp_mac, "ip": ip, "message": msg}
