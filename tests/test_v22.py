"""
Tests for 2.2: the new ingest backends and templates, round-trip-time
disconnects, "only while OBS is streaming", and backup feeds.
Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

import ingest_parsers as P
from bitrate_engine import StreamState
from config_manager import ConfigManager, _FLAT_DEFAULTS, strip_secrets
from ingest_backends import BACKENDS, FIELDS, NOTES, TEMPLATES
from scene_arbiter import SceneArbiter
from test_engine import FakeOBS, QuietEngine
from ui_logic import summarize

_app = QApplication.instance() or QApplication([])

NGINX_XML = """<?xml version="1.0" encoding="utf-8" ?>
<?xml-stylesheet type="text/xsl" href="/stat.xsl" ?>
<rtmp><server>
  <application><name>live</name><live>
    <stream><name>cam</name><bw_in>4200000</bw_in><bw_video>4000000</bw_video>
      <bw_audio>128000</bw_audio><publishing/><active/></stream>
    <stream><name>idle</name><bw_in>0</bw_in></stream>
  </live></application>
  <application><name>other</name></application>
</server></rtmp>"""


class TestParsers(unittest.TestCase):
    def test_sls_and_belabox(self):
        data = {"publishers": {"publish/live/feed1": {"bitrate": 5800, "rtt": 42.4, "pktRcvLoss": 3}}}
        r = P.parse_sls(data, "publish/live/feed1")
        self.assertEqual((r.found, r.kbps, r.link), (True, 5800.0, {"rtt_ms": 42.4}))
        self.assertFalse(P.parse_sls(data, "publish/live/other").found)
        self.assertFalse(P.parse_sls({"publishers": {}}, "x").found)
        self.assertTrue(P.parse_sls(data, "").found)   # empty id: first publisher
        bela = {"publishers": {"key1": {"bitrate": 3000, "rtt": 80.0, "dropped_pkts": 0}}}
        self.assertEqual(P.parse_sls(bela, "key1").kbps, 3000.0)

    def test_nginx(self):
        r = P.parse_nginx(NGINX_XML, "live", "cam")
        self.assertEqual((r.found, r.kbps, r.sid), (True, 4200.0, "live/cam"))
        self.assertFalse(P.parse_nginx(NGINX_XML, "live", "idle").found)   # not publishing
        self.assertFalse(P.parse_nginx(NGINX_XML, "other", "cam").found)
        self.assertFalse(P.parse_nginx("not xml", "live", "cam").found)

    def test_nms(self):
        self.assertEqual(P.parse_nms({"isLive": True, "bitrate": 2500}, "k").kbps, 2500.0)
        self.assertFalse(P.parse_nms({"isLive": False, "bitrate": 0}, "k").found)

    def test_nimble(self):
        srt = {"SrtReceivers": [{"id": "0.0.0.0:1234-x", "state": "connected", "stats": {
            "link": {"rtt": 25.0}, "recv": {"packetsReceived": 1000, "packetsLost": 10, "packetsDropped": 2}}}]}
        rtmp = [{"app": "live", "streams": [{"strm": "srt", "bandwidth": "4096000"}]}]
        r = P.parse_nimble(srt, rtmp, "0.0.0.0:1234", "live", "srt")
        self.assertEqual((r.found, r.kbps), (True, 4096.0))
        self.assertEqual(r.link["counters"], ("0.0.0.0:1234-x", 1000, 10, 2))
        srt["SrtReceivers"][0]["state"] = "disconnected"
        self.assertFalse(P.parse_nimble(srt, rtmp, "0.0.0.0:1234", "live", "srt").found)

    def test_rist(self):
        data = {"receiver-stats": {"flowinstant": {"flow_id": 7, "stats": {
            "bitrate_payload": 7000000, "received": 600, "lost": 6, "dropped_late": 1, "dropped_full": 0},
            "peers": [{"dead": 0, "stats": {"rtt": 50.0, "bitrate": 6900000}},
                      {"dead": 0, "stats": {"rtt": 5000.0, "bitrate": 100000}}]}}}
        multi = P.parse_rist(data, multipath=True)
        self.assertEqual(multi.kbps, 7000.0)
        self.assertLess(multi.link["rtt_ms"], 200)   # weak path barely counts
        self.assertEqual(multi.link["deltas"], (600, 6, 1))
        legacy = P.parse_rist(data, multipath=False)
        self.assertEqual(legacy.kbps, 7000.0)
        self.assertGreater(legacy.link["rtt_ms"], 2000)   # plain mean
        self.assertFalse(P.parse_rist({"receiver-stats": None}, False).found)

    def test_counters_become_deltas(self):
        first, kept = P.link_from_counters({"counters": ("a", 100, 1, 0)}, None)
        self.assertEqual(first, (0, 0, 0))
        nxt, kept = P.link_from_counters({"counters": ("a", 150, 3, 0)}, kept)
        self.assertEqual(nxt, (50, 2, 0))
        reset, _ = P.link_from_counters({"counters": ("b", 5, 0, 0)}, kept)
        self.assertEqual(reset, (0, 0, 0))


class TestPollerHeaders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigManager(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def headers(self, backend, token):
        from ingest_client import IngestPoller
        self.cfg.set("srs", "backend", backend)
        self.cfg.set("srs", "auth_token", token)
        return IngestPoller(self.cfg)._build_headers().get("Authorization")

    def test_auth_styles(self):
        self.assertEqual(self.headers("oryx", "secret"), "Bearer secret")
        self.assertEqual(self.headers("sls", "key123"), "key123")
        self.assertEqual(self.headers("nms", "admin:pw"), "Basic YWRtaW46cHc=")
        self.assertIsNone(self.headers("nginx", ""))


class TestTemplates(unittest.TestCase):
    def test_templates_and_fields_are_consistent(self):
        ids = {b for b, _ in BACKENDS}
        self.assertEqual(ids, set(FIELDS))
        self.assertEqual(ids, set(NOTES))
        srs_keys = set(_FLAT_DEFAULTS["srs"])
        for name, values in TEMPLATES:
            self.assertIn(values["backend"], ids, name)
            self.assertLessEqual(set(values), srs_keys, name)

    def test_template_fills_settings(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            cfg = ConfigManager(tmp.name)
            from gui.settings_tab import SettingsTab
            tab = SettingsTab(cfg)
            idx = next(i for i in range(tab.srs_template.count()) if tab.srs_template.itemText(i) == "SRT Live Server")
            tab._apply_template(idx)
            self.assertEqual(tab.srs_backend.currentData(), "sls")
            self.assertEqual(tab.srs_stats_url.text(), "http://localhost:8181/stats")
            self.assertTrue(tab.has_unapplied_changes())
            tab._apply(emit=False)
            self.assertEqual(cfg.get("srs", "backend"), "sls")
            self.assertEqual(cfg.get("srs", "stream_name"), "publish/live/feed1")
            tab.deleteLater()
        finally:
            tmp.cleanup()

    def test_stats_url_is_a_secret(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            cfg = ConfigManager(tmp.name)
            cfg.set("srs", "stats_url", "https://cloud.example/stats/mykey")
            self.assertEqual(strip_secrets(cfg.config)["streams"][0]["srs"]["stats_url"], "")
            cfg.save_preset("p")
            path = os.path.join(tmp.name, "presets", "p.json")
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(strip_secrets(data), f)
            cfg.load_preset("p")
            self.assertEqual(cfg.get("srs", "stats_url"), "https://cloud.example/stats/mykey")
        finally:
            tmp.cleanup()


class EngineBase(unittest.TestCase):
    """Real process_bitrate calls with a fake clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigManager(self.tmp.name)
        first = self.cfg.streams()[0]["id"]
        self.cfg.rename_stream(first, "Main")
        second = self.cfg.add_stream("Cam 2", copy_from=first)
        self.a_cfg, self.b_cfg = self.cfg.stream_view(first), self.cfg.stream_view(second)
        with self.cfg.batch():
            for view, low, brb in ((self.a_cfg, "Low A", "BRB A"), (self.b_cfg, "Low B", "BRB B")):
                view.set("thresholds", "grace_period_s", 1)
                view.set("thresholds", "recovery_delay_s", 1)
                view.set("thresholds", "cooldown_s", 0)
                view.set("thresholds", "averaging_window_s", 1)
                view.set("scenes", "low_bitrate_scene", low)
                view.set("scenes", "disconnect_scene", brb)
        self.obs = FakeOBS()
        self.arb = SceneArbiter(self.obs)
        self.a = QuietEngine(self.a_cfg, self.obs, arbiter=self.arb)
        self.b = QuietEngine(self.b_cfg, self.obs, arbiter=self.arb)
        self.log = []
        for e in (self.a, self.b):
            e.prefix_logs = True
            e.log_entry.connect(self.log.append)
        self.arb.log_entry.connect(self.log.append)
        self.now = 1000.0
        self._p = mock.patch("bitrate_engine.time.time", lambda: self.now)
        self._p.start()

    def tearDown(self):
        self._p.stop()
        self.tmp.cleanup()

    def tick(self, seconds=1, a=(3000, True), b=(3000, True), a_link=None):
        """Advance the clock; a / b are (kbps, online) per stream. Engines
        are polled repeatedly so the 3 s reconcile throttle can't hide a step."""
        for _ in range(seconds):
            self.now += 1
            for eng, (kbps, online) in ((self.b, b), (self.a, a)):
                eng.set_stream_online(online)
                if eng is self.a and a_link is not None:
                    eng.set_link_stats(a_link)
                eng.process_bitrate(kbps, kbps, 0.0)


