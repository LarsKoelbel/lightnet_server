"""Flask web UI + JSON API."""
from __future__ import annotations

import datetime
import hmac
import json
import os
import secrets
import threading
import time

from flask import Flask, Response, jsonify, request, send_from_directory, session

from . import connection, netutil
from .config import GROUP_COLORS, SECTIONS, ValidationError
from .dhcp.server import DhcpLogic, free_addresses
from .events import events
from .nm import NmError
from .power import PowerError
from .reach import check_device
from .runtime import Runtime
from .updater import UpdateError
from .wifi import WifiError

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

TOKEN_MASK = "********"
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SECONDS = 60


def _secret_key(config_dir):
    path = os.path.join(config_dir, "secret_key")
    try:
        with open(path, "rb") as f:
            key = f.read()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = secrets.token_bytes(32)
    os.makedirs(config_dir, exist_ok=True)
    with open(path, "wb") as f:
        f.write(key)
    return key


def create_app(rt: Runtime) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.secret_key = _secret_key(rt.config_dir)
    app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True,
                      MAX_CONTENT_LENGTH=8 * 1024 * 1024,
                      PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=31))
    app.json.sort_keys = False
    fails = {}
    fails_lock = threading.Lock()

    # -- helpers ---------------------------------------------------------------
    def err(message, code=400, **extra):
        return jsonify(dict(error=message, **extra)), code

    def body():
        data = request.get_json(silent=True)
        if data is None:
            raise ValidationError("expected a JSON body")
        return data

    def logged_in():
        if not session.get("auth"):
            return False
        hours = rt.store.section("web")["session_hours"]
        if time.time() - session.get("login_time", 0) > hours * 3600:
            session.clear()
            return False
        # PIN change logs out other sessions
        return session.get("pin_rev") == _pin_rev()

    def _pin_rev():
        pin = rt.store.section("web")["pin"]
        return hmac.new(app.secret_key, pin.encode(), "sha256").hexdigest()[:16]

    def wan_request():
        """True if the request arrived on the WAN (venue wifi) address of this machine."""
        if not rt.live:
            return False
        sock = request.environ.get("werkzeug.socket")
        try:
            local_ip = sock.getsockname()[0]
        except Exception:
            return False
        wan = rt.interfaces()["wan"]["ip"]
        return bool(wan) and local_ip == wan

    @app.before_request
    def guard():
        if wan_request() and not rt.store.section("web")["allow_wan_access"]:
            return Response("The management UI is only available on the lighting network.\n",
                            403, mimetype="text/plain")
        path = request.path
        if not path.startswith("/api/") or path in ("/api/login", "/api/session"):
            return None
        if not logged_in():
            return err("login required", 401)
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not request.is_json:
            # JSON-only for writes: blocks cross-site form posts
            return err("expected application/json", 415)
        return None

    @app.errorhandler(ValidationError)
    def on_validation(e):
        return err(str(e), 400)

    @app.errorhandler(KeyError)
    def on_missing(e):
        return err("not found", 404)

    @app.errorhandler(UpdateError)
    def on_update(e):
        return err(str(e), 400)

    def masked(settings):
        """Never send secrets to the browser."""
        if "update" in settings and settings["update"].get("token"):
            settings = dict(settings, update=dict(settings["update"], token=TOKEN_MASK))
        return settings

    @app.errorhandler(WifiError)
    def on_wifi(e):
        return err(str(e), 400)

    @app.errorhandler(NmError)
    def on_nm(e):
        return err("NetworkManager: %s" % e, 502)

    # -- static ----------------------------------------------------------------
    @app.route("/")
    def index():
        resp = send_from_directory(STATIC_DIR, "index.html")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/static/<path:name>")
    def static_file(name):
        resp = send_from_directory(STATIC_DIR, name)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # -- session ---------------------------------------------------------------
    @app.get("/api/session")
    def get_session():
        return jsonify(logged_in=logged_in(), mode=rt.mode)

    @app.post("/api/login")
    def login():
        ip = request.remote_addr or "?"
        now = time.time()
        with fails_lock:
            count, until = fails.get(ip, (0, 0))
            if until > now:
                return err("too many wrong PINs, wait %d s" % (until - now + 1), 429)
        pin = str((request.get_json(silent=True) or {}).get("pin", ""))
        if hmac.compare_digest(pin.encode(), rt.store.section("web")["pin"].encode()):
            with fails_lock:
                fails.pop(ip, None)
            session.clear()
            session.permanent = True  # real expiry is checked in logged_in()
            session.update(auth=True, login_time=now, pin_rev=_pin_rev())
            return jsonify(ok=True)
        with fails_lock:
            count += 1
            fails[ip] = (0, now + LOGIN_LOCK_SECONDS) if count >= LOGIN_MAX_FAILS else (count, 0)
        events.add("web", "wrong PIN from %s" % ip, "warn")
        return err("wrong PIN", 403)

    @app.post("/api/logout")
    def logout():
        session.clear()
        return jsonify(ok=True)

    # -- status / events -------------------------------------------------------
    @app.get("/api/status")
    def status():
        return jsonify(rt.status())

    @app.get("/api/events")
    def get_events():
        since = request.args.get("since", 0, type=int)
        return jsonify(events.since(since))

    # -- settings --------------------------------------------------------------
    @app.get("/api/settings")
    def get_settings():
        cfg = rt.store.get()
        return jsonify(masked({s: cfg[s] for s in SECTIONS}))

    @app.put("/api/settings")
    def put_settings():
        data = dict(body())
        if isinstance(data.get("update"), dict) and data["update"].get("token") == TOKEN_MASK:
            data["update"] = {k: v for k, v in data["update"].items() if k != "token"}
        network = data.pop("network", None)
        if network is not None:
            rt.lan.apply(network)  # with rollback protection in live mode
        if data:
            result = rt.store.update_settings(data)
        else:
            result = {s: rt.store.section(s) for s in SECTIONS}
        if "web" in data:
            session["pin_rev"] = _pin_rev()  # keep the session that changed the PIN
        return jsonify(masked(result))

    # -- ethernet --------------------------------------------------------------
    @app.get("/api/network")
    def get_network():
        return jsonify(settings=rt.store.section("network"), status=rt.lan.status(),
                       interfaces=rt.interfaces())

    @app.post("/api/network/apply")
    def apply_network():
        return jsonify(rt.lan.apply(body()))

    @app.post("/api/network/confirm")
    def confirm_network():
        return jsonify(ok=rt.lan.confirm())

    @app.post("/api/network/revert")
    def revert_network():
        return jsonify(ok=rt.lan.revert())

    # -- wifi ------------------------------------------------------------------
    @app.get("/api/wifi")
    def wifi_status():
        st = rt.wifi.status()
        if st["available"]:
            try:
                st["saved"] = rt.wifi.saved()
            except NmError as e:
                st["saved"], st["error"] = [], str(e)
        st["uplink"] = rt.uplink.status() if rt.live else None
        return jsonify(st)

    @app.post("/api/wifi/scan")
    def wifi_scan():
        return jsonify(rt.wifi.scan())

    @app.post("/api/wifi/connect")
    def wifi_connect():
        d = body()
        job = rt.wifi.connect(ssid=d.get("ssid"), password=d.get("password"),
                              hidden=bool(d.get("hidden")), uuid=d.get("uuid"))
        return jsonify(job=job)

    @app.post("/api/wifi/disconnect")
    def wifi_disconnect():
        rt.wifi.disconnect()
        return jsonify(ok=True)

    @app.post("/api/wifi/radio")
    def wifi_radio():
        rt.wifi.set_radio(bool(body().get("enabled")))
        return jsonify(ok=True)

    @app.put("/api/wifi/saved/<uuid>")
    def wifi_update_saved(uuid):
        d = body()
        rt.wifi.update_saved(uuid, d.get("autoconnect"), d.get("priority"))
        return jsonify(ok=True)

    @app.delete("/api/wifi/saved/<uuid>")
    def wifi_forget(uuid):
        rt.wifi.forget(uuid)
        return jsonify(ok=True)

    @app.post("/api/uplink/check")
    def uplink_check():
        if rt.live:
            rt.uplink.check_now()
        return jsonify(rt.uplink.status() if rt.live else None)

    # -- dns -------------------------------------------------------------------
    @app.get("/api/dns")
    def dns_info():
        st = rt.service_status()["dns"]
        return jsonify(status=st, records=rt.dns_logic.table().records(),
                       upstreams=rt.dns_upstreams() if rt.live else [],
                       upstream_mode=rt.store.section("dns")["upstream_mode"])

    @app.get("/api/dns/queries")
    def dns_queries():
        key = request.args.get("key") or None
        return jsonify(rt.qlog.recent(limit=request.args.get("limit", 300, type=int), key=key))

    @app.get("/api/dns/names")
    def dns_names():
        key = request.args.get("key", "")
        return jsonify(rt.qlog.top(key, limit=request.args.get("limit", 50, type=int)))

    @app.post("/api/dns/test")
    def dns_test():
        import random
        import struct as _struct
        from .dns import message as M
        d = body()
        name = str(d.get("name", "")).strip().strip(".")
        qtype = {"A": M.A, "AAAA": M.AAAA, "PTR": M.PTR, "MX": M.MX, "TXT": M.TXT,
                 "CNAME": M.CNAME}.get(str(d.get("type", "A")).upper(), M.A)
        if not name or len(name) > 253:
            raise ValidationError("enter a name to look up")
        if qtype == M.PTR and "in-addr.arpa" not in name:
            try:
                name = ".".join(reversed(str(netutil.parse_ip(name)).split("."))) + ".in-addr.arpa"
            except ValueError:
                raise ValidationError("for a reverse lookup enter an IPv4 address")
        try:
            query = (_struct.pack("!HHHHHH", random.randint(0, 0xFFFF), M.RD, 1, 0, 0, 0)
                     + M.encode_name(name) + _struct.pack("!HH", qtype, 1))
        except (ValueError, UnicodeError):
            raise ValidationError("invalid name")
        # asked as this server itself: always allowed, not logged
        resp = rt.dns_logic.resolve(query, rt.store.section("network")["server_ip"], udp=False,
                                    log=False)
        out = M.describe_response(resp)
        out["name"] = name
        out["local_only"] = rt.dns_logic.forwarder is None
        return jsonify(out)

    @app.post("/api/dns/reset-log")
    def dns_reset_log():
        rt.qlog.reset()
        events.add("dns", "query log cleared")
        return jsonify(ok=True)

    # -- gateway ---------------------------------------------------------------
    @app.get("/api/gateway")
    def gateway_report():
        return jsonify(status=rt.gateway.status(), report=rt.gateway.report(),
                       uplink=rt.uplink.status() if rt.live else None,
                       wan=rt.interfaces()["wan"])

    @app.post("/api/gateway/reset-stats")
    def gateway_reset():
        rt.gateway.stats.reset()
        events.add("gateway", "traffic statistics reset")
        return jsonify(ok=True)

    # -- software update -------------------------------------------------------
    @app.get("/api/update")
    def update_status():
        return jsonify(rt.updater.status())

    @app.post("/api/update/check")
    def update_check():
        return jsonify(job=rt.updater.check())

    @app.post("/api/update/install")
    def update_install():
        return jsonify(job=rt.updater.install())

    # -- power -----------------------------------------------------------------
    @app.get("/api/system/power")
    def power_status():
        return jsonify(rt.power.status())

    @app.post("/api/system/power")
    def power_request():
        action = body().get("action")
        try:
            rt.power.request(action)
        except PowerError as e:
            return err(str(e), 409)
        return jsonify(ok=True, action=action)

    # -- devices ---------------------------------------------------------------
    def device_view(dev, cfg, leases):
        lease = leases.get(dev["mac"])
        v = dict(dev)
        v["effective"] = {
            "gateway": DhcpLogic.gateway_for(cfg, dev),
            "dns_servers": DhcpLogic.dns_for(cfg, dev),
            "lease_time": DhcpLogic.lease_time_for(cfg, dev),
            "fqdn": "%s.%s" % (dev["hostname"], cfg["dns"]["domain"]) if dev["hostname"] else "",
        }
        lo = netutil.ip_to_int(cfg["dhcp"]["pool_start"])
        hi = netutil.ip_to_int(cfg["dhcp"]["pool_end"])
        v["in_pool"] = lo <= netutil.ip_to_int(dev["ip"]) <= hi
        v["lease"] = lease
        v["traffic"] = rt.gateway.device_summary(dev["id"])
        v["conn"] = connection.effective(dev, lease)
        if lease and lease.get("ip") and lease.get("state") in ("bound", "offered") \
                and lease["ip"] != dev["ip"]:
            v["pending_ip_change"] = True
        return v

    @app.get("/api/devices")
    def list_devices():
        cfg = rt.store.get()
        leases = rt.leases.all()
        return jsonify([device_view(d, cfg, leases) for d in cfg["devices"]])

    @app.post("/api/devices")
    def add_device():
        data = body()
        if not data.get("ip"):
            cfg = rt.store.get()
            data["ip"] = next(free_addresses(cfg, rt.leases.conflicts()), None)
            if not data["ip"]:
                raise ValidationError("no free address in the DHCP pool")
        dev, warnings = rt.store.add_device(data)
        return jsonify(device=dev, warnings=warnings), 201

    @app.put("/api/devices/<dev_id>")
    def update_device(dev_id):
        dev, warnings = rt.store.update_device(dev_id, body())
        return jsonify(device=dev, warnings=warnings)

    @app.post("/api/devices/<dev_id>/ping")
    def ping_device(dev_id):
        if not rt.live:
            return err("ping is only available on the server itself (not in config-only mode)")
        dev = rt.store.device(dev_id)
        if dev is None:
            raise KeyError(dev_id)
        return jsonify(check_device(rt.store.get(), dev))

    @app.delete("/api/devices/<dev_id>")
    def delete_device(dev_id):
        dev = rt.store.delete_device(dev_id)
        rt.leases.forget(dev["mac"])
        return jsonify(ok=True)

    # -- groups ----------------------------------------------------------------
    @app.get("/api/groups")
    def list_groups():
        return jsonify(groups=rt.store.groups(), colors=list(GROUP_COLORS))

    @app.post("/api/groups")
    def add_group():
        return jsonify(rt.store.add_group(body())), 201

    @app.put("/api/groups/<group_id>")
    def update_group(group_id):
        return jsonify(rt.store.update_group(group_id, body()))

    @app.delete("/api/groups/<group_id>")
    def delete_group(group_id):
        rt.store.delete_group(group_id)
        return jsonify(ok=True)

    @app.post("/api/groups/order")
    def order_groups():
        rt.store.order_groups(list(body().get("ids") or []))
        return jsonify(ok=True)

    @app.post("/api/devices/bulk")
    def bulk_devices():
        """{"ids": [...], "action": "delete"|"set", "values": {...}, "add_tags": [], "remove_tags": []}"""
        data = body()
        ids = data.get("ids") or []
        action = data.get("action")
        done, errors = 0, []
        for dev_id in ids:
            try:
                if action == "delete":
                    dev = rt.store.delete_device(dev_id)
                    rt.leases.forget(dev["mac"])
                elif action == "set":
                    dev = rt.store.device(dev_id)
                    if dev is None:
                        raise KeyError(dev_id)
                    values = dict(data.get("values") or {})
                    tags = [t for t in dev["tags"] if t not in (data.get("remove_tags") or [])]
                    tags += [t for t in (data.get("add_tags") or []) if t not in tags]
                    values["tags"] = tags
                    rt.store.update_device(dev_id, values)
                else:
                    raise ValidationError("unknown bulk action")
                done += 1
            except (ValidationError, KeyError) as e:
                errors.append("%s: %s" % (dev_id, e))
        return jsonify(done=done, errors=errors)

    @app.delete("/api/leases/<mac>")
    def forget_lease(mac):
        rt.leases.forget(netutil.normalize_mac(mac))
        return jsonify(ok=True)

    # -- dhcp helpers ----------------------------------------------------------
    @app.get("/api/dhcp/next-ip")
    def next_ip():
        cfg = rt.store.get()
        return jsonify(ip=next(free_addresses(cfg, rt.leases.conflicts()), None))

    @app.post("/api/dhcp/conflicts/clear")
    def clear_conflicts():
        rt.leases.clear_conflicts()
        events.add("dhcp", "conflict list cleared")
        return jsonify(ok=True)

    # -- config files ----------------------------------------------------------
    @app.get("/api/config/export")
    def export_config():
        data = json.dumps(rt.store.get(), indent=2)
        name = "lightnet-config-%s.json" % time.strftime("%Y%m%d-%H%M%S")
        return Response(data, mimetype="application/json",
                        headers={"Content-Disposition": "attachment; filename=%s" % name})

    @app.post("/api/config/import")
    def import_config():
        rt.store.replace_all(body(), "config imported via web UI")
        session["pin_rev"] = _pin_rev()
        return jsonify(ok=True)

    @app.get("/api/backups")
    def list_backups():
        return jsonify(rt.store.list_backups())

    @app.post("/api/backups")
    def create_backup():
        return jsonify(name=rt.store.create_backup())

    @app.post("/api/backups/<name>/restore")
    def restore_backup(name):
        rt.store.restore_backup(name)
        session["pin_rev"] = _pin_rev()
        return jsonify(ok=True)

    @app.get("/api/backups/<name>")
    def download_backup(name):
        if os.path.basename(name) != name or not name.startswith("config-"):
            return err("invalid backup name")
        return send_from_directory(rt.store.backup_dir, name, as_attachment=True)

    return app
