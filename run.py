#!/usr/bin/env python3
"""lightnet - lighting network management server.

    sudo python3 run.py                 # live mode (Linux / Raspberry Pi)
    python3 run.py --config-only        # configure only, no network services
"""
import argparse
import logging
import os
import signal
import sys
import time

if sys.version_info < (3, 9):
    sys.exit("lightnet needs Python 3.9 or newer (found %s)" % sys.version.split()[0])

from lightnet.events import events  # noqa: E402
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser(description="lighting network management server")
    ap.add_argument("--config-only", action="store_true",
                    help="configure only: do not start DHCP/DNS/gateway "
                         "(automatic when not running on Linux)")
    ap.add_argument("--config-dir", default=os.path.join(HERE, "config"),
                    help="directory for config.json, leases and backups (default: ./config)")
    ap.add_argument("--host", help="web UI listen address "
                    "(default: all addresses in live mode, 127.0.0.1 in config-only mode)")
    ap.add_argument("--port", type=int,
                    help="web UI port (default: 80 in live mode, 8080 in config-only mode)")
    ap.add_argument("-v", "--verbose", action="store_true", help="log debug messages")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    config_only = args.config_only or not sys.platform.startswith("linux")
    rt = Runtime(args.config_dir, config_only, install_dir=HERE)
    restart_requested = []
    rt.start()
    app = create_app(rt)

    host = args.host or ("127.0.0.1" if config_only else "0.0.0.0")
    port = args.port or (8080 if config_only else 80)

    from werkzeug.serving import make_server
    server = None
    while server is None:
        try:
            server = make_server(host, port, app, threaded=True)
        except OSError as e:
            if config_only:
                rt.stop()
                sys.exit("cannot open web UI on %s:%d: %s" % (host, port, e))
            events.add("web", "cannot open web UI on %s:%d (%s), retrying in 5 s" % (host, port, e),
                       "error")
            time.sleep(5)

    def shutdown(*_):
        raise KeyboardInterrupt

    def restart():
        """Called by the updater and the restart button: stop the web server; main() then re-executes itself."""
        restart_requested.append(True)
        import threading
        threading.Thread(target=server.shutdown, daemon=True).start()

    rt.updater.restart = restart
    rt.power.restart = restart

    signal.signal(signal.SIGTERM, shutdown)
    events.add("web", "web UI on http://%s:%d (%s mode)" % (host, port, rt.mode))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        events.add("system", "shutting down")
        server.server_close()
        rt.stop()
    if restart_requested:
        events.add("system", "restarting")
        logging.shutdown()
        os.execv(sys.executable, [sys.executable] + sys.argv)


if __name__ == "__main__":
    main()