class TestRttDisconnect(EngineBase):
    def test_rtt_above_limit_counts_as_disconnected(self):
        self.a_cfg.set("thresholds", "max_rtt_disconnect_ms", 2000)
        link = {"available": True, "received": 0, "lost": 0, "dropped": 0, "rtt_ms": 3500.0,
                "loss_known": False}
        self.tick(2)
        self.tick(3, a_link=link)
        self.assertEqual(self.a.state, StreamState.DISCONNECTED)
        self.assertTrue(any("disconnect limit 2000 ms" in m for m in self.log))

    def test_rtt_only_link_has_no_loss_figure(self):
        self.a_cfg.set("thresholds", "max_packet_loss_pct", 1.0)
        link = {"available": True, "received": 0, "lost": 0, "dropped": 0, "rtt_ms": 40.0,
                "loss_known": False}
        self.tick(3, a_link=link)
        self.assertIsNone(self.a._link_summary["loss_pct"])
        self.assertEqual(self.a.state, StreamState.NORMAL)


class TestOnlyWhileStreaming(EngineBase):
    def setUp(self):
        super().setUp()
        self.cfg.set("obs", "only_while_streaming", True)

    def test_nothing_happens_until_obs_streams(self):
        self.tick(2)
        self.tick(4, a=(0, False))
        self.assertEqual(self.a.state, StreamState.NORMAL)
        self.assertEqual(self.obs.current_scene, "Main")
        self.assertTrue(any("OBS isn't streaming" in m for m in self.log))
        self.a.set_obs_streaming(True)
        self.b.set_obs_streaming(True)
        self.tick(3, a=(0, False))
        self.assertEqual(self.obs.current_scene, "BRB A")

    def test_stopping_the_stream_mid_outage_puts_the_scene_back(self):
        for e in (self.a, self.b):
            e.set_obs_streaming(True)
        self.tick(2)
        self.tick(3, a=(0, False))
        self.assertEqual(self.obs.current_scene, "BRB A")
        for e in (self.a, self.b):
            e.set_obs_streaming(False)
        self.tick(1, a=(0, False))
        self.assertEqual(self.a.state, StreamState.NORMAL)
        self.assertEqual(self.obs.current_scene, "Main")
        self.assertEqual(self.a.webhooks, [w for w in self.a.webhooks if "recovered" not in w])


