"""Ethernet or WiFi? A bridged access point makes WiFi clients look exactly like wired ones to
the server, so this can only be a manual setting or a guess from clear indicators."""
from __future__ import annotations

import re

from . import netutil

_MOBILE_NAME = re.compile(r"iphone|ipad|android|galaxy|pixel|xiaomi|redmi|huawei|oneplus|\bphone\b|tablet",
                          re.I)


def detect(dev: dict, lease: dict | None):
    """Return (kind, reason): ('wifi', why) if there is a clear WiFi indicator, else (None, '')."""
    if netutil.is_random_mac(dev["mac"]):
        return "wifi", "randomized MAC address (phones, tablets and laptops use these on WiFi)"
    vendor = (lease or {}).get("vendor_class", "")
    if vendor.lower().startswith("android-dhcp"):
        return "wifi", "Android device (DHCP vendor class %s)" % vendor
    name = " ".join(x for x in (dev.get("own_name"), (lease or {}).get("hostname")) if x)
    if name and _MOBILE_NAME.search(name):
        return "wifi", "reported name %r looks like a phone or tablet" % name
    return None, ""


def effective(dev: dict, lease: dict | None) -> dict:
    """{'value': 'ethernet'|'wifi', 'source': 'manual'|'detected'|'default', 'reason': str}"""
    if dev.get("connection") in ("ethernet", "wifi"):
        return {"value": dev["connection"], "source": "manual", "reason": "set manually"}
    kind, reason = detect(dev, lease)
    if kind:
        return {"value": kind, "source": "detected", "reason": reason}
    return {"value": "ethernet", "source": "default",
            "reason": "no WiFi indicators found (assumed ethernet)"}
