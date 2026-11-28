"""
Tests for the 2.1 polish: status summary, error wording, log filters, graph
bands, getting-started steps, threshold suggestions, unapplied-settings
detection and preset details.
Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from bitrate_engine import StreamState
from config_manager import ConfigManager, comparable
from log_filter import classify, matches
from ui_logic import friendly_error, setup_steps, suggest_thresholds, summarize

_app = QApplication.instance() or QApplication([])


class TestSummary(unittest.TestCase):
    def test_all_normal_is_quiet(self):
        s = summarize([("Main", "NORMAL")], True, True)
        self.assertEqual((s["level"], s["title"], s["paused"]), ("ok", "", False))
        self.assertEqual(s["status"], "OBS connected | Normal | Auto-switch on")

    def test_worst_stream_wins_and_is_named(self):
        s = summarize([("Main", "LOW_BITRATE"), ("Cam 2", "DISCONNECTED"), ("Cam 3", "DISCONNECTED")],
                      True, True)
        self.assertEqual(s["level"], "down")
        self.assertEqual(s["title"], "Disconnected (Cam 2, Cam 3)")
        self.assertIn("Main: Low bitrate", s["tooltip"])

    def test_obs_down_is_grey_unless_a_stream_is_worse(self):
        self.assertEqual(summarize([("Main", "NORMAL")], False, True)["level"], "offline")
        self.assertEqual(summarize([("Main", "LOW_BITRATE")], False, True)["level"], "low")

    def test_paused_is_reported(self):
        s = summarize([("Main", "NORMAL")], True, False)
        self.assertTrue(s["paused"])
        self.assertEqual(s["title"], "Auto-switch off")


class TestFriendlyError(unittest.TestCase):
    def test_known_errors(self):
        self.assertEqual(friendly_error("[WinError 10061] No connection could be made"),
                         "Not reachable: nothing is listening on that port")
        self.assertEqual(friendly_error("Request timeout"),
                         "No answer (timed out): check the host and firewall")
        self.assertEqual(friendly_error("authentication failed (4009)"), "Wrong password")
        self.assertEqual(friendly_error("HTTP 401"), "Access denied: check the API secret")

    def test_unknown_errors_pass_through_shortened(self):
        self.assertEqual(friendly_error("No stream detected"), "No stream detected")
        self.assertTrue(friendly_error("x" * 100).endswith("..."))


class TestLogFilter(unittest.TestCase):
    def test_classify(self):
        low = classify("[Cam 2] Stream bitrate low (average 600 kbps)")
        self.assertEqual((low["stream"], low["problem"], low["state"], low["tone"]),
                         ("Cam 2", True, True, "bad"))
        ok = classify("Stream back to normal (average 2900 kbps)")
        self.assertEqual((ok["problem"], ok["state"], ok["tone"]), (False, True, "good"))
        err = classify("OBS error: boom")
        self.assertEqual((err["problem"], err["state"]), (True, False))
        plain = classify("Settings updated")
        self.assertEqual((plain["problem"], plain["state"], plain["tone"]), (False, False, ""))

    def test_matches(self):
        msg = "[Cam 2] Switched OBS to scene 'Low'"
        info = classify(msg)
        self.assertTrue(matches(info, msg, "State changes", "Cam 2", "low"))
        self.assertFalse(matches(info, msg, "Problems", "", ""))
        self.assertFalse(matches(info, msg, "All", "Main", ""))
        self.assertFalse(matches(info, msg, "All", "", "brb"))

    def test_log_tab_filters_and_timestamp_toggle_rerender(self):
        from gui.log_tab import LogTab
        tab = LogTab()
        for m in ("Settings updated", "Stream bitrate low (average 600 kbps)", "OBS error: x"):
            tab.append(m)
        tab.cmb_kind.setCurrentText("Problems")
        self.assertEqual(tab.log_text.toPlainText().count("\n") + 1, 2)
        self.assertIn("2 of 3", tab._line_count.text())
        tab.chk_timestamps.setChecked(False)
        self.assertTrue(tab.log_text.toPlainText().startswith("Stream bitrate low"))
        tab.cmb_kind.setCurrentText("All")
        self.assertEqual(tab._line_count.text(), "3 entries")


class TestGraphBands(unittest.TestCase):
    def test_runs_of_non_normal_states(self):
        from gui.dashboard import state_bands
        g = [(0, 3000, "NORMAL", False), (1, 500, "LOW_BITRATE", False), (2, 500, "LOW_BITRATE", False),
             (3, 0, "DISCONNECTED", False), (4, 3000, "NORMAL", False),
             (5, 500, "LOW_BITRATE", True), (6, 500, "LOW_BITRATE", True)]
        self.assertEqual(state_bands(g), [
            (1, 3, "LOW_BITRATE", False), (3, 4, "DISCONNECTED", False), (5, 6, "LOW_BITRATE", True)])
        self.assertEqual(state_bands([]), [])


class TestHelpers(unittest.TestCase):
    def test_setup_steps(self):
        steps = setup_steps(True, False, True, False)
        self.assertEqual([done for *_, done in steps], [True, False, True, False])
        self.assertEqual(steps[2][1], "Protection")

    def test_suggest_thresholds(self):
        self.assertIsNone(suggest_thresholds(3000, 30))   # too little data
        self.assertIsNone(suggest_thresholds(100, 600))   # no healthy stream to go by
        self.assertEqual(suggest_thresholds(3000, 120), (750, 150))
        low, disc = suggest_thresholds(800, 120)
        self.assertLess(disc, low)

    def test_comparable_treats_whole_floats_as_ints(self):
        self.assertEqual(comparable({"a": [5.0, 1.5]}), {"a": [5, 1.5]})


class TestSettingsDirty(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigManager(self.tmp.name)
        from gui.settings_tab import SettingsTab
        self.tab = SettingsTab(self.cfg)

    def tearDown(self):
        self.tab.deleteLater()
        self.tmp.cleanup()

    def test_fresh_form_is_clean(self):
        self.assertFalse(self.tab.has_unapplied_changes())

    def test_edit_apply_and_discard(self):
        self.tab.thresh_low.setValue(1234)
        self.assertTrue(self.tab.has_unapplied_changes())
        self.assertEqual(self.cfg.get("thresholds", "low_bitrate_kbps"), 1000)  # preview saved nothing
        self.tab._apply(emit=False)
        self.assertFalse(self.tab.has_unapplied_changes())
        self.assertEqual(self.cfg.get("thresholds", "low_bitrate_kbps"), 1234)
        self.tab.thresh_low.setValue(999)
        self.tab.discard_changes()
        self.assertEqual(self.tab.thresh_low.value(), 1234)
        self.assertFalse(self.tab.has_unapplied_changes())

    def test_edits_carried_across_a_stream_switch_still_count(self):
        sid = self.cfg.add_stream("Cam 2", copy_from=self.cfg.streams()[0]["id"])
        self.tab.reload_streams()
        self.tab.thresh_low.setValue(4321)
        self.tab.stream_combo.setCurrentIndex(self.tab.stream_combo.findData(sid))
        self.assertTrue(self.tab.has_unapplied_changes())

    def test_changes_made_elsewhere_are_not_reverted(self):
        self.cfg.set("logging", "enabled", True)   # dashboard CSV log button
        self.cfg.save()
        self.tab.sync_external()
        self.assertFalse(self.tab.has_unapplied_changes())
        self.tab._apply(emit=False)
        self.assertTrue(self.cfg.get("logging", "enabled"))

    def test_hotkey_round_trips(self):
        self.cfg.set("override", "hotkey", "Ctrl+Alt+F9")
        self.tab.discard_changes()
        self.assertFalse(self.tab.has_unapplied_changes())


class TestPresetDetails(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigManager(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_preset_info_lists_streams(self):
        self.cfg.add_stream("Cam 2", copy_from=self.cfg.streams()[0]["id"])
        self.cfg.save_preset("Show")
        info = self.cfg.preset_info("Show")
        self.assertEqual(info["streams"], ["Main", "Cam 2"])
        self.assertGreater(info["modified"], 0)
        self.assertEqual(self.cfg.preset_info("missing"), {})

    def test_import_rejects_files_that_are_not_settings(self):
        bad = os.path.join(self.tmp.name, "notes.json")
        with open(bad, "w", encoding="utf-8") as f:
            json.dump({"hello": 1}, f)
        with self.assertRaises(ValueError):
            self.cfg.import_preset(bad)
        self.assertNotIn("notes", self.cfg.list_presets())


if __name__ == "__main__":
    unittest.main()


class TestWaitingForFirstPublish(unittest.TestCase):
    """Before a stream has been live once, offline means waiting, not disconnected."""

    def setUp(self):
        from unittest import mock
        from test_engine import FakeOBS, QuietEngine
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigManager(self.tmp.name)
        with self.cfg.batch():
            self.cfg.set("thresholds", "grace_period_s", 2)
            self.cfg.set("thresholds", "recovery_delay_s", 2)
            self.cfg.set("thresholds", "cooldown_s", 0)
            self.cfg.set("thresholds", "averaging_window_s", 2)
            self.cfg.set("scenes", "disconnect_scene", "BRB")
            self.cfg.set("scenes", "low_bitrate_scene", "Low")
        self.obs = FakeOBS()
        self.eng = QuietEngine(self.cfg, self.obs)
        self.log, self.stats = [], []
        self.eng.log_entry.connect(self.log.append)
        self.eng.stats_updated.connect(self.stats.append)
        self.now = 1000.0
        self._patch = mock.patch("bitrate_engine.time.time", lambda: self.now)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmp.cleanup()

    def run_for(self, seconds, kbps, online):
        for _ in range(seconds):
            self.now += 1
            self.eng.set_stream_online(online)
            self.eng.process_bitrate(kbps, kbps, 0.0)

    def test_offline_before_first_publish_does_nothing(self):
        self.run_for(10, 0, False)
        self.assertEqual(self.eng.state, StreamState.NORMAL)
        self.assertEqual(self.obs.current_scene, "Main")
        self.assertTrue(self.stats[-1]["waiting"])
        self.assertEqual(self.stats[-1]["session_drops"], 0)
        self.assertEqual(sum("Waiting for the stream" in m for m in self.log), 1)
        self.assertEqual(self.eng.webhooks, [])

    def test_protection_starts_once_live(self):
        self.run_for(5, 0, False)
        self.run_for(5, 3000, True)
        self.assertFalse(self.stats[-1]["waiting"])
        self.assertTrue(any("Stream is live" in m for m in self.log))
        self.assertLess(self.stats[-1]["uptime_s"], 6)   # session starts with the show
        self.run_for(4, 0, False)
        self.assertEqual(self.eng.state, StreamState.DISCONNECTED)
        self.assertEqual(self.obs.current_scene, "BRB")

    def test_setting_off_keeps_old_behaviour(self):
        self.cfg.set("thresholds", "wait_for_first_publish", False)
        self.run_for(4, 0, False)
        self.assertEqual(self.eng.state, StreamState.DISCONNECTED)

    def test_rehearsal_works_while_waiting(self):
        self.run_for(2, 0, False)
        self.eng.simulate("disconnect")
        self.run_for(1, 0, False)
        self.assertEqual(self.obs.current_scene, "BRB")
        self.eng.simulate("")
        self.run_for(1, 0, False)
        self.assertEqual(self.obs.current_scene, "Main")

    def test_existing_configs_get_the_setting(self):
        path = os.path.join(self.tmp.name, "config.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for st in data["streams"]:
            st["thresholds"].pop("wait_for_first_publish", None)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        again = ConfigManager(self.tmp.name)
        self.assertTrue(again.stream_view(again.streams()[0]["id"]).get(
            "thresholds", "wait_for_first_publish"))

    def test_summary_shows_waiting_as_grey(self):
        s = summarize([("Main", "WAITING")], True, True)
        self.assertEqual((s["level"], s["title"]), ("offline", "Waiting for stream"))


class TestHotkeyStatus(unittest.TestCase):
    def test_status_for_settings_page(self):
        from PyQt6.QtWidgets import QWidget
        from gui.global_hotkey import GlobalHotkey
        owner = QWidget()
        hk = GlobalHotkey(owner, parent=owner)
        hk.register("")
        self.assertEqual((hk.status, hk.status_ok), ("", True))
        hk.register("Ctrl+Shift+F12")
        self.assertTrue(hk.status)
        hk.unregister()
