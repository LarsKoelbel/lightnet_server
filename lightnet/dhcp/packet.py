"""DHCPv4 packet parsing / building (RFC 2131 / 2132). Standard library only."""
from __future__ import annotations

import socket
import struct

from .. import netutil

MAGIC = b"\x63\x82\x53\x63"
HEADER = struct.Struct("!BBBBIHH4s4s4s4s16s64s128s4s")  # 240 bytes incl. magic cookie

BOOTREQUEST, BOOTREPLY = 1, 2

DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE, INFORM = 1, 2, 3, 4, 5, 6, 7, 8
MSG_NAMES = {1: "DISCOVER", 2: "OFFER", 3: "REQUEST", 4: "DECLINE", 5: "ACK",
             6: "NAK", 7: "RELEASE", 8: "INFORM"}

OPT_PAD = 0
OPT_SUBNET_MASK = 1
OPT_ROUTER = 3
OPT_DNS = 6
OPT_HOSTNAME = 12
OPT_DOMAIN = 15
OPT_BROADCAST = 28
OPT_REQUESTED_IP = 50
OPT_LEASE_TIME = 51
OPT_MSG_TYPE = 53
OPT_SERVER_ID = 54
OPT_PARAM_LIST = 55
OPT_MESSAGE = 56
OPT_RENEWAL_T1 = 58
OPT_REBIND_T2 = 59
OPT_VENDOR_CLASS = 60
OPT_CLIENT_ID = 61
OPT_END = 255

FLAG_BROADCAST = 0x8000


class DhcpPacket:
    def __init__(self):
        self.op = BOOTREQUEST
        self.htype = 1
        self.hlen = 6
        self.hops = 0
        self.xid = 0
        self.secs = 0
        self.flags = 0
        self.ciaddr = "0.0.0.0"
        self.yiaddr = "0.0.0.0"
        self.siaddr = "0.0.0.0"
        self.giaddr = "0.0.0.0"
        self.chaddr = b"\x00" * 16
        self.options: dict[int, bytes] = {}

    # -- convenience ---------------------------------------------------------
    @property
    def mac(self) -> str:
        return netutil.bytes_to_mac(self.chaddr[:6])

    @property
    def msg_type(self) -> int | None:
        v = self.options.get(OPT_MSG_TYPE)
        return v[0] if v else None

    def opt_ip(self, code) -> str | None:
        v = self.options.get(code)
        if v and len(v) >= 4:
            return socket.inet_ntoa(v[:4])
        return None

    def opt_str(self, code) -> str:
        v = self.options.get(code)
        if not v:
            return ""
        return v.rstrip(b"\x00").decode("utf-8", "replace").strip()

    # -- parsing -------------------------------------------------------------
    @classmethod
    def parse(cls, data: bytes) -> "DhcpPacket":
        if len(data) < HEADER.size:
            raise ValueError("packet too short")
        f = HEADER.unpack_from(data)
        if f[14] != MAGIC:
            raise ValueError("not a DHCP packet (bad magic cookie)")
        p = cls()
        (p.op, p.htype, p.hlen, p.hops, p.xid, p.secs, p.flags) = f[:7]
        p.ciaddr, p.yiaddr, p.siaddr, p.giaddr = (socket.inet_ntoa(x) for x in f[7:11])
        p.chaddr = f[11]
        p.options = cls._parse_options(data[HEADER.size:])
        return p

    @staticmethod
    def _parse_options(buf: bytes) -> dict:
        opts = {}
        i = 0
        while i < len(buf):
            code = buf[i]
            if code == OPT_PAD:
                i += 1
                continue
            if code == OPT_END:
                break
            if i + 1 >= len(buf):
                break
            length = buf[i + 1]
            value = buf[i + 2:i + 2 + length]
            # RFC 3396: repeated options are concatenated
            opts[code] = opts.get(code, b"") + value
            i += 2 + length
        return opts

    # -- building ------------------------------------------------------------
    def build(self) -> bytes:
        head = HEADER.pack(
            self.op, self.htype, self.hlen, self.hops, self.xid, self.secs, self.flags,
            socket.inet_aton(self.ciaddr), socket.inet_aton(self.yiaddr),
            socket.inet_aton(self.siaddr), socket.inet_aton(self.giaddr),
            self.chaddr.ljust(16, b"\x00")[:16], b"\x00" * 64, b"\x00" * 128, MAGIC)
        out = bytearray(head)
        # message type first (some clients expect it)
        order = sorted(self.options, key=lambda c: (c != OPT_MSG_TYPE, c))
        for code in order:
            value = self.options[code]
            for i in range(0, max(len(value), 1), 255):
                chunk = value[i:i + 255]
                out += bytes((code, len(chunk))) + chunk
        out.append(OPT_END)
        if len(out) < 300:  # BOOTP minimum size, some clients drop smaller packets
            out += b"\x00" * (300 - len(out))
        return bytes(out)

    def reply(self, msg_type: int) -> "DhcpPacket":
        r = DhcpPacket()
        r.op = BOOTREPLY
        r.htype, r.hlen = self.htype, self.hlen
        r.xid = self.xid
        r.flags = self.flags
        r.giaddr = self.giaddr
        r.chaddr = self.chaddr
        r.options[OPT_MSG_TYPE] = bytes((msg_type,))
        return r

    def set_ip(self, code, ip):
        self.options[code] = socket.inet_aton(ip)

    def set_ips(self, code, ips):
        self.options[code] = b"".join(socket.inet_aton(ip) for ip in ips)

    def set_u32(self, code, value):
        self.options[code] = struct.pack("!I", int(value))

    def set_str(self, code, value):
        self.options[code] = value.encode("utf-8")

    def __repr__(self):
        return "<DhcpPacket %s xid=%08x mac=%s ciaddr=%s yiaddr=%s>" % (
            MSG_NAMES.get(self.msg_type, self.msg_type), self.xid, self.mac, self.ciaddr, self.yiaddr)
