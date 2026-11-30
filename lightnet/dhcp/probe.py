"""ARP probe: is an IPv4 address already in use on the LAN? (Linux, root only)."""
from __future__ import annotations

import select
import socket
import struct
import sys
import time

from .. import netutil

ETH_P_ARP = 0x0806


def arp_in_use(ifname: str, target_ip: str, src_ip: str, src_mac: str,
               timeout: float = 0.4) -> bool:
    """True if any host answers ARP for target_ip (False if probing is not possible)."""
    return arp_query(ifname, target_ip, src_ip, src_mac, timeout) is not None


def arp_query(ifname: str, target_ip: str, src_ip: str, src_mac: str,
              timeout: float = 0.4):
    """Send ARP requests for target_ip; return the MAC of the host that answers, or None.

    Returns None if probing is not possible (not Linux / no permission).
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP))
    except (OSError, AttributeError):
        return None
    try:
        s.bind((ifname, ETH_P_ARP))
        mac_b = netutil.mac_to_bytes(src_mac)
        tgt = socket.inet_aton(target_ip)
        frame = (b"\xff" * 6 + mac_b + struct.pack("!H", ETH_P_ARP)
                 + struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)  # ethernet/ipv4 request
                 + mac_b + socket.inet_aton(src_ip) + b"\x00" * 6 + tgt)
        deadline = time.time() + timeout
        next_send = 0.0
        while True:
            now = time.time()
            if now >= deadline:
                return None
            if now >= next_send:
                s.send(frame)
                next_send = now + timeout / 2
            r, _, _ = select.select([s], [], [], min(deadline, next_send) - now)
            if not r:
                continue
            data = s.recv(128)
            if len(data) < 42:
                continue
            op = struct.unpack("!H", data[20:22])[0]
            if op == 2 and data[28:32] == tgt:  # ARP reply from target ip
                return netutil.bytes_to_mac(data[22:28])  # sender hardware address
    except OSError:
        return None
    finally:
        s.close()
