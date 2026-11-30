"""DNS server for the lighting network.

* local names (device hostnames, the server itself, extra records) are answered directly
* everything else is forwarded to the upstream resolvers (WAN side) and cached
* nothing private leaks upstream: unknown names under the local domain, single-label names and
  reverse lookups for private addresses are answered locally (NXDOMAIN)
* clients without internet access get REFUSED for public names (unless configured otherwise)
"""
from __future__ import annotations

import collections
import concurrent.futures
import ipaddress
import random
import socket
import struct
import sys
import threading
import time

from ..config import ConfigStore, device_label
from ..events import events
from . import message as M
from .querylog import QueryLog

SO_BINDTODEVICE = 25
UPSTREAM_TIMEOUT = 2.0
DOWN_HOLD = 10          # seconds to fail fast after the upstream stopped answering
MAX_PENDING = 64        # queued upstream lookups; beyond that answer SERVFAIL immediately
PRIVATE_NETS = [ipaddress.IPv4Network(n) for n in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8")]


# ---------------------------------------------------------------------------
# local names
# ---------------------------------------------------------------------------

class LocalTable:
    def __init__(self, cfg: dict):
        dns, net = cfg["dns"], cfg["network"]
        self.domain = dns["domain"]
        self.ttl = dns["ttl"]
        self.forward = {}   # fqdn -> (ip, source)
        self.reverse = {}   # ip -> fqdn
        self.bare = dns["resolve_bare_names"]

        def add(fqdn, ip, source):
            fqdn = fqdn.lower().strip(".")
            if fqdn and fqdn not in self.forward:
                self.forward[fqdn] = (ip, source)
                self.reverse.setdefault(ip, fqdn)

        if dns["server_hostname"]:
            add("%s.%s" % (dns["server_hostname"], self.domain), net["server_ip"], "this server")
        for d in cfg["devices"]:
            if d["hostname"]:
                add("%s.%s" % (d["hostname"], self.domain), d["ip"], device_label(d))
        for r in dns["extra_records"]:
            name = r["name"] if "." in r["name"] else "%s.%s" % (r["name"], self.domain)
            add(name, r["ip"], "extra record")

    def lookup(self, name: str):
        name = name.lower().strip(".")
        hit = self.forward.get(name)
        if hit is None and self.bare and "." not in name:
            hit = self.forward.get("%s.%s" % (name, self.domain))
        return hit

    def is_local_zone(self, name: str) -> bool:
        name = name.lower().strip(".")
        return name == self.domain or name.endswith("." + self.domain)

    def records(self):
        return [{"name": n, "ip": ip, "source": src} for n, (ip, src) in sorted(self.forward.items())]


def ptr_to_ip(name: str):
    labels = name.lower().strip(".").split(".")
    if len(labels) != 6 or labels[-2:] != ["in-addr", "arpa"]:
        return None
    try:
        return str(ipaddress.IPv4Address(".".join(reversed(labels[:4]))))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# upstream forwarding + cache
# ---------------------------------------------------------------------------

class DnsCache:
    def __init__(self, size=5000, max_ttl=3600):
        self.size, self.max_ttl = size, max_ttl
        self._d = collections.OrderedDict()
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get(self, key, qid):
        now = time.time()
        with self._lock:
            e = self._d.get(key)
            if not e:
                self.misses += 1
                return None
            resp, stored, ttl = e
            if now - stored >= ttl:
                del self._d[key]
                self.misses += 1
                return None
            self._d.move_to_end(key)
            self.hits += 1
        return M.age_response(resp, qid, int(now - stored))

    def fresh(self, key) -> bool:
        with self._lock:
            e = self._d.get(key)
            return bool(e) and time.time() - e[1] < e[2]

    def put(self, key, resp):
        try:
            rcode, tc, ttl = M.response_info(resp)
        except (ValueError, struct.error):
            return
        if tc or ttl is None or ttl <= 0 or rcode not in (M.NOERROR, M.NXDOMAIN):
            return
        with self._lock:
            self._d[key] = (resp, time.time(), min(ttl, self.max_ttl))
            self._d.move_to_end(key)
            while len(self._d) > self.size:
                self._d.popitem(last=False)

    def clear(self):
        with self._lock:
            self._d.clear()

    def __len__(self):
        return len(self._d)


class Forwarder:
    def __init__(self, upstreams_fn, online_fn=None, cache: DnsCache | None = None, port: int = 53):
        self.port = port
        self.down_until = 0.0  # upstream not answering: fail fast until then
        self.upstreams_fn = upstreams_fn
        self.online_fn = online_fn or (lambda: True)
        self.cache = cache or DnsCache()

    def forward(self, q: M.Query):
        """Returns (response bytes or None, source) with source in cached/forwarded/offline/servfail."""
        key = (q.qname.lower(), q.qtype, q.qclass)
        hit = self.cache.get(key, q.id)
        if hit is not None:
            return hit, "cached"
        if self.online_fn() is False:
            return None, "offline"
        if time.time() < self.down_until:
            return None, "upstream down"
        servers = self.upstreams_fn()
        if not servers:
            return None, "no upstream"
        for server in servers[:3]:
            resp = self._udp(server, q.raw, self.port)
            if resp is not None:
                try:
                    tc = M.response_info(resp)[1]
                except (ValueError, struct.error):
                    continue
                if tc:
                    resp = self._tcp(server, q.raw, self.port) or resp
                self.cache.put(key, resp)
                self.down_until = 0.0
                return M.with_id(resp, q.id), "forwarded"
        # nobody answered: don't make every following query wait for the same timeouts
        if not self.down_until:
            events.add("dns", "upstream DNS (%s) not answering - failing fast for %d s"
                       % (", ".join(servers[:3]), DOWN_HOLD), "warn")
        self.down_until = time.time() + DOWN_HOLD
        return None, "servfail"

    @staticmethod
    def _udp(server, raw, port=53):
        qid = random.randint(0, 0xFFFF)
        msg = struct.pack("!H", qid) + raw[2:]
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(UPSTREAM_TIMEOUT)
        try:
            s.connect((server, port))
            s.send(msg)
            deadline = time.time() + UPSTREAM_TIMEOUT
            while time.time() < deadline:
                resp = s.recv(4096)
                if len(resp) >= 12 and struct.unpack_from("!H", resp)[0] == qid \
                        and resp[2] & 0x80:
                    return resp
        except OSError:
            return None
        finally:
            s.close()
        return None

    @staticmethod
    def _tcp(server, raw, port=53):
        qid = random.randint(0, 0xFFFF)
        msg = struct.pack("!H", qid) + raw[2:]
        try:
            with socket.create_connection((server, port), timeout=UPSTREAM_TIMEOUT) as s:
                s.sendall(struct.pack("!H", len(msg)) + msg)
                return _recv_tcp_msg(s)
        except OSError:
            return None


def _recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _recv_tcp_msg(s):
    head = _recv_exact(s, 2)
    if not head:
        return None
    return _recv_exact(s, struct.unpack("!H", head)[0])


# ---------------------------------------------------------------------------
# protocol logic
# ---------------------------------------------------------------------------

class DnsLogic:
    def __init__(self, store: ConfigStore, forwarder: Forwarder | None, qlog: QueryLog,
                 access_fn=None):
        self.store = store
        self.forwarder = forwarder        # None = answer local names only
        self.qlog = qlog
        self.access_fn = access_fn or (lambda ip: True)
        self._table = None
        self._lock = threading.Lock()
        self.stats = collections.Counter()
        store.on_change(lambda sections: self.invalidate())

    def invalidate(self):
        with self._lock:
            self._table = None

    def table(self) -> LocalTable:
        with self._lock:
            if self._table is None:
                self._table = LocalTable(self.store.get())
            return self._table

    def _client(self, cfg, ip):
        dev = next((d for d in cfg["devices"] if d["ip"] == ip), None)
        if dev:
            return "dev:%s" % dev["id"], device_label(dev)
        return "ip:%s" % ip, ""

    def resolve(self, data: bytes, client_ip: str, udp=True, log=True) -> bytes | None:
        try:
            q = M.parse_query(data)
        except (ValueError, struct.error, UnicodeError):
            self.stats["invalid"] += 1
            return M.error_response(data, M.FORMERR)
        self.stats["queries"] += 1
        if q.opcode != 0:
            return M.build_response(q, M.NOTIMP, authoritative=False)
        if q.qdcount != 1:
            return M.build_response(q, M.FORMERR, authoritative=False)
        resp, result, external = self._answer(q, client_ip)
        self.stats[result] += 1
        if log and self.store.section("dns")["log_queries"]:
            cfg = self.store.get()
            key, label = self._client(cfg, client_ip)
            self.qlog.add(key, client_ip, label, q.qname.lower().strip("."), M.type_name(q.qtype),
                          result, external)
        if resp is not None and udp and len(resp) > q.udp_size:
            return M.truncated(q)
        return resp

    def needs_upstream(self, data: bytes, client_ip: str) -> bool:
        """True only if answering this query means asking the internet (can be slow).
        Everything else - local names, cache hits, refusals - is answered inline."""
        try:
            q = M.parse_query(data)
        except (ValueError, struct.error, UnicodeError):
            return False
        if q.opcode != 0 or q.qdcount != 1 or self.forwarder is None:
            return False
        if self._local(q) is not None:
            return False
        if not self.store.section("dns")["forward_for_blocked"] and not self.access_fn(client_ip):
            return False
        return not self.forwarder.cache.fresh((q.qname.lower(), q.qtype, q.qclass))

    def _local(self, q):
        """Answer that needs no internet, or None. Returns (response, result word, external?)."""
        t = self.table()
        name = q.qname.lower().strip(".")
        hit = t.lookup(name)
        if hit:
            if q.qtype in (M.A, M.ANY):
                ans = [(M.A, t.ttl, socket.inet_aton(hit[0]))]
                return M.build_response(q, M.NOERROR, ans), "local", False
            return M.build_response(q, M.NOERROR), "local", False  # exists, but no such type
        if t.is_local_zone(name) or (name and "." not in name):
            return M.build_response(q, M.NXDOMAIN), "nxdomain", False
        if q.qtype == M.PTR and name.endswith(".in-addr.arpa"):
            ip = ptr_to_ip(name)
            if ip and ip in t.reverse:
                rdata = M.encode_name(t.reverse[ip])
                return M.build_response(q, M.NOERROR, [(M.PTR, t.ttl, rdata)]), "local", False
            if ip and any(ipaddress.IPv4Address(ip) in n for n in PRIVATE_NETS):
                return M.build_response(q, M.NXDOMAIN), "nxdomain", False
        if not name:
            return M.build_response(q, M.REFUSED, authoritative=False), "refused", False
        return None

    def _answer(self, q, client_ip):
        """Returns (response, result word, external?)."""
        local = self._local(q)
        if local is not None:
            return local
        if self.forwarder is None:
            return M.build_response(q, M.SERVFAIL, authoritative=False), "not forwarded", True
        cfg_dns = self.store.section("dns")
        if not cfg_dns["forward_for_blocked"] and not self.access_fn(client_ip):
            return M.build_response(q, M.REFUSED, authoritative=False), "blocked", True
        resp, source = self.forwarder.forward(q)
        if resp is None:
            return M.build_response(q, M.SERVFAIL, authoritative=False), source, True
        return resp, source, True


# ---------------------------------------------------------------------------
# socket service
# ---------------------------------------------------------------------------

class DnsService:
    def __init__(self, store: ConfigStore, logic: DnsLogic, port: int = 53):
        self.store = store
        self.logic = logic
        self.port = port
        self.state, self.detail = "stopped", ""
        self._stop = threading.Event()
        self._threads = []
        self._socks = []
        self._pool = None
        self._tcp_pool = None
        self._pending = 0
        self._pending_lock = threading.Lock()

    def start(self):
        if self._threads:
            return
        net = self.store.section("network")
        ifname = net["lan_interface"]
        self._stop.clear()
        try:
            udp = self._socket(socket.SOCK_DGRAM, ifname)
            tcp = self._socket(socket.SOCK_STREAM, ifname)
            tcp.listen(16)
        except OSError as e:
            for s in self._socks:
                s.close()
            self._socks = []
            self.state = "error"
            self.detail = "cannot open port %d on %s: %s (is another DNS server running?)" % (
                self.port, ifname, e)
            events.add("dns", self.detail, "error")
            return
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="dns")
        self._tcp_pool = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="dns-tcp")
        self._threads = [threading.Thread(target=self._udp_loop, args=(udp,), name="dns-udp", daemon=True),
                         threading.Thread(target=self._tcp_loop, args=(tcp,), name="dns-tcp", daemon=True)]
        for t in self._threads:
            t.start()
        self.state, self.detail = "running", "listening on %s:%d" % (ifname, self.port)
        events.add("dns", "DNS server started on %s" % ifname)

    def _socket(self, kind, ifname):
        s = socket.socket(socket.AF_INET, kind)
        self._socks.append(s)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if sys.platform.startswith("linux"):
            s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, ifname.encode() + b"\0")
        s.bind(("0.0.0.0", self.port))
        s.settimeout(1.0)
        return s

    def stop(self):
        self._stop.set()
        for t in self._threads:
            t.join(3)
        for s in self._socks:
            s.close()
        self._threads, self._socks = [], []
        for pool in (self._pool, self._tcp_pool):
            if pool:
                pool.shutdown(wait=False)
        self._pool = self._tcp_pool = None
        if self.state == "running":
            events.add("dns", "DNS server stopped")
            self.state, self.detail = "stopped", ""

    def restart(self):
        self.stop()
        self.start()

    def _udp_loop(self, sock):
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                time.sleep(0.5)
                continue
            if not self.logic.needs_upstream(data, addr[0]):
                self._handle_udp(sock, data, addr)  # local / cached: answer right here, no waiting
                continue
            with self._pending_lock:
                busy = self._pending >= MAX_PENDING
                if not busy:
                    self._pending += 1
            if busy:  # internet lookups are piling up: don't queue more, fail fast
                try:
                    q = M.parse_query(data)
                    sock.sendto(M.build_response(q, M.SERVFAIL, authoritative=False), addr)
                except (ValueError, struct.error, OSError, UnicodeError):
                    pass
                continue
            self._pool.submit(self._handle_upstream_udp, sock, data, addr)

    def _handle_upstream_udp(self, sock, data, addr):
        try:
            self._handle_udp(sock, data, addr)
        finally:
            with self._pending_lock:
                self._pending -= 1

    def _handle_udp(self, sock, data, addr):
        try:
            resp = self.logic.resolve(data, addr[0], udp=True)
            if resp:
                sock.sendto(resp, addr)
        except Exception as e:  # never let one query kill the server
            events.add("dns", "error answering %s: %s" % (addr[0], e), "error")

    def _tcp_loop(self, sock):
        while not self._stop.is_set():
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                time.sleep(0.5)
                continue
            self._tcp_pool.submit(self._handle_tcp, conn, addr)

    def _handle_tcp(self, conn, addr):
        conn.settimeout(10)
        try:
            with conn:
                while not self._stop.is_set():
                    data = _recv_tcp_msg(conn)
                    if not data:
                        return
                    resp = self.logic.resolve(data, addr[0], udp=False)
                    if resp:
                        conn.sendall(struct.pack("!H", len(resp)) + resp)
        except OSError:
            pass
        except Exception as e:
            events.add("dns", "error answering %s (tcp): %s" % (addr[0], e), "error")

    def status(self):
        st = self.logic.stats
        cache = self.logic.forwarder.cache if self.logic.forwarder else None
        return {"state": self.state, "detail": self.detail,
                "stats": {"queries": st["queries"], "local": st["local"], "forwarded": st["forwarded"],
                          "cached": st["cached"], "blocked": st["blocked"],
                          "failed": st["servfail"] + st["offline"] + st["no upstream"] + st["upstream down"],
                          "cache_entries": len(cache) if cache else 0}}


def upstream_from_resolv_conf(path="/etc/resolv.conf"):
    out = []
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    out.append(parts[1])
    except OSError:
        pass
    return out


def clean_upstreams(candidates, own_ips):
    """Only IPv4, no loopback, never ourselves (would loop)."""
    out = []
    for ip in candidates:
        try:
            a = ipaddress.IPv4Address(ip.split("%")[0])
        except ValueError:
            continue
        if a.is_loopback or str(a) in own_ips or str(a) in out:
            continue
        out.append(str(a))
    return out