class TestBackupFeed(EngineBase):
    def setUp(self):
        super().setUp()
        with self.cfg.batch():
            self.a_cfg.set("scenes", "backup_stream", self.b.stream_id)
            self.a_cfg.set("scenes", "backup_scene", "Backup Cam")
        self.cfg.set("notifications", "webhook_enabled", True)

    def test_backup_shown_while_healthy_then_normal_action(self):
        self.assertTrue(self.b.is_backup_feed)
        self.tick(2)
        self.tick(3, a=(0, False))
        self.assertEqual(self.obs.current_scene, "Backup Cam")
        self.tick(4, a=(0, False), b=(0, False))   # the backup drops too
        self.assertEqual(self.obs.current_scene, "BRB A")
        self.assertTrue(any("no longer healthy" in m for m in self.log))
        self.tick(4, a=(3000, True))
        self.assertEqual(self.obs.current_scene, "Main")

    def test_backup_feed_itself_switches_nothing_and_sends_no_alerts(self):
        self.tick(2)
        self.tick(4, b=(0, False))
        self.assertEqual(self.b.state, StreamState.DISCONNECTED)
        self.assertEqual(self.obs.current_scene, "Main")
        self.assertEqual(self.b.webhooks, [])

    def test_low_bitrate_uses_backup_only_when_asked(self):
        self.tick(2)
        self.tick(3, a=(400, True))
        self.assertEqual(self.obs.current_scene, "Low A")
        self.tick(3)
        self.a_cfg.set("scenes", "backup_on_low", True)
        self.tick(3, a=(400, True))
        self.assertEqual(self.obs.current_scene, "Backup Cam")

    def test_setup_check_reports_backup_problems(self):
        import setup_check
        self.a_cfg.set("scenes", "backup_scene", "Nope")
        problems = setup_check.check_setup(self.cfg, ["Main", "Low A", "BRB A"], [], lambda s: [])
        self.assertTrue(any("Backup feed: scene 'Nope'" in p for p in problems))
        self.assertFalse(any("Low B" in p for p in problems))   # backup's own actions aren't checked

    def test_display_states(self):
        s = summarize([("Main", "NORMAL"), ("Cam 2", "BACKUP_DISCONNECTED")], True, True)
        self.assertEqual((s["level"], s["title"]), ("offline", "Backup offline (Cam 2)"))



class TestScenePickers(unittest.TestCase):
    def test_obs_scene_list_does_not_fill_empty_choices(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            cfg = ConfigManager(tmp.name)
            from gui.settings_tab import SettingsTab
            tab = SettingsTab(cfg)
            tab.update_scene_combos(["Backup Cam", "BRB", "Main"])
            self.assertFalse(tab.has_unapplied_changes())
            self.assertEqual(tab.backup_scene.currentText(), "")
            tab.deleteLater()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
