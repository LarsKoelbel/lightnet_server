import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lightnet.config import ConfigStore, validate_config  # noqa: E402
from lightnet.gateway import (Gateway, NftError, TrafficStats, build_ruleset,  # noqa: E402
                              parse_counters)
from lightnet.runtime import Runtime  # noqa: E402
from lightnet.web import create_app  # noqa: E402

MAC1, MAC2 = "00:0a:95:9d:68:16", "00:0a:95:9d:68:17"


def nft_json(rule_counters=None, set_elems=None):
    """Build `nft -j list table` style output."""
    items = [{"metainfo": {"json_schema_version": 1}}, {"table": {"family": "ip", "name": "lightnet"}}]
    for comment, (pk, by) in (rule_counters or {}).items():
        items.append({"rule": {"family": "ip", "table": "lightnet", "chain": "lan_out",
                               "comment": "lightnet:" + comment,
                               "expr": [{"match": {}}, {"counter": {"packets": pk, "bytes": by}},
                                        {"accept": None}]}})
    for name, elems in (set_elems or {}).items():
        items.append({"set": {"family": "ip", "name": name, "table": "lightnet", "type": "ipv4_addr",
                              "elem": [{"elem": {"val": ip, "counter": {"packets": pk, "bytes": by}}}
                                       for ip, (pk, by) in elems.items()]}})
    return json.dumps({"nftables": items})


class FakeNft:
    def __init__(self):
        self.scripts = []
        self.calls = []
        self.counters = {}
        self.sets = {}
        self.reject_dynamic = False
        self.missing = False

    def __call__(self, args, stdin=None):
        self.calls.append(args)
        if self.missing:
            raise NftError("nftables is not installed (sudo apt install nftables)")
        if args[:1] == ["-c"]:
            if self.reject_dynamic and "flags dynamic" in stdin:
                raise NftError("Error: syntax error, unexpected dynamic")
            return ""
        if args[:1] == ["-f"]:
            self.scripts.append(stdin)
            self.counters, self.sets = {}, {}  # new table -> counters start at 0
            return ""
        if args[:2] == ["-j", "list"]:
            return nft_json(self.counters, self.sets)
        if args[:1] == ["delete"]:
            return ""
        raise NftError("unexpected %r" % args)


class RulesetTests(unittest.TestCase):
    def cfg(self, **gw):
        c = validate_config({"devices": [{"mac": MAC1, "ip": "10.201.0.1", "allow_internet": True},
                                         {"mac": MAC2, "ip": "10.201.0.2", "allow_internet": False}],
                             "gateway": gw})
        return c, c["devices"][0]["id"], c["devices"][1]["id"]

    def test_allowed_and_blocked(self):
        c, a, b = self.cfg()
        r = build_ruleset(c)
        self.assertIn('ip saddr 10.201.0.1 counter meta mark set 0x4c4e0001 accept comment "lightnet:dev:%s:up"' % a, r)
        self.assertIn('ip daddr 10.201.0.1 counter accept comment "lightnet:dev:%s:down"' % a, r)
        self.assertIn('ip saddr 10.201.0.2 counter drop comment "lightnet:dev:%s:blk"' % b, r)
        self.assertNotIn("ip daddr 10.201.0.2", r)
        self.assertIn('oifname "wlan0" meta mark 0x4c4e0001 masquerade', r)
        self.assertIn("update @unl_blk { ip saddr counter } drop", r)
        self.assertTrue(r.startswith("table ip lightnet\ndelete table ip lightnet\n"))
        # nothing from the venue side may open connections into the lighting network
        wan_in = r.split("chain wan_in {")[1].split("}")[0]
        self.assertTrue(wan_in.strip().endswith("drop"))
        self.assertNotIn("ct state new", wan_in)

    def test_unlisted_allowed_and_limit(self):
        c, a, _ = self.cfg(allow_unlisted=True, rate_limit_kbit=2000)
        r = build_ruleset(c)
        self.assertIn('ip saddr 10.201.0.1 limit rate over 250 kbytes/second drop', r)
        self.assertIn("update @unl_up { ip saddr counter } meta mark set 0x4c4e0001 accept", r)
        self.assertIn("update @unl_down { ip daddr counter } accept", r)

    def test_static_fallback(self):
        c, _, _ = self.cfg()
        r = build_ruleset(c, dynamic=False)
        self.assertNotIn("@unl", r)
        self.assertIn('counter drop comment "lightnet:unlisted:blk"', r)

    def test_parse_counters(self):
        raw = nft_json({"dev:abc:up": (3, 300), "unlisted:blk": (1, 60)},
                       {"unl_blk": {"10.0.9.9": (2, 120)}})
        c = parse_counters(raw)
        self.assertEqual(c["dev:abc:up"], (3, 300))
        self.assertEqual(c[("unl_blk", "10.0.9.9")], (2, 120))


