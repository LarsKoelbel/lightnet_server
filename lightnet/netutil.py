"""Small IPv4 / MAC helpers. Standard library only."""
from __future__ import annotations

import ipaddress
import re
import socket
import struct
import sys

_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
_HOSTNAME_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def normalize_mac(mac: str) -> str:
    """Return a MAC as 'aa:bb:cc:dd:ee:ff' or raise ValueError."""
    raw = re.sub(r"[^0-9a-fA-F]", "", str(mac or "")).lower()
    if not _MAC_RE.match(raw):
        raise ValueError("invalid MAC address: %r" % mac)
    return ":".join(raw[i:i + 2] for i in range(0, 12, 2))


def is_random_mac(mac: str) -> bool:
    """Locally administered (randomized/private) MAC: phones, tablets and laptops use these on WiFi."""
    return bool(int(normalize_mac(mac)[:2], 16) & 0x02)


def mac_to_bytes(mac: str) -> bytes:
    return bytes.fromhex(normalize_mac(mac).replace(":", ""))


def bytes_to_mac(b: bytes) -> str:
    return ":".join("%02x" % x for x in b[:6])


def parse_ip(value: str) -> ipaddress.IPv4Address:
    try:
        return ipaddress.IPv4Address(str(value).strip())
    except (ipaddress.AddressValueError, ValueError):
        raise ValueError("invalid IPv4 address: %r" % value)


def ip_to_int(value: str) -> int:
    return int(parse_ip(value))


def int_to_ip(value: int) -> str:
    return str(ipaddress.IPv4Address(value))


def network_of(ip: str, netmask: str) -> ipaddress.IPv4Network:
    return ipaddress.IPv4Network("%s/%s" % (ip, netmask), strict=False)


def validate_netmask(mask: str) -> str:
    try:
        net = ipaddress.IPv4Network("0.0.0.0/%s" % mask)
    except ValueError:
        raise ValueError("invalid netmask: %r" % mask)
    return str(net.netmask)


def validate_hostname(name: str) -> str:
    """A single DNS label (lowercased). Dots are not allowed: the domain is appended."""
    name = str(name or "").strip().lower()
    if not _HOSTNAME_LABEL_RE.match(name):
        raise ValueError(
            "invalid hostname %r: use letters, digits and '-', max 63 chars, "
            "no leading/trailing '-' and no dots" % name)
    return name


def validate_domain(domain: str) -> str:
    domain = str(domain or "").strip().lower().strip(".")
    if not domain:
        raise ValueError("domain must not be empty")
    for label in domain.split("."):
        validate_hostname(label)
    return domain


# ---------------------------------------------------------------------------
# Linux-only interface helpers (used in live mode; return None elsewhere)
# ---------------------------------------------------------------------------

SIOCGIFADDR = 0x8915
SIOCGIFHWADDR = 0x8927


def _ifreq(ifname: str) -> bytes:
    return struct.pack("256s", ifname.encode()[:15])


def interface_ipv4(ifname: str) -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    import fcntl
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        res = fcntl.ioctl(s.fileno(), SIOCGIFADDR, _ifreq(ifname))
        return socket.inet_ntoa(res[20:24])
    except OSError:
        return None
    finally:
        s.close()


def interface_mac(ifname: str) -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    import fcntl
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        res = fcntl.ioctl(s.fileno(), SIOCGIFHWADDR, _ifreq(ifname))
        return bytes_to_mac(res[18:24])
    except OSError:
        return None
    finally:
        s.close()


def interface_is_up(ifname: str) -> bool | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        with open("/sys/class/net/%s/operstate" % ifname) as f:
            return f.read().strip() == "up"
    except OSError:
        return False
