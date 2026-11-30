"""DHCP server: protocol logic (DhcpLogic, testable without sockets) and the
socket thread (DhcpService), bound to the lighting network interface only."""
from __future__ import annotations

import socket
import sys
import threading
import time

from .. import netutil
from ..config import ConfigStore, ValidationError, device_label
from ..events import events
from . import packet as P
from .leases import LeaseStore
from .probe import arp_in_use

SO_BINDTODEVICE = 25
BROADCAST = "255.255.255.255"
CLIENT_PORT, SERVER_PORT = 68, 67


# ---------------------------------------------------------------------------
# address allocation
# ---------------------------------------------------------------------------

def free_addresses(cfg: dict, conflicts=frozenset()):
    """Yield free pool addresses in order (respecting devices, exclusions, conflicts)."""
    d = cfg["dhcp"]
    net = netutil.network_of(cfg["network"]["server_ip"], cfg["network"]["netmask"])
    used = {netutil.ip_to_int(x["ip"]) for x in cfg["devices"]}
    used.add(netutil.ip_to_int(cfg["network"]["server_ip"]))
    used.update(netutil.ip_to_int(ip) for ip in conflicts)
    used.add(int(net.network_address))
    used.add(int(net.broadcast_address))
    excluded = [(netutil.ip_to_int(r["start"]), netutil.ip_to_int(r["end"]))
                for r in d["excluded_ranges"]]
    lo, hi = netutil.ip_to_int(d["pool_start"]), netutil.ip_to_int(d["pool_end"])
    skip_edges = d.get("skip_dot0_dot255", True)
    for n in range(lo, hi + 1):
        if n in used:
            continue
        if skip_edges and (n & 0xFF) in (0, 255):
            continue
        if any(a <= n <= b for a, b in excluded):
            continue
        yield netutil.int_to_ip(n)


def pool_stats(cfg: dict) -> dict:
    d = cfg["dhcp"]
    lo, hi = netutil.ip_to_int(d["pool_start"]), netutil.ip_to_int(d["pool_end"])
    in_pool = sum(1 for x in cfg["devices"] if lo <= netutil.ip_to_int(x["ip"]) <= hi)
    free = 0
    for _ in free_addresses(cfg):
        free += 1
    # usable = what can actually be handed out (without excluded ranges / skipped .0 and .255)
    return {"size": hi - lo + 1, "assigned_in_pool": in_pool, "free": free,
            "usable": free + in_pool}


# ---------------------------------------------------------------------------
# protocol logic
# ---------------------------------------------------------------------------