class StatsTests(unittest.TestCase):
    def test_deltas_rates_and_reset(self):
        s = TrafficStats(None)
        lab = {"dev:a": ("FOH", "10.201.0.1")}
        s.ingest({("dev:a", "up"): (1, 1000), ("dev:a", "down"): (1, 5000)}, lab, now=100)
        s.ingest({("dev:a", "up"): (2, 3000), ("dev:a", "down"): (2, 25000)}, lab, now=110)
        data, rates, total = s.snapshot()
        e = data["entries"]["dev:a"]
        self.assertEqual((e["up"], e["down"]), (3000, 25000))
        self.assertEqual(rates["dev:a"], {"up": 200.0, "down": 2000.0})
        self.assertEqual(e["label"], "FOH")
        # counters reset (ruleset replaced) -> new values count from 0
        s.ingest({("dev:a", "up"): (1, 500)}, lab, now=120)
        self.assertEqual(s.snapshot()[0]["entries"]["dev:a"]["up"], 3500)

    def test_blocked_and_flags(self):
        s = TrafficStats(None)
        s.ingest({("ip:10.0.9.9", "blk"): (4, 240)}, {}, now=1)
        s.ingest({("dev:a", "up"): (1, 100)}, {}, record_traffic=False, now=2)
        data = s.snapshot()[0]["entries"]
        self.assertEqual(data["ip:10.0.9.9"]["blk_pkts"], 4)
        self.assertNotIn("dev:a", data)


class GatewayServiceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = ConfigStore(self.dir)
        self.store.load()
        self.dev, _ = self.store.add_device({"mac": MAC1, "ip": "10.201.0.1", "allow_internet": True})
        self.nft = FakeNft()
        self.fwd = []
        self.gw = Gateway(self.store, live=True, stats_path=os.path.join(self.dir, "traffic.json"),
                          runner=self.nft, forward=self.fwd.append)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_apply_poll_and_metering(self):
        self.gw.apply()
        self.assertEqual(self.gw.state, "running")
        self.assertEqual(self.fwd, [True])
        key = "dev:%s" % self.dev["id"]
        self.nft.counters = {key + ":up": (10, 1500), key + ":down": (12, 90000)}
        self.nft.sets = {"unl_blk": {"10.0.50.5": (3, 180)}}
        self.gw.poll()
        rep = self.gw.report()
        row = next(r for r in rep["rows"] if r["key"] == key)
        self.assertEqual((row["up"], row["down"], row["today_down"]), (1500, 90000, 90000))
        unl = next(r for r in rep["rows"] if r["kind"] == "unlisted")
        self.assertEqual((unl["ip"], unl["blocked"]), ("10.0.50.5", 3))
        self.assertEqual(rep["daily"][0]["down"], 90000)
        self.assertEqual(self.gw.device_summary(self.dev["id"])["today_up"], 1500)

    def test_rebuild_keeps_totals(self):
        self.gw.apply()
        key = "dev:%s" % self.dev["id"]
        self.nft.counters = {key + ":up": (1, 1000)}
        self.store.update_device(self.dev["id"], {"note": "x"})
        self.gw.apply()  # polls first, then replaces the table (counters back to 0)
        self.nft.counters = {key + ":up": (1, 400)}
        self.gw.poll()
        self.assertEqual(self.gw.device_summary(self.dev["id"])["up"], 1400)

    def test_block_device_updates_rules(self):
        self.gw.apply()
        self.store.update_device(self.dev["id"], {"allow_internet": False})
        self.gw.apply()
        self.assertIn("ip saddr 10.201.0.1 counter drop", self.nft.scripts[-1])

    def test_dynamic_fallback(self):
        self.nft.reject_dynamic = True
        self.gw.apply()
        self.assertEqual(self.gw.state, "running")
        self.assertFalse(self.gw.dynamic)
        self.assertNotIn("flags dynamic", self.nft.scripts[-1])

    def test_disable(self):
        self.gw.apply()
        self.store.update_settings({"gateway": {"enabled": False}})
        self.gw.apply()
        self.assertEqual(self.gw.state, "disabled")
        self.assertEqual(self.fwd, [True, False])
        self.assertIn(["delete", "table", "ip", "lightnet"], self.nft.calls)

    def test_nft_missing(self):
        self.nft.missing = True
        self.gw.apply()
        self.assertEqual(self.gw.state, "error")
        self.assertIn("apt install nftables", self.gw.detail)

    def test_stats_persist(self):
        self.gw.apply()
        key = "dev:%s" % self.dev["id"]
        self.nft.counters = {key + ":up": (1, 777)}
        self.gw.stop()
        gw2 = Gateway(self.store, live=True, stats_path=os.path.join(self.dir, "traffic.json"),
                      runner=FakeNft(), forward=lambda on: None)
        gw2.stats.load()
        self.assertEqual(gw2.device_summary(self.dev["id"])["up"], 777)

    def test_config_only_does_nothing(self):
        gw = Gateway(self.store, live=False, runner=self.nft, forward=self.fwd.append)
        gw.start()
        gw.apply()
        self.assertEqual(self.nft.calls, [])
        self.assertEqual(gw.status()["state"], "config_only")


class GatewayWebTests(unittest.TestCase):
    def test_report_config_only(self):
        d = tempfile.mkdtemp()
        try:
            rt = Runtime(d, config_only=True)
            rt.start()
            c = create_app(rt).test_client()
            c.post("/api/login", json={"pin": "1234"})
            c.post("/api/devices", json={"mac": MAC1})
            r = c.get("/api/gateway").json
            self.assertEqual(r["status"]["state"], "config_only")
            self.assertEqual(len(r["report"]["rows"]), 1)
            self.assertEqual(c.post("/api/gateway/reset-stats", json={}).status_code, 200)
            self.assertIsNone(c.get("/api/devices").json[0]["traffic"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
