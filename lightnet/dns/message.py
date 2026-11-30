"""DNS wire format helpers (RFC 1035): just enough to answer local names and to relay,
cache and inspect upstream responses. Standard library only."""
from __future__ import annotations

import ipaddress
import struct

A, NS, CNAME, SOA, PTR, MX, TXT, AAAA, SRV, OPT, HTTPS, ANY = 1, 2, 5, 6, 12, 15, 16, 28, 33, 41, 65, 255
TYPE_NAMES = {1: "A", 2: "NS", 5: "CNAME", 6: "SOA", 12: "PTR", 15: "MX", 16: "TXT", 28: "AAAA",
              33: "SRV", 41: "OPT", 64: "SVCB", 65: "HTTPS", 255: "ANY"}
NOERROR, FORMERR, SERVFAIL, NXDOMAIN, NOTIMP, REFUSED = 0, 1, 2, 3, 4, 5
RCODE_NAMES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 4: "NOTIMP", 5: "REFUSED"}

QR, AA, TC, RD, RA = 0x8000, 0x0400, 0x0200, 0x0100, 0x0080
HEADER = struct.Struct("!HHHHHH")


def type_name(t: int) -> str:
    return TYPE_NAMES.get(t, "TYPE%d" % t)


def read_name(data: bytes, off: int):
    """Return (name, offset after the name in the original position)."""
    labels, jumps, end = [], 0, None
    while True:
        if off >= len(data):
            raise ValueError("name runs past end of message")
        n = data[off]
        if n & 0xC0 == 0xC0:
            if off + 1 >= len(data):
                raise ValueError("bad compression pointer")
            if end is None:
                end = off + 2
            off = ((n & 0x3F) << 8) | data[off + 1]
            jumps += 1
            if jumps > 32:
                raise ValueError("compression loop")
            continue
        if n & 0xC0:
            raise ValueError("unsupported label type")
        off += 1
        if n == 0:
            break
        labels.append(data[off:off + n].decode("ascii", "replace"))
        off += n
    return ".".join(labels), (end if end is not None else off)


def skip_name(data: bytes, off: int) -> int:
    while True:
        if off >= len(data):
            raise ValueError("name runs past end of message")
        n = data[off]
        if n & 0xC0 == 0xC0:
            return off + 2
        off += 1 + n
        if n == 0:
            return off


def encode_name(name: str) -> bytes:
    out = b""
    for label in name.strip(".").split("."):
        if label:
            b = label.encode("ascii")
            if len(b) > 63:
                raise ValueError("label too long")
            out += bytes((len(b),)) + b
    return out + b"\x00"


class Query:
    __slots__ = ("id", "flags", "qname", "qtype", "qclass", "qdcount", "udp_size", "raw", "qend")

    @property
    def opcode(self):
        return (self.flags >> 11) & 0xF


def parse_query(data: bytes) -> Query:
    if len(data) < 12:
        raise ValueError("message too short")
    q = Query()
    q.id, q.flags, q.qdcount, an, ns, ar = HEADER.unpack_from(data)
    q.raw = data
    q.qname, q.qtype, q.qclass, q.qend, q.udp_size = "", 0, 1, 12, 512
    if q.flags & QR:
        raise ValueError("not a query")
    if q.qdcount >= 1:
        q.qname, off = read_name(data, 12)
        if off + 4 > len(data):
            raise ValueError("truncated question")
        q.qtype, q.qclass = struct.unpack_from("!HH", data, off)
        q.qend = off + 4
        # look for EDNS OPT in the additional section (gives the client's UDP size)
        try:
            off = q.qend
            for _ in range(an + ns):
                off = _skip_rr(data, off)
            for _ in range(ar):
                rtype, rclass = struct.unpack_from("!HH", data, skip_name(data, off))
                if rtype == OPT:
                    q.udp_size = max(512, min(rclass, 4096))
                off = _skip_rr(data, off)
        except (ValueError, struct.error):
            pass
    return q


def _skip_rr(data, off):
    off = skip_name(data, off)
    rdlen = struct.unpack_from("!H", data, off + 8)[0]
    return off + 10 + rdlen