class DhcpLogic:
    """Turns a request packet into reply packets. No sockets in here."""

    def __init__(self, store: ConfigStore, leases: LeaseStore, server_mac: str | None = None,
                 probe=None):
        self.store = store
        self.leases = leases
        self.server_mac = server_mac
        # probe(ip) -> True if the address is already in use on the wire
        self.probe = probe or (lambda ip: False)

    # -- helpers ---------------------------------------------------------------
    def _options(self, reply: P.DhcpPacket, cfg: dict, dev: dict, with_lease=True):
        net, d = cfg["network"], cfg["dhcp"]
        subnet = netutil.network_of(net["server_ip"], net["netmask"])
        reply.set_ip(P.OPT_SERVER_ID, net["server_ip"])
        reply.set_ip(P.OPT_SUBNET_MASK, net["netmask"])
        reply.set_ip(P.OPT_BROADCAST, str(subnet.broadcast_address))
        if with_lease:
            lt = dev.get("lease_time") or d["lease_time"]
            reply.set_u32(P.OPT_LEASE_TIME, lt)
            reply.set_u32(P.OPT_RENEWAL_T1, lt // 2)
            reply.set_u32(P.OPT_REBIND_T2, lt * 7 // 8)
        gw = self.gateway_for(cfg, dev)
        if gw:
            reply.set_ip(P.OPT_ROUTER, gw)
        dns = self.dns_for(cfg, dev)
        if dns:
            reply.set_ips(P.OPT_DNS, dns)
        if d["send_domain"] and cfg["dns"]["domain"]:
            reply.set_str(P.OPT_DOMAIN, cfg["dns"]["domain"])
        if d["send_hostname"] and dev.get("hostname"):
            reply.set_str(P.OPT_HOSTNAME, dev["hostname"])

    @staticmethod
    def gateway_for(cfg, dev):
        if dev.get("gateway") is None:
            return cfg["dhcp"]["gateway"] if cfg["dhcp"]["offer_gateway"] else ""
        return dev["gateway"]

    @staticmethod
    def dns_for(cfg, dev):
        if dev.get("dns_servers") is None:
            return cfg["dhcp"]["dns_servers"] if cfg["dhcp"]["offer_dns"] else []
        return dev["dns_servers"]

    @staticmethod
    def lease_time_for(cfg, dev):
        return dev.get("lease_time") or cfg["dhcp"]["lease_time"]

    def _allocate(self, mac, own_name):
        """Pick a free pool address for an unknown device and register it."""
        for _attempt in range(20):
            cfg = self.store.get()
            if cfg["dhcp"]["conflict_check"]:
                candidates = free_addresses(cfg, self.leases.conflicts())
            else:
                candidates = free_addresses(cfg)
            ip = next(candidates, None)
            if ip is None:
                return None
            if cfg["dhcp"]["conflict_check"] and self.probe(ip):
                self.leases.add_conflict(ip)
                events.add("dhcp", "%s is already in use by a host without lease (ARP), "
                           "skipping it" % ip, "warn", ip=ip)
                continue
            try:
                dev, _ = self.store.add_device({"mac": mac, "ip": ip, "own_name": own_name},
                                               source="dhcp")
                return dev
            except ValidationError:
                continue  # raced with an edit in the UI - try again
        return None

    # -- main entry ------------------------------------------------------------
    def handle(self, req: P.DhcpPacket) -> list:
        """Return a list of (reply_packet, dest_ip) tuples."""
        if req.op != P.BOOTREQUEST or req.htype != 1 or req.hlen != 6:
            return []
        mt = req.msg_type
        if mt is None:
            return []  # plain BOOTP is not supported
        mac = req.mac
        if self.server_mac and mac == self.server_mac:
            return []
        cfg = self.store.get()
        if req.giaddr != "0.0.0.0":
            events.add("dhcp", "ignored relayed request from %s via %s" % (mac, req.giaddr), "warn")
            return []

        own_name = req.opt_str(P.OPT_HOSTNAME)[:255]
        self.leases.seen(mac, own_name, req.opt_str(P.OPT_VENDOR_CLASS)[:255],
                         P.MSG_NAMES.get(mt, str(mt)))
        dev = next((d for d in cfg["devices"] if d["mac"] == mac), None)
        if dev and own_name and dev["own_name"] != own_name:
            self.store.set_own_name(dev["id"], own_name)
            dev["own_name"] = own_name
        server_ip = cfg["network"]["server_ip"]

        if mt == P.DISCOVER:
            return self._discover(req, cfg, dev, own_name)
        if mt == P.REQUEST:
            return self._request(req, cfg, dev, server_ip)
        if mt == P.DECLINE:
            return self._decline(req, cfg, dev, server_ip)
        if mt == P.RELEASE:
            if dev and req.opt_ip(P.OPT_SERVER_ID) in (None, server_ip):
                self.leases.release(mac)
                events.add("dhcp", "%s released %s" % (device_label(dev), req.ciaddr), device=dev["id"])
            return []
        if mt == P.INFORM:
            if not dev or not dev["dhcp_enabled"]:
                return []
            r = req.reply(P.ACK)
            r.ciaddr = req.ciaddr
            self._options(r, cfg, dev, with_lease=False)
            dest = req.ciaddr if req.ciaddr != "0.0.0.0" else BROADCAST
            return [(r, dest)]
        return []

    def _discover(self, req, cfg, dev, own_name):
        mac = req.mac
        if dev is None:
            if not cfg["dhcp"]["serve_unknown"]:
                events.add("dhcp", "ignored unknown device %s%s (serving unknown devices is off)"
                           % (mac, " (%s)" % own_name if own_name else ""), "warn", mac=mac)
                return []
            dev = self._allocate(mac, own_name)
            if dev is None:
                events.add("dhcp", "no free address in the pool for %s" % mac, "error", mac=mac)
                return []
            events.add("dhcp", "new device %s%s registered with %s"
                       % (mac, " (%s)" % own_name if own_name else "", dev["ip"]),
                       device=dev["id"])
        if not dev["dhcp_enabled"]:
            events.add("dhcp", "ignored %s: DHCP is disabled for this device" % device_label(dev),
                       device=dev["id"])
            return []
        self.leases.offer(mac, dev["ip"])
        r = req.reply(P.OFFER)
        r.yiaddr = dev["ip"]
        r.siaddr = cfg["network"]["server_ip"]
        self._options(r, cfg, dev)
        events.add("dhcp", "OFFER %s to %s" % (dev["ip"], device_label(dev)), "debug",
                   device=dev["id"])
        return [(r, self._dest(req))]

    def _request(self, req, cfg, dev, server_ip):
        mac = req.mac
        server_id = req.opt_ip(P.OPT_SERVER_ID)
        requested = req.opt_ip(P.OPT_REQUESTED_IP) or (
            req.ciaddr if req.ciaddr != "0.0.0.0" else None)
        if server_id and server_id != server_ip:
            # client accepted an offer from another DHCP server
            events.add("dhcp", "%s accepted an offer from another DHCP server (%s)!"
                       % (device_label(dev) if dev else mac, server_id), "warn", mac=mac)
            lease = self.leases.get(mac)
            if lease and lease.get("state") == "offered":
                self.leases.forget(mac)
            return []
        authoritative = cfg["dhcp"]["authoritative"] or server_id == server_ip
        if dev is None:
            if authoritative:
                events.add("dhcp", "NAK unknown device %s requesting %s" % (mac, requested), "info")
                return [(self._nak(req, server_ip), BROADCAST)]
            return []
        if not dev["dhcp_enabled"]:
            return []
        if requested != dev["ip"]:
            if authoritative:
                events.add("dhcp", "NAK %s: requested %s but assigned address is %s "
                           "(device will restart DHCP and get the new address)"
                           % (device_label(dev), requested, dev["ip"]), device=dev["id"])
                return [(self._nak(req, server_ip), BROADCAST)]
            return []
        lease_time = self.lease_time_for(cfg, dev)
        was = self.leases.get(mac) or {}
        self.leases.bind(mac, dev["ip"], lease_time)
        r = req.reply(P.ACK)
        r.yiaddr = dev["ip"]
        r.ciaddr = req.ciaddr
        r.siaddr = server_ip
        self._options(r, cfg, dev)
        renew = was.get("state") == "bound" and was.get("ip") == dev["ip"]
        events.add("dhcp", "%s %s -> %s" % ("renewed" if renew else "ACK", device_label(dev),
                                            dev["ip"]), "debug" if renew else "info",
                   device=dev["id"])
        return [(r, self._dest(req))]

    def _decline(self, req, cfg, dev, server_ip):
        if req.opt_ip(P.OPT_SERVER_ID) not in (None, server_ip):
            return []
        ip = req.opt_ip(P.OPT_REQUESTED_IP)
        if not ip:
            return []
        self.leases.add_conflict(ip)
        self.leases.forget(req.mac)
        name = device_label(dev) if dev else req.mac
        if dev and dev["ip"] == ip and dev["source"] == "dhcp":
            d = cfg["dhcp"]
            in_pool = netutil.ip_to_int(d["pool_start"]) <= netutil.ip_to_int(ip) \
                <= netutil.ip_to_int(d["pool_end"])
            new_ip = next(free_addresses(cfg, self.leases.conflicts()), None) if in_pool else None
            if new_ip:
                try:
                    self.store.update_device(dev["id"], {"ip": new_ip})
                    events.add("dhcp", "%s declined %s (address in use by another host); "
                               "reassigned %s" % (name, ip, new_ip), "warn", device=dev["id"])
                    return []
                except ValidationError:
                    pass
        events.add("dhcp", "%s declined %s: another host on the network uses this address. "
                   "Assign a different IP to this device." % (name, ip), "error", ip=ip)
        return []

    @staticmethod
    def _nak(req, server_ip):
        r = req.reply(P.NAK)
        r.flags |= P.FLAG_BROADCAST
        r.set_ip(P.OPT_SERVER_ID, server_ip)
        return r

    @staticmethod
    def _dest(req):
        if req.ciaddr != "0.0.0.0":
            return req.ciaddr
        return BROADCAST


# ---------------------------------------------------------------------------
# socket service
# ---------------------------------------------------------------------------

class DhcpService:
    """Runs DhcpLogic on UDP 67, bound to the LAN interface (Linux only)."""

    def __init__(self, store: ConfigStore, leases: LeaseStore):
        self.store = store
        self.leases = leases
        self._thread = None
        self._stop = threading.Event()
        self.state = "stopped"
        self.detail = ""
        self.started_at = None
        self.stats = {"received": 0, "sent": 0, "errors": 0}

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="dhcp", daemon=True)
        self._thread.start()

    def stop(self, timeout=3):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
        self._thread = None
        if self.state != "error":
            self.state = "stopped"

    def restart(self):
        self.stop()
        self.start()

    def _open_socket(self, ifname):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if sys.platform.startswith("linux"):
            # never answer DHCP on any other interface (e.g. the venue wifi)
            s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, ifname.encode() + b"\0")
        s.bind(("0.0.0.0", SERVER_PORT))
        s.settimeout(1.0)
        return s

    def _run(self):
        cfg = self.store.get()
        ifname = cfg["network"]["lan_interface"]
        server_ip = cfg["network"]["server_ip"]
        try:
            sock = self._open_socket(ifname)
        except OSError as e:
            self.state, self.detail = "error", "cannot open UDP port 67 on %s: %s" % (ifname, e)
            events.add("dhcp", self.detail, "error")
            return
        server_mac = netutil.interface_mac(ifname)

        def probe(ip):
            if not server_mac:
                return False
            return arp_in_use(ifname, ip, server_ip, server_mac)

        logic = DhcpLogic(self.store, self.leases, server_mac, probe)
        self.state, self.detail, self.started_at = "running", "listening on %s:67" % ifname, time.time()
        events.add("dhcp", "DHCP server started on %s (server %s)" % (ifname, server_ip))
        actual = netutil.interface_ipv4(ifname)
        if actual and actual != server_ip:
            events.add("dhcp", "interface %s has address %s, but the configured server IP is %s"
                       % (ifname, actual, server_ip), "warn")
        last_save = time.time()
        try:
            while not self._stop.is_set():
                if time.time() - last_save > 5:
                    self._save_leases()
                    last_save = time.time()
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError as e:
                    self.stats["errors"] += 1
                    events.add("dhcp", "receive error: %s" % e, "error")
                    time.sleep(1)
                    continue
                self.stats["received"] += 1
                try:
                    req = P.DhcpPacket.parse(data)
                    replies = logic.handle(req)
                except Exception as e:  # malformed packet must never kill the server
                    self.stats["errors"] += 1
                    events.add("dhcp", "error handling packet from %s: %s" % (addr[0], e), "error")
                    continue
                for reply, dest in replies:
                    try:
                        sock.sendto(reply.build(), (dest, CLIENT_PORT))
                        self.stats["sent"] += 1
                    except OSError as e:
                        self.stats["errors"] += 1
                        events.add("dhcp", "send to %s failed: %s" % (dest, e), "error")
        finally:
            sock.close()
            self._save_leases()
            if self.state == "running":
                self.state, self.detail = "stopped", ""
            events.add("dhcp", "DHCP server stopped")

    def _save_leases(self):
        try:
            self.leases.save()
        except OSError as e:
            events.add("dhcp", "could not save leases: %s" % e, "error")

    def status(self):
        return {"state": self.state, "detail": self.detail, "started_at": self.started_at,
                "stats": dict(self.stats)}
