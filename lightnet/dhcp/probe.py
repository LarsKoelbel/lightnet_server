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
    """Send ARP requests for target_ip and return True if any host answers.

    Returns False if probing is not possible (not Linux / no permission).
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP))
    except (OSError, AttributeError):
        return False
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
                return False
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
                return True
    except OSError:
        return False
    finally:
        s.close()