def build_response(q: Query, rcode: int, answers=(), authoritative=True) -> bytes:
    """answers: [(type, ttl, rdata_bytes)] - all for the question name."""
    flags = QR | (q.flags & (0xF << 11)) | (q.flags & RD) | RA | (rcode & 0xF)
    if authoritative:
        flags |= AA
    qd = 1 if q.qdcount >= 1 else 0
    out = bytearray(HEADER.pack(q.id, flags, qd, len(answers), 0, 0))
    if qd:
        out += q.raw[12:q.qend]
    for rtype, ttl, rdata in answers:
        out += struct.pack("!HHHIH", 0xC00C, rtype, 1, max(0, int(ttl)), len(rdata)) + rdata
    return bytes(out)


def error_response(data: bytes, rcode: int) -> bytes | None:
    """Minimal reply for messages we cannot parse (echo id, no question)."""
    if len(data) < 2:
        return None
    qid = struct.unpack_from("!H", data)[0]
    return HEADER.pack(qid, QR | RA | rcode, 0, 0, 0, 0)


def truncated(q: Query) -> bytes:
    resp = bytearray(build_response(q, NOERROR, authoritative=False))
    struct.pack_into("!H", resp, 2, struct.unpack_from("!H", resp, 2)[0] | TC)
    return bytes(resp)


def with_id(resp: bytes, qid: int) -> bytes:
    return struct.pack("!H", qid) + resp[2:]


def _walk_rrs(resp: bytes):
    """Yield (offset_of_rr_type, type, ttl_offset, rdata_offset, rdlen, section) for every RR."""
    _, _, qd, an, ns, ar = HEADER.unpack_from(resp)
    off = 12
    for _ in range(qd):
        off = skip_name(resp, off) + 4
    for section, count in (("an", an), ("ns", ns), ("ar", ar)):
        for _ in range(count):
            off = skip_name(resp, off)
            rtype, _rclass, _ttl, rdlen = struct.unpack_from("!HHIH", resp, off)
            yield off, rtype, off + 4, off + 10, rdlen, section
            off += 10 + rdlen


def response_info(resp: bytes):
    """(rcode, truncated, ttl to cache for) - ttl None means: don't cache."""
    flags = struct.unpack_from("!H", resp, 2)[0]
    rcode, tc = flags & 0xF, bool(flags & TC)
    ttls, soa_ttl = [], None
    for _, rtype, ttl_off, _, _, section in _walk_rrs(resp):
        if rtype == OPT:
            continue
        ttl = struct.unpack_from("!I", resp, ttl_off)[0]
        if section == "an":
            ttls.append(ttl)
        elif section == "ns" and rtype == SOA:
            soa_ttl = ttl
    if ttls:
        return rcode, tc, min(ttls)
    if soa_ttl is not None:  # negative answer (NXDOMAIN / no data)
        return rcode, tc, min(soa_ttl, 300)
    return rcode, tc, None


def age_response(resp: bytes, qid: int, age: int) -> bytes:
    """Copy of a cached response with a new id and all TTLs reduced by `age` seconds."""
    out = bytearray(resp)
    struct.pack_into("!H", out, 0, qid)
    if age > 0:
        for _, rtype, ttl_off, _, _, _ in _walk_rrs(resp):
            if rtype == OPT:
                continue  # its "ttl" field holds EDNS flags
            ttl = struct.unpack_from("!I", out, ttl_off)[0]
            struct.pack_into("!I", out, ttl_off, max(0, ttl - age))
    return bytes(out)


def describe_response(resp: bytes) -> dict:
    """Human readable summary for the UI's test box."""
    flags = struct.unpack_from("!H", resp, 2)[0]
    answers = []
    for _off, rtype, ttl_off, rd, rdlen, section in _walk_rrs(resp):
        if section != "an":
            continue
        ttl = struct.unpack_from("!I", resp, ttl_off)[0]
        rdata = resp[rd:rd + rdlen]
        if rtype == A and rdlen == 4:
            data = str(ipaddress.IPv4Address(rdata))
        elif rtype == AAAA and rdlen == 16:
            data = str(ipaddress.IPv6Address(rdata))
        elif rtype in (CNAME, PTR, NS):
            data = read_name(resp, rd)[0]
        else:
            data = "%d bytes" % rdlen
        answers.append({"type": type_name(rtype), "ttl": ttl, "data": data})
    return {"rcode": RCODE_NAMES.get(flags & 0xF, str(flags & 0xF)),
            "authoritative": bool(flags & AA), "answers": answers}
