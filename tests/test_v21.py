"""
Tests for the log file and error handlers, diagnostics, setup check,
remote control API.
Run: python -m unittest discover -s tests
"""
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QApplication

import app_log
from config_manager import ConfigManager

# QApplication, not QCoreApplication: some test modules build widgets
_app = QApplication.instance() or QApplication([])


class TestAppLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        logger = logging.getLogger(app_log.LOGGER_NAME)
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()
        self.tmp.cleanup()

    def test_file_log_written_and_read_back(self):
        path = app_log.setup_file_log(self.tmp.name)
        self.assertTrue(str(path).endswith(os.path.join("logs", "streamguardian.log")))
        app_log.write("hello log")
        self.assertTrue(app_log.recent_lines(5)[-1].endswith("INFO hello log"))

    def test_redact_paths(self):
        home = os.path.expanduser("~")
        user = os.path.basename(home.rstrip("\\/"))
        text = app_log.redact_paths(f"file at {home}/sounds/a.wav by {user}")
        self.assertNotIn(home, text)
        self.assertIn("%USERPROFILE%/sounds/a.wav", text)
        if len(user) >= 3:
            self.assertNotIn(user, text)

    def test_uncaught_errors_are_logged_and_reported(self):
        app_log.setup_file_log(self.tmp.name)
        old_hook, old_thread_hook = sys.excepthook, threading.excepthook
        old_stderr = sys.stderr
        try:
            sys.stderr = None  # keep test output clean
            reporter = app_log.install_error_handlers()
            got = []
            reporter.error.connect(lambda summary, details: got.append(summary))
            try:
                raise ValueError("boom in slot")
            except ValueError:
                sys.excepthook(*sys.exc_info())
            t = threading.Thread(target=lambda: 1 / 0, name="Worker")
            t.start()
            t.join()
            # From another thread the report is a queued signal: let it arrive
            QCoreApplication.processEvents()
            self.assertEqual(got[0], "ValueError: boom in slot")
            self.assertEqual(got[1], "ZeroDivisionError: division by zero (in Worker)")
            log = "\n".join(app_log.recent_lines(100))
            self.assertIn("UNEXPECTED ERROR ValueError: boom in slot", log)
            self.assertIn("Traceback", log)
        finally:
            sys.excepthook, threading.excepthook = old_hook, old_thread_hook
            sys.stderr = old_stderr


class TestDiagnostics(unittest.TestCase):
    def test_secrets_and_home_removed(self):
        import diagnostics
        tmp = tempfile.TemporaryDirectory()
        try:
            cfg = ConfigManager(config_dir=tmp.name)
            home = os.path.expanduser("~")
            with cfg.batch():
                cfg.set("obs", "password", "hunter2")
                cfg.set("srs", "auth_token", "tok-123")
                cfg.set("notifications", "webhook_url", "https://discord.com/api/webhooks/1/secret")
                cfg.set("notifications", "audio_recovery", os.path.join(home, "Music", "ok.wav"))
                cfg.set("overlay", "api_token", "remote-token-xyz")
            report = diagnostics.build_report(cfg, "2.1.0", obs_connected=False,
                                              setup_issues=["Whitelist: scene 'X' doesn't exist in OBS"])
            for secret in ("hunter2", "tok-123", "discord.com/api/webhooks/1/secret", home, "remote-token-xyz"):
                self.assertNotIn(secret, report)
            self.assertIn('"password": "<set>"', report)
            self.assertIn("Version: 2.1.0", report)
            self.assertIn("Setup check: 1 problem(s)", report)
            self.assertIn("Main: oryx", report)
        finally:
            tmp.cleanup()


class TestSetupCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigManager(config_dir=self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, scenes, transitions=(), sources=None):
        from setup_check import check_setup
        return check_setup(self.cfg, list(scenes), list(transitions),
                           lambda scene: (sources or {}).get(scene))

    def test_all_good(self):
        with self.cfg.batch():
            self.cfg.set("scenes", "low_bitrate_scene", "Low")
            self.cfg.set("scenes", "disconnect_scene", "BRB")
        self.assertEqual(self.check(["Main", "Low", "BRB"]), [])

    def test_problems_found(self):
        with self.cfg.batch():
            self.cfg.set("scenes", "low_bitrate_scene", "Lowww")          # typo
            self.cfg.set("scenes", "disconnect_mode", "source")
            self.cfg.set("scenes", "disconnect_source_scene", "Main")
            self.cfg.set("scenes", "disconnect_source_name", "Cam")       # not in scene
            self.cfg.set("scenes", "whitelist", ["Starting Soon"])
            self.cfg.set("scenes", "scene_overrides", [{"when_on": "Gaming", "low": "Main", "disconnect": ""}])
            self.cfg.set("scenes", "use_custom_transition", True)
            self.cfg.set("scenes", "transition_name", "Stinger")
        issues = self.check(["Main"], ["Cut", "Fade"], {"Main": ["Webcam"]})
        text = "\n".join(issues)
        self.assertIn("scene 'Lowww' doesn't exist", text)
        self.assertIn("source 'Cam' isn't in scene 'Main'", text)
        self.assertIn("Whitelist: scene 'Starting Soon'", text)
        self.assertIn("When on scene 'Gaming'", text)
        self.assertIn("Custom transition 'Stinger'", text)
        self.assertEqual(len(issues), 5)

    def test_empty_target_and_stream_prefix(self):
        self.cfg.set("scenes", "low_bitrate_scene", "")
        self.cfg.add_stream("Cam 2")
        issues = self.check(["Main"])
        self.assertTrue(any(i.startswith("[Main] Low Bitrate protection: no scene chosen") for i in issues))
        self.assertTrue(any(i.startswith("[Cam 2] ") for i in issues))


class TestControlAPI(unittest.TestCase):
    PORT = 18796

    def setUp(self):
        from overlay_server import OverlayServer
        self.srv = OverlayServer()
        self.commands = []
        self.srv.on_command = lambda a, v, s: self.commands.append((a, v, s))
        self.srv.meta = {"version": "2.1.0", "autoswitch": True}
        self.srv.set_streams([("a1", "Main"), ("b2", "Cam 2")])
        self.assertEqual(self.srv.start(self.PORT), "")

    def tearDown(self):
        self.srv.stop()

    def get(self, path, method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.PORT}{path}", method=method,
                                     data=b"" if method == "POST" else None)
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            body = e.read()
            e.close()
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, {}

    def test_off_by_default(self):
        self.assertEqual(self.get("/api/status")[0], 404)

    def test_status_and_token(self):
        self.srv.api_enabled, self.srv.api_token = True, "s3cret"
        code, body = self.get("/api/status")
        self.assertEqual((code, body["autoswitch"], [s["name"] for s in body["streams"]]),
                         (200, True, ["Main", "Cam 2"]))
        self.assertEqual(self.get("/api/autoswitch?state=off")[0], 403)
        self.assertEqual(self.get("/api/autoswitch?state=off&token=wrong")[0], 403)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.get("/api/autoswitch?state=off&token=s3cret")[0], 200)
        self.assertEqual(self.get("/api/autoswitch?state=toggle&token=s3cret", "POST")[0], 200)
        self.assertEqual(self.commands, [("autoswitch", "off", ""), ("autoswitch", "toggle", "")])

    def test_test_commands_and_validation(self):
        self.srv.api_enabled, self.srv.api_token = True, "t"
        self.assertEqual(self.get("/api/test?kind=disconnect&stream=cam%202&token=t")[0], 200)
        self.assertEqual(self.get("/api/test?kind=end&token=t")[0], 200)     # default: first stream
        self.assertEqual(self.get("/api/test?kind=low&stream=Nope&token=t")[0], 404)
        self.assertEqual(self.get("/api/test?kind=explode&token=t")[0], 400)
        self.assertEqual(self.get("/api/autoswitch?state=maybe&token=t")[0], 400)
        self.assertEqual(self.commands, [("test", "disconnect", "b2"), ("test", "", "a1")])

    def test_overlay_page_only_when_overlay_on(self):
        self.srv.api_enabled, self.srv.api_token, self.srv.serve_overlay = True, "t", False
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"http://127.0.0.1:{self.PORT}/stats.json", timeout=3)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
