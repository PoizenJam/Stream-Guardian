"""
Main window: ties together all components with tabs, menus, system tray, and global hotkey.

Runs one IngestPoller (own thread) and one BitrateEngine
per configured stream. All engines live on a single engine thread and share
one SceneArbiter, so scene switches from different streams can't conflict.
The window only talks to engines through queued signals (EngineControl) and
reads their data from the stats_updated payload.
"""
import sys
import os
import json
import threading
import webbrowser

import time

from PyQt6.QtWidgets import (
    QMainWindow, QTabWidget, QApplication, QSystemTrayIcon,
    QMenu, QStatusBar, QMessageBox, QLabel,
)

from PyQt6.QtCore import Qt, QTimer, QThread, QUrl, QObject, QByteArray, pyqtSignal
from PyQt6.QtGui import QAction, QIcon, QPixmap, QPainter, QColor, QDesktopServices
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput

from config_manager import ConfigManager, APP_NAME, APP_VERSION
from ingest_client import IngestPoller
from obs_client import OBSClient
from bitrate_engine import BitrateEngine
from scene_arbiter import SceneArbiter
from overlay_server import OverlayServer
from updater import UpdateChecker
import autostart
import app_log
import diagnostics
import setup_check
from ui_logic import summarize, setup_steps, friendly_error, STATE_WORDS
from gui.dashboard import DashboardTab
from gui.settings_tab import SettingsTab
from gui.presets_tab import PresetsTab
from gui.log_tab import LogTab
from gui.global_hotkey import GlobalHotkey
from gui.themes import COLORS_DARK, COLORS_LIGHT, build_stylesheet, make_check_image


def make_icon():
    """Load the app icon from file, falling back to a procedural one."""
    # Try to load icon.png / icon.ico from the app directory
    search_dirs = [os.path.dirname(os.path.abspath(sys.argv[0]))]
    # PyInstaller single-file exe extracts data to _MEIPASS temp dir
    if getattr(sys, '_MEIPASS', None):
        search_dirs.insert(0, sys._MEIPASS)

    for base_dir in search_dirs:
        for name in ("icon.png", "icon.ico"):
            path = os.path.join(base_dir, name)
            if os.path.isfile(path):
                icon = QIcon(path)
                if not icon.isNull():
                    return icon

    # Fallback: procedural purple S-diamond
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    painter.setBrush(QColor("#9100ff"))
    painter.setPen(Qt.PenStyle.NoPen)
    from PyQt6.QtGui import QPolygon
    from PyQt6.QtCore import QPoint
    # Upper-right chevron
    painter.drawPolygon(QPolygon([
        QPoint(8, 28), QPoint(32, 4), QPoint(56, 28), QPoint(36, 28),
    ]))
    # Lower-left chevron
    painter.drawPolygon(QPolygon([
        QPoint(8, 36), QPoint(28, 36), QPoint(32, 60), QPoint(56, 36),
    ]))

    painter.end()
    return QIcon(pixmap)


BADGE_COLORS = {"ok": "#3ec45c", "low": "#e0a030", "down": "#e04040", "offline": "#8a8a8a"}


def badge_icon(base: QIcon, level: str, paused: bool) -> QIcon:
    """The app icon with a status dot in the corner; pause bars when auto-switch is off."""
    size = 64
    pixmap = base.pixmap(size, size)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    d = 34
    x = y = size - d
    painter.setPen(QColor(0, 0, 0, 160))
    painter.setBrush(QColor(BADGE_COLORS.get(level, BADGE_COLORS["offline"])))
    painter.drawEllipse(x, y, d - 1, d - 1)
    if paused:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("white"))
        bar_w, bar_h = 6, 16
        top = y + (d - bar_h) // 2
        painter.drawRect(x + d // 2 - bar_w - 2, top, bar_w, bar_h)
        painter.drawRect(x + d // 2 + 2, top, bar_w, bar_h)
    painter.end()
    return QIcon(pixmap)


class EngineControl(QObject):
    """Per-engine request signals. Emitting one queues the call into the
    engine thread (the engine's slots run there)."""
    sig_override = pyqtSignal(bool)
    sig_reset = pyqtSignal()
    sig_logging = pyqtSignal(bool)
    sig_simulate = pyqtSignal(str)
    sig_retire = pyqtSignal()


class StreamRuntime:
    """Everything running for one configured stream."""

    def __init__(self, stream_id, view, poller, engine, control):
        self.id = stream_id
        self.view = view
        self.poller = poller
        self.engine = engine
        self.control = control
        self.stats = {}
        self.srs_status = (False, "Disconnected")
        self.stream_status = (False, "No stream detected")
        self.test = ""

    @property
    def name(self) -> str:
        return self.view.name


class MainWindow(QMainWindow):
    # Background Fetch Sources result: scene, state_key, items
    _sources_ready = pyqtSignal(str, str, list)
    # Setup check result from its worker thread: list of problem strings
    _setup_checked = pyqtSignal(list)
    # Remote control command from the web server thread: action, value, stream id
    _api_command = pyqtSignal(str, str, str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        # Below this the dashboard toolbar can't fit its buttons
        self.setMinimumSize(900, 600)
        self.resize(1100, 720)

        # Core components
        self.cfg = ConfigManager()
        # Rolling log file next to the settings (%APPDATA%\StreamGuardian\logs)
        app_log.setup_file_log(self.cfg.config_dir)
        app_log.write(f"===== {APP_NAME} {APP_VERSION} starting =====")
        self.obs = OBSClient(self.cfg)
        self._setup_issues = None   # last setup check result (None = not run yet)
        self._setup_check_running = False
        self._setup_announce = False
        self._last_error_dialog = 0.0

        # Engine thread shared by every stream's engine, with one scene arbiter
        self.engine_thread = QThread(self)
        self.engine_thread.setObjectName("StreamGuardianEngine")
        self.arbiter = SceneArbiter(self.obs)
        self.arbiter.moveToThread(self.engine_thread)
        self.runtimes = {}   # stream id -> StreamRuntime, in config order
        # Window size, tab and stream from last time; kept out of config.json
        # so presets and diagnostics don't carry them
        self._window_state_path = os.path.join(str(self.cfg.config_dir), "window_state.json")
        self._window_state = self._read_window_state()
        ids = [st["id"] for st in self.cfg.streams()]
        last = self._window_state.get("stream")
        self.selected_id = last if last in ids else ids[0]
        self._autoswitch_on = True
        self._autoswitch_off_since = 0.0
        self._obs_connected = False
        self._obs_down_logged = False
        self._summary = None
        self._badge_cache = {}
        self._check_image = None   # tick image path, written on first theme apply

        # Alert sounds are played here: QMediaPlayer belongs on the GUI thread
        self._init_audio()

        self.overlay = OverlayServer()
        self.overlay.on_command = lambda action, value, sid: self._api_command.emit(action, value, sid)
        self.overlay.meta = {"version": APP_VERSION, "autoswitch": True}
        self.updater = UpdateChecker(APP_VERSION, parent=self)
        self._update_manual = False

        # Icon
        self._icon = make_icon()
        self.setWindowIcon(self._icon)

        # Build UI
        self._build_menus()
        self._build_tabs()
        self._build_statusbar()
        self._build_tray()
        self._build_hotkey()

        # Connect signals
        self._connect_signals()

        if self.cfg.load_message:
            self.tab_log.append(f"Config: {self.cfg.load_message}")

        # Apply theme
        self._apply_theme()

        # Always-on-top flag (main.py decides whether to show the window)
        if self.cfg.get("gui", "always_on_top"):
            self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)

        self._restore_window_state()

        # Start services: engine thread first so no sample arrives before it runs
        self.engine_thread.start()
        self._sync_streams()
        self.obs.start()
        self._apply_overlay()
        self._apply_autostart()
        if self.cfg.get("startup", "check_updates"):
            QTimer.singleShot(5000, self.updater.check)

    # --- Audio ---

    def _init_audio(self):
        try:
            self._audio_player = QMediaPlayer(self)
            self._audio_output = QAudioOutput(self)
            self._audio_player.setAudioOutput(self._audio_output)
        except Exception:
            self._audio_player = None
            self._audio_output = None

    def _play_audio(self, file_path: str, volume: int):
        if not self._audio_player:
            return
        try:
            self._audio_output.setVolume(max(0, min(volume, 100)) / 100.0)
            self._audio_player.setSource(QUrl.fromLocalFile(file_path))
            self._audio_player.play()
        except Exception as e:
            self.tab_log.append(f"Audio playback error: {e}")

    # --- UI construction ---

    def _build_menus(self):
        menubar = self.menuBar()

        # File menu
        file_menu = menubar.addMenu("&File")

        act_reset_session = QAction("Reset Session Stats", self)
        act_reset_session.triggered.connect(self._reset_session)
        file_menu.addAction(act_reset_session)

        file_menu.addSeparator()

        act_quit = QAction("E&xit", self)
        act_quit.setShortcut("Ctrl+Q")
        act_quit.triggered.connect(self._quit)
        file_menu.addAction(act_quit)

        # View menu
        view_menu = menubar.addMenu("&View")

        self.act_dark = QAction("Dark Theme", self)
        self.act_dark.setCheckable(True)
        self.act_dark.triggered.connect(lambda: self._set_theme("dark"))

        self.act_light = QAction("Light Theme", self)
        self.act_light.setCheckable(True)
        self.act_light.triggered.connect(lambda: self._set_theme("light"))

        view_menu.addAction(self.act_dark)
        view_menu.addAction(self.act_light)
        view_menu.addSeparator()

        self.act_on_top = QAction("Always on Top", self)
        self.act_on_top.setCheckable(True)
        self.act_on_top.setChecked(self.cfg.get("gui", "always_on_top"))
        self.act_on_top.triggered.connect(self._toggle_on_top)
        view_menu.addAction(self.act_on_top)

        # Help menu
        help_menu = menubar.addMenu("&Help")
        act_check = QAction("Check Setup Against OBS", self)
        act_check.triggered.connect(lambda: self._run_setup_check(announce=True))
        help_menu.addAction(act_check)
        act_diag = QAction("Copy Diagnostics", self)
        act_diag.setToolTip("Copy version, settings (secrets removed) and recent log to the clipboard")
        act_diag.triggered.connect(self._copy_diagnostics)
        help_menu.addAction(act_diag)
        act_logs = QAction("Open Log Folder", self)
        act_logs.triggered.connect(self._open_log_folder)
        help_menu.addAction(act_logs)
        help_menu.addSeparator()
        act_update = QAction("Check for Updates...", self)
        act_update.triggered.connect(self._check_updates_manual)
        help_menu.addAction(act_update)
        act_about = QAction(f"About {APP_NAME}", self)
        act_about.triggered.connect(self._show_about)
        help_menu.addAction(act_about)

    def _build_tabs(self):
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)

        self.tab_dashboard = DashboardTab(self.cfg.stream_view(self.selected_id))
        self.tab_settings = SettingsTab(self.cfg)
        self.tab_presets = PresetsTab(self.cfg)
        self.tab_log = LogTab()

        self.tabs.addTab(self.tab_dashboard, "Dashboard")
        self.tabs.addTab(self.tab_settings, "Settings")
        self.tabs.addTab(self.tab_presets, "Presets")
        self.tabs.addTab(self.tab_log, "Log")

    def _build_statusbar(self):
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        # A normal (non-permanent) widget: temporary messages cover it, then it returns
        self.status_label = QLabel("Starting up...")
        self.status_bar.addWidget(self.status_label, 1)

    def _build_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = None
            return

        self._tray = QSystemTrayIcon(self._icon, self)

        tray_menu = QMenu()
        act_show = tray_menu.addAction("Show")
        act_show.triggered.connect(self._show_from_tray)

        self._tray_autoswitch_action = tray_menu.addAction("Turn Auto-switch Off")
        self._tray_autoswitch_action.triggered.connect(self._toggle_autoswitch)

        tray_menu.addSeparator()
        act_quit = tray_menu.addAction("Quit")
        act_quit.triggered.connect(self._quit)

        self._tray.setContextMenu(tray_menu)
        self._tray.activated.connect(self._tray_activated)
        self._tray.show()

    @property
    def tray_available(self) -> bool:
        return self._tray is not None

    def _build_hotkey(self):
        """Create the system-wide auto-switch hotkey and register it from config."""
        self._hotkey = GlobalHotkey(self, parent=self)
        self._hotkey.activated.connect(self._toggle_autoswitch)
        self._register_hotkey()

    def _register_hotkey(self):
        try:
            self.tab_log.append(self._hotkey.register(self.cfg.get("override", "hotkey")))
            self.tab_settings.set_hotkey_status(self._hotkey.status, self._hotkey.status_ok)
        except Exception as e:
            self.tab_log.append(f"Failed to register hotkey: {e}")

    def _connect_signals(self):
        # OBS signals
        self.obs.connected.connect(self._on_obs_status)
        self.obs.scene_changed.connect(self._on_scene_changed)
        self.obs.scene_list_updated.connect(self._on_scene_list)
        self.obs.transition_list_updated.connect(self._on_transition_list)
        self.obs.error.connect(lambda msg: self.tab_log.append(f"OBS error: {msg}"))
        self._setup_checked.connect(self._on_setup_checked)
        self._api_command.connect(self._on_api_command)
        self.tab_settings.request_setup_check.connect(lambda: self._run_setup_check(announce=True))
        self.tab_settings.request_play.connect(self._play_audio)
        # Setup check runs shortly after OBS connects and whenever its scene
        # list or the settings change (debounced: several triggers, one check)
        self._setup_timer = QTimer(self)
        self._setup_timer.setSingleShot(True)
        self._setup_timer.setInterval(1500)
        self._setup_timer.timeout.connect(self._run_setup_check)

        # Scene arbiter (shared by all streams, lives on the engine thread)
        self.arbiter.log_entry.connect(self.tab_log.append)

        # Rehearsal buttons act on the stream shown on the dashboard
        self.tab_dashboard.btn_test_low.clicked.connect(lambda: self._simulate("low"))
        self.tab_dashboard.btn_test_disc.clicked.connect(lambda: self._simulate("disconnect"))
        self.tab_dashboard.btn_test_end.clicked.connect(lambda: self._simulate(""))
        self.tab_dashboard.stream_selected.connect(self._select_stream)

        # Settings
        self.tab_settings.settings_changed.connect(self._on_settings_changed)
        self.tab_settings.request_sources.connect(self._on_request_sources)
        self._sources_ready.connect(self._on_sources_ready)
        self.tab_presets.preset_loaded.connect(self._on_preset_loaded)

        self.tab_dashboard.btn_autoswitch.toggled.connect(self._set_autoswitch)
        d = self.tab_dashboard
        d.srs_status.clicked.connect(lambda: self._open_settings("Stream"))
        d.stream_status.clicked.connect(lambda: self._open_settings("Stream"))
        d.obs_status.clicked.connect(lambda: self._open_settings("OBS"))
        d.open_settings.connect(self._open_settings)
        d.getting_started_hidden.connect(self._on_getting_started_hidden)
        # Reminds from the tray while auto-switch stays off
        self._reminder_timer = QTimer(self)
        self._reminder_timer.setSingleShot(True)
        self._reminder_timer.timeout.connect(self._remind_autoswitch_off)

        # Log toggle from dashboard
        self.tab_dashboard.btn_log_toggle.toggled.connect(self._on_log_toggle)
        self.tab_dashboard.spin_graph_window.valueChanged.connect(
            lambda _v: self.tab_settings.sync_external())

        # Updates
        self.updater.result.connect(self._on_update_result)
        self.updater.failed.connect(self._on_update_failed)

    # --- Streams ---

    def _sync_streams(self):
        """Start runtimes for new streams, retire removed ones, keep order."""
        configured = [s["id"] for s in self.cfg.streams()]
        for sid in list(self.runtimes):
            if sid not in configured:
                self._stop_stream(sid)
        for sid in configured:
            if sid not in self.runtimes:
                self._start_stream(sid)
        self.runtimes = {sid: self.runtimes[sid] for sid in configured}

        multi = len(self.runtimes) > 1
        for rt in self.runtimes.values():
            rt.engine.prefix_logs = multi  # plain bool, read on the engine thread
        if self.selected_id not in self.runtimes:
            self.selected_id = configured[0]
        self.overlay.set_streams([(sid, self.runtimes[sid].name) for sid in configured])
        self.tab_dashboard.set_streams([(sid, rt.name) for sid, rt in self.runtimes.items()],
                                       self.selected_id)
        self.tab_log.set_streams([rt.name for rt in self.runtimes.values()])
        self._refresh_getting_started()
        self._select_stream(self.selected_id)
        self._refresh_summary()

    def _start_stream(self, sid: str):
        view = self.cfg.stream_view(sid)
        poller = IngestPoller(view)
        engine = BitrateEngine(view, self.obs, arbiter=self.arbiter)
        engine.prefix_logs = len(self.cfg.streams()) > 1
        engine.moveToThread(self.engine_thread)
        control = EngineControl(self)
        rt = StreamRuntime(sid, view, poller, engine, control)
        self.runtimes[sid] = rt

        # Ingest data straight to the engine thread (queued)
        poller.bitrate_update.connect(engine.process_bitrate)
        poller.stream_online.connect(engine.set_stream_online)
        poller.link_stats.connect(engine.set_link_stats)
        self.obs.streaming_changed.connect(engine.set_obs_streaming)
        engine.set_obs_streaming(self.obs.is_streaming)
        # Window updates (bound methods of this window: delivered on the GUI thread)
        poller.connection_status.connect(self._on_srs_status)
        poller.stream_online.connect(self._on_stream_status)
        poller.error.connect(self._on_poller_error)
        engine.state_changed.connect(self._on_state_changed)
        engine.stats_updated.connect(self._on_stats)
        engine.log_entry.connect(self.tab_log.append)
        engine.play_audio.connect(self._play_audio)
        engine.test_mode_changed.connect(self._on_test_mode)

        control.sig_override.connect(engine.set_override)
        control.sig_reset.connect(engine.reset_session)
        control.sig_logging.connect(engine.set_logging)
        control.sig_simulate.connect(engine.simulate)
        control.sig_retire.connect(engine.retire)

        if not self._autoswitch_on:
            control.sig_override.emit(True)
        if self.cfg.get("logging", "enabled"):
            control.sig_logging.emit(True)
        poller.start()

    def _stop_stream(self, sid: str):
        rt = self.runtimes.pop(sid, None)
        if not rt:
            return
        rt.poller.stop()
        # Undo its OBS actions and close its CSV on the engine thread, then free it
        rt.control.sig_retire.emit()
        rt.engine.deleteLater()
        self.tab_log.append(f"Stream '{rt.name}' removed")
        self._refresh_summary()

    def _runtime_for_sender(self):
        src = self.sender()
        for rt in self.runtimes.values():
            if src is rt.engine or src is rt.poller:
                return rt
        return None

    def _select_stream(self, sid: str):
        if sid not in self.runtimes:
            return
        self.selected_id = sid
        rt = self.runtimes[sid]
        self.tab_dashboard.set_view(rt.view)
        self.tab_dashboard.srs_status.set_status(*rt.srs_status)
        self.tab_dashboard.stream_status.set_status(*rt.stream_status)
        self.tab_dashboard.set_test_mode(rt.test)
        if rt.stats:
            self._render_stats(rt.stats)

    def _simulate(self, kind: str):
        rt = self.runtimes.get(self.selected_id)
        if rt:
            rt.control.sig_simulate.emit(kind)

    # --- Signal handlers ---

    def _on_stats(self, stats: dict):
        sid = stats.get("stream_id")
        rt = self.runtimes.get(sid)
        if not rt:
            return
        rt.stats = stats
        self.overlay.update(sid, {
            "name": rt.name,
            "state": stats.get("state", "NORMAL"),
            "test": stats.get("test", ""),
            "current_kbps": stats.get("current_kbps", 0),
            "average_kbps": stats.get("average_kbps", 0),
            "link": stats.get("link", {}),
        })
        self.tab_dashboard.update_stream_chip(sid, rt.name, self._display_state(stats),
                                              bool(stats.get("test")))
        if sid == self.selected_id:
            self._render_stats(stats)
        self._refresh_summary()
        if self.tab_settings.isVisible():
            self.tab_settings.update_live(sid, stats)

    def _render_stats(self, stats: dict):
        self.tab_dashboard.update_stats(stats)
        self.tab_dashboard.update_graph(stats.get("graph", []), stats.get("average_kbps", 0))

    def _on_srs_status(self, connected: bool, message: str):
        rt = self._runtime_for_sender()
        if not rt:
            return
        changed = rt.srs_status[0] != connected
        rt.srs_status = (connected, message)
        if changed:
            self._refresh_getting_started()
        if rt.id == self.selected_id:
            self.tab_dashboard.srs_status.set_status(connected, message)

    def _on_stream_status(self, online: bool, stream_id: str):
        rt = self._runtime_for_sender()
        if not rt:
            return
        waiting = (rt.stats or {}).get("waiting", rt.engine.waiting)
        rt.stream_status = (True, stream_id or "online") if online else \
            (False, "Not live yet" if waiting else "No stream detected")
        if rt.id == self.selected_id:
            self.tab_dashboard.stream_status.set_status(*rt.stream_status)

    def _on_poller_error(self, msg: str):
        rt = self._runtime_for_sender()
        prefix = f"[{rt.name}] " if rt and len(self.runtimes) > 1 else ""
        self.tab_log.append(f"{prefix}Ingest error: {msg}")

    def _on_obs_status(self, connected: bool, message: str):
        self.tab_dashboard.obs_status.set_status(connected, message)
        was = self._obs_connected
        self._obs_connected = connected
        self._refresh_summary()
        self._refresh_getting_started()
        if connected:
            self._obs_down_logged = False
            self.tab_log.append(f"OBS: {message}")
            self._setup_timer.start()
        elif was or not self._obs_down_logged:
            # Once per outage: reconnect attempts repeat every few seconds
            self._obs_down_logged = True
            self.tab_log.append(f"OBS not connected: {friendly_error(message)} (retrying)")

    def _on_scene_changed(self, scene: str):
        self.tab_dashboard.update_scene(scene)

    def _on_scene_list(self, scenes: list):
        self.tab_settings.update_scene_combos(scenes)
        self._setup_timer.start()  # a scene may have been renamed or deleted

    # --- Setup check ---

    def _run_setup_check(self, announce: bool = False):
        """Check settings against OBS on a worker thread (OBS requests)."""
        if not self.obs.is_connected:
            if announce:
                QMessageBox.information(self, APP_NAME, "Connect to OBS first: the setup check "
                                        "compares your settings with OBS's scenes and sources.")
            return
        if self._setup_check_running:
            return
        self._setup_check_running = True
        self._setup_announce = announce

        def work():
            try:
                snap = setup_check.collect_obs_snapshot(self.cfg, self.obs)
                issues = setup_check.check_setup(self.cfg, *snap)
            except Exception as e:
                issues = [f"Setup check could not finish: {e}"]
            self._setup_checked.emit(issues)
        threading.Thread(target=work, daemon=True, name="SetupCheck").start()

    def _on_setup_checked(self, issues: list):
        self._setup_check_running = False
        changed = issues != self._setup_issues
        self._setup_issues = issues
        self.tab_dashboard.set_setup_issues(issues)
        if changed or self._setup_announce:
            if issues:
                self.tab_log.append(f"Setup check: {len(issues)} problem(s) found")
                for msg in issues:
                    self.tab_log.append(f"Setup check: {msg}")
            else:
                self.tab_log.append("Setup check: every scene and source in your settings exists in OBS")
        if self._setup_announce:
            self._setup_announce = False
            if issues:
                QMessageBox.warning(self, "Setup Check",
                                    f"{len(issues)} problem(s) found:\n\n" + "\n".join(f"- {m}" for m in issues))
            else:
                QMessageBox.information(self, "Setup Check",
                                        "Every scene, source and transition in your settings exists in OBS.")

    # --- Diagnostics and errors ---

    def _copy_diagnostics(self):
        report = diagnostics.build_report(self.cfg, APP_VERSION, self.obs.is_connected, self._setup_issues)
        QApplication.clipboard().setText(report)
        self.tab_log.append("Diagnostics copied to the clipboard")
        QMessageBox.information(
            self, "Copy Diagnostics",
            "Diagnostics copied to the clipboard: version, settings (passwords, tokens and "
            "webhook URLs removed) and the recent log. Paste it into a message to whoever "
            "is helping you.",
        )

    def _open_log_folder(self):
        path = app_log.log_path()
        folder = str(path.parent) if path else str(self.cfg.config_dir)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def on_unexpected_error(self, summary: str, details: str):
        """An exception nobody caught (any thread). Logged; the app keeps running."""
        self.tab_log.append(f"Unexpected error: {summary} (details in the log file)")
        now = time.monotonic()
        if now - self._last_error_dialog < 60:
            return  # one dialog a minute at most
        self._last_error_dialog = now
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(APP_NAME)
        box.setText("Stream Guardian ran into an unexpected error and kept running.")
        box.setInformativeText(f"{summary}\n\nUse Help > Copy Diagnostics to send the details.")
        box.setDetailedText(details)
        box.setModal(False)
        box.show()

    def _on_transition_list(self, transitions: list):
        self.tab_settings.update_transition_combos(transitions)

    def _on_request_sources(self, scene_name: str, state_key: str):
        """Fetch source items from OBS on a worker thread (an OBS request can
        take up to 3 s if OBS hangs) and deliver them to Settings."""
        def work():
            items = self.obs.get_scene_items(scene_name)
            self._sources_ready.emit(scene_name, state_key, items)
        threading.Thread(target=work, daemon=True, name="FetchSources").start()
        self.status_bar.showMessage(f"Fetching sources from '{scene_name}'...", 3000)

    def _on_sources_ready(self, scene_name: str, state_key: str, items: list):
        self.tab_settings.update_source_list(state_key, items)
        self.tab_log.append(f"Fetched {len(items)} sources from scene '{scene_name}'")

    def _on_state_changed(self, new_state: str, old_state: str):
        rt = self._runtime_for_sender()
        name = f"{rt.name}: " if rt and len(self.runtimes) > 1 else ""
        if rt and rt.engine.is_backup_feed and not rt.test:
            return  # a standby feed's changes aren't worth a notification
        if self._tray:
            suffix = " (test)" if rt and rt.test else ""
            self._tray.showMessage(
                APP_NAME,
                f"{name}{STATE_WORDS.get(new_state, new_state)}{suffix}",
                QSystemTrayIcon.MessageIcon.Information,
                3000,
            )

    def _on_log_toggle(self, enabled: bool):
        """Start or stop CSV bitrate logging for every stream."""
        self.tab_settings.sync_external()
        for rt in self.runtimes.values():
            rt.control.sig_logging.emit(enabled)

    def _on_test_mode(self, state_name: str):
        rt = self._runtime_for_sender()
        if not rt:
            return
        rt.test = state_name
        if state_name and not self.cfg.get("gui", "rehearsed"):
            self.cfg.set("gui", "rehearsed", True)
            self.cfg.save()
            self._refresh_getting_started()
        if rt.id == self.selected_id:
            self.tab_dashboard.set_test_mode(state_name)

    def _refresh_getting_started(self):
        def actions_set(view):
            for key in ("low_bitrate", "disconnect"):
                mode = view.get("scenes", f"{key}_mode")
                field = f"{key}_source_name" if mode == "source" else f"{key}_scene"
                if not view.get("scenes", field):
                    return False
            return True
        runtimes = list(self.runtimes.values())
        self.tab_dashboard.set_getting_started(setup_steps(
            self._obs_connected,
            bool(runtimes) and all(rt.srs_status[0] for rt in runtimes),
            bool(runtimes) and all(actions_set(rt.view) for rt in runtimes),
            bool(self.cfg.get("gui", "rehearsed")),
        ))

    def _on_getting_started_hidden(self):
        self.cfg.set("gui", "getting_started_hidden", True)
        self.cfg.save()

    def _open_settings(self, page: str):
        self.tabs.setCurrentWidget(self.tab_settings)
        self.tab_settings.show_page(page, self.selected_id)

    # --- Auto-switch ---

    def _set_autoswitch(self, on: bool):
        """Single entry point for the button, tray, hotkey and remote control."""
        on = bool(on)
        if on == self._autoswitch_on:
            self.tab_dashboard.set_autoswitch(on)
            return
        # Engine-held, not saved to config: a restart always resumes protection
        self._autoswitch_on = on
        self.overlay.meta["autoswitch"] = on
        for rt in self.runtimes.values():
            rt.control.sig_override.emit(not on)
        self.tab_dashboard.set_autoswitch(on)
        if self._tray:
            self._tray_autoswitch_action.setText(
                "Turn Auto-switch Off" if on else "Turn Auto-switch On")
        if on:
            self._reminder_timer.stop()
            self.tab_log.append("Auto-switch turned on: protection is active")
        else:
            self._autoswitch_off_since = time.time()
            self._start_reminder()
            self.tab_log.append("Auto-switch turned off: OBS scenes will not change automatically")
        self._refresh_summary()

    def _toggle_autoswitch(self):
        self._set_autoswitch(not self._autoswitch_on)

    def _start_reminder(self):
        minutes = int(self.cfg.get("override", "reminder_min") or 0)
        if minutes > 0 and self._tray:
            self._reminder_timer.start(minutes * 60_000)

    def _remind_autoswitch_off(self):
        if self._autoswitch_on or not self._tray:
            return
        minutes = round((time.time() - self._autoswitch_off_since) / 60)
        self._tray.showMessage(
            APP_NAME,
            f"Auto-switch has been off for {minutes} minutes. Protection is paused.",
            QSystemTrayIcon.MessageIcon.Warning, 8000)
        self._start_reminder()

    @staticmethod
    def _display_state(stats) -> str:
        """Engine state, or a display-only one (see ui_logic.STATE_WORDS)."""
        stats = stats or {}
        state = stats.get("state", "NORMAL")
        if stats.get("waiting"):
            return "WAITING"
        if stats.get("idle") == "obs_not_streaming":
            return "OBS_IDLE"
        if stats.get("backup_feed") and state != "NORMAL":
            return "BACKUP_" + state
        return state

    def _refresh_summary(self):
        """Tray icon and tooltip, window title and status bar, from all streams."""
        summary = summarize(
            [(rt.name, self._display_state(rt.stats)) for rt in self.runtimes.values()],
            self._obs_connected, self._autoswitch_on)
        if summary == self._summary:
            return
        self._summary = summary
        self.setWindowTitle(f"{APP_NAME} - {summary['title']}" if summary["title"] else APP_NAME)
        self.status_label.setText(summary["status"])
        if self._tray:
            key = (summary["level"], summary["paused"])
            if key not in self._badge_cache:
                self._badge_cache[key] = badge_icon(self._icon, *key)
            self._tray.setIcon(self._badge_cache[key])
            # Windows truncates tray tooltips at 127 characters
            self._tray.setToolTip(f"{APP_NAME}\n{summary['tooltip']}"[:127])

    # --- Settings ---

    def _on_settings_changed(self):
        self.tab_log.append("Settings updated")
        self._report_save_error()
        self._apply_theme()

        # Streams added/removed/renamed in Settings
        self._sync_streams()

        # Refresh dashboard ingest label (SRS / MediaMTX / Ingest)
        self.tab_dashboard.refresh_ingest_label()

        # Re-register hotkey (takes effect immediately, no restart needed)
        self._register_hotkey()
        if not self._autoswitch_on:
            self._reminder_timer.stop()
            self._start_reminder()
        self._refresh_getting_started()

        # Graph line visibility options
        self.tab_dashboard.refresh_graph_options()

        # Sync dashboard log button with settings
        log_enabled = self.cfg.get("logging", "enabled")
        self.tab_dashboard.btn_log_toggle.blockSignals(True)
        self.tab_dashboard.btn_log_toggle.setChecked(log_enabled)
        self.tab_dashboard._update_log_btn(log_enabled)
        self.tab_dashboard.btn_log_toggle.blockSignals(False)

        # Restart logging (new file) or stop it, on the engine thread
        for rt in self.runtimes.values():
            rt.control.sig_logging.emit(log_enabled)

        # Sync graph window spinner
        self.tab_dashboard.spin_graph_window.blockSignals(True)
        self.tab_dashboard.spin_graph_window.setValue(self.cfg.get("graph", "history_seconds"))
        self.tab_dashboard.spin_graph_window.blockSignals(False)

        # Update always-on-top
        on_top = self.cfg.get("gui", "always_on_top")
        self.act_on_top.setChecked(on_top)
        self._apply_on_top(on_top)

        self._apply_overlay()
        self._apply_autostart()
        self._setup_timer.start()

    def _report_save_error(self):
        if self.cfg.save_error:
            self.tab_log.append(f"Config error: {self.cfg.save_error}")

    def _on_preset_loaded(self):
        # Run the full settings-changed path so streams, logging, hotkey,
        # always-on-top and graph options follow the preset.
        self.tab_settings.reload_streams()
        self._on_settings_changed()
        self.tab_log.append("Preset loaded, settings refreshed")
        self.status_bar.showMessage("Preset loaded", 5000)

    def _apply_overlay(self):
        """Run the local web server if the overlay or the remote control API is on."""
        overlay_on = bool(self.cfg.get("overlay", "enabled"))
        api_on = bool(self.cfg.get("overlay", "api_enabled")) and bool(self.cfg.get("overlay", "api_token"))
        self.overlay.serve_overlay = overlay_on
        self.overlay.api_enabled = api_on
        self.overlay.api_token = self.cfg.get("overlay", "api_token")
        want = overlay_on or api_on
        port = int(self.cfg.get("overlay", "port"))
        lan = bool(self.cfg.get("overlay", "allow_lan"))
        host = "0.0.0.0" if lan else "127.0.0.1"
        if want and (not self.overlay.running or self.overlay.bound != (host, port)):
            err = self.overlay.start(port, lan)
            if err:
                self.tab_log.append(f"Web server error: {err}")
            else:
                parts = [p for p, on in (("overlay", overlay_on), ("remote control", api_on)) if on]
                self.tab_log.append(f"Web server running on http://127.0.0.1:{port}/ ({' and '.join(parts)})"
                                    + (", also reachable from your network" if lan else ""))
        elif not want and self.overlay.running:
            self.overlay.stop()
            self.tab_log.append("Web server stopped")

    def _on_api_command(self, action: str, value: str, sid: str):
        """Remote control (Stream Deck, bots), delivered on the GUI thread."""
        if action == "autoswitch":
            want_on = {"on": True, "off": False, "toggle": not self._autoswitch_on}[value]
            self.tab_log.append(f"Remote control: auto-switch {'on' if want_on else 'off'}")
            self._set_autoswitch(want_on)
        elif action == "test":
            rt = self.runtimes.get(sid)
            if rt:
                self.tab_log.append(f"Remote control: test {value or 'end'} on '{rt.name}'")
                rt.control.sig_simulate.emit(value)

    def _apply_autostart(self):
        if not autostart.supported():
            return
        enabled = bool(self.cfg.get("startup", "start_with_windows"))
        err = autostart.sync(enabled)
        if err:
            self.tab_log.append(f"Start with Windows: {err}")

    # --- Updates ---

    def _check_updates_manual(self):
        self._update_manual = True
        self.status_bar.showMessage("Checking for updates...", 5000)
        self.updater.check()

    def _on_update_result(self, tag: str, url: str):
        manual, self._update_manual = self._update_manual, False
        if not tag:
            if manual:
                QMessageBox.information(self, APP_NAME, f"You have the latest version ({APP_VERSION}).")
            return
        msg = f"{APP_NAME} {tag} is available (you have {APP_VERSION})."
        self.tab_log.append(f"Update: {msg} {url}")
        self.status_bar.showMessage(msg, 15000)
        if manual:
            if QMessageBox.question(self, APP_NAME, msg + "\n\nOpen the download page?") \
                    == QMessageBox.StandardButton.Yes:
                webbrowser.open(url)
        elif self._tray:
            self._tray.showMessage(APP_NAME, msg + " See Help > Check for Updates.",
                                   QSystemTrayIcon.MessageIcon.Information, 8000)

    def _on_update_failed(self, err: str):
        manual, self._update_manual = self._update_manual, False
        if manual:
            QMessageBox.warning(self, APP_NAME, f"Could not check for updates:\n{err}")

    # --- Theme ---

    def _apply_theme(self):
        dark = self.cfg.get("gui", "theme") == "dark"
        if self._check_image is None:
            self._check_image = make_check_image(self.cfg.config_dir)
        QApplication.instance().setStyleSheet(
            build_stylesheet(COLORS_DARK if dark else COLORS_LIGHT, self._check_image))
        self.act_dark.setChecked(dark)
        self.act_light.setChecked(not dark)
        self.tab_dashboard.refresh_theme()

    def _set_theme(self, theme: str):
        self.cfg.set("gui", "theme", theme)
        self.cfg.save()
        self._apply_theme()
        self.tab_settings.sync_external()

    def _toggle_on_top(self, checked):
        self.cfg.set("gui", "always_on_top", checked)
        self.cfg.save()
        self._apply_on_top(checked)
        self.tab_settings.sync_external()

    def _apply_on_top(self, on_top):
        flags = self.windowFlags()
        new_flags = (flags | Qt.WindowType.WindowStaysOnTopHint) if on_top \
            else (flags & ~Qt.WindowType.WindowStaysOnTopHint)
        if new_flags == flags:
            return
        # setWindowFlags hides the window; only re-show it if it was visible,
        # so applying settings doesn't pop the window out of the tray.
        was_visible = self.isVisible()
        self.setWindowFlags(new_flags)
        if was_visible:
            self.show()

    # --- Tray ---

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._show_from_tray()

    def _show_from_tray(self):
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def closeEvent(self, event):
        if self.cfg.get("gui", "minimize_to_tray") and self._tray:
            self.hide()
            self._tray.showMessage(
                APP_NAME,
                "Running in system tray. Right-click to quit.",
                QSystemTrayIcon.MessageIcon.Information,
                2000,
            )
            event.ignore()
        else:
            if not self._confirm_unapplied():
                event.ignore()
                return
            # Accepting the event closes the window but does not stop the Qt
            # event loop: the ingest and OBS threads would keep the process alive.
            self._shutdown()
            event.accept()
            QApplication.quit()

    # --- Window state ---

    def _read_window_state(self) -> dict:
        try:
            with open(self._window_state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _restore_window_state(self):
        geometry = self._window_state.get("geometry")
        if isinstance(geometry, str):
            try:
                self.restoreGeometry(QByteArray.fromHex(geometry.encode("ascii")))
            except (ValueError, UnicodeEncodeError):
                pass
        tab = self._window_state.get("tab")
        if isinstance(tab, int) and 0 <= tab < self.tabs.count():
            self.tabs.setCurrentIndex(tab)

    def _save_window_state(self):
        state = {
            "geometry": bytes(self.saveGeometry().toHex()).decode("ascii"),
            "tab": self.tabs.currentIndex(),
            "stream": self.selected_id,
        }
        try:
            with open(self._window_state_path, "w", encoding="utf-8") as f:
                json.dump(state, f)
        except OSError:
            pass  # cosmetic: next launch just opens at the default size

    # --- Session ---

    def _reset_session(self):
        # Each engine logs a session summary before clearing
        for rt in self.runtimes.values():
            rt.control.sig_reset.emit()
        self.tab_log.append("Session stats reset")

    # --- Quit ---

    def _quit(self):
        if not self._confirm_unapplied():
            return
        self._shutdown()
        QApplication.quit()

    def _confirm_unapplied(self) -> bool:
        """Ask about unapplied Settings edits. False means don't quit."""
        if getattr(self, "_quit_confirmed", False) or not self.tab_settings.has_unapplied_changes():
            return True
        if not self.isVisible():
            self._show_from_tray()
        self.tabs.setCurrentWidget(self.tab_settings)
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setIcon(QMessageBox.Icon.Question)
        box.setText("Some settings changes haven't been applied.")
        box.setInformativeText("Apply them before quitting?")
        apply_btn = box.addButton("Apply and Quit", QMessageBox.ButtonRole.AcceptRole)
        discard_btn = box.addButton("Quit Without Applying", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(apply_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is apply_btn:
            self.tab_settings._apply(emit=False)
            self._report_save_error()
        elif clicked is not discard_btn:
            return False
        self._quit_confirmed = True
        return True

    def _shutdown(self):
        # Reached twice on Exit (from _quit, then closeEvent as the app quits)
        if getattr(self, "_shut_down", False):
            return
        self._shut_down = True
        self._save_window_state()
        self.tab_log.append("Shutting down...")
        self._hotkey.unregister()
        self.overlay.stop()
        # Stop the data sources, then the engine thread (lets any in-flight
        # OBS request finish), then it is safe to touch the engines directly.
        for rt in self.runtimes.values():
            rt.poller.stop()
        self.engine_thread.quit()
        self.engine_thread.wait(6000)
        for rt in self.runtimes.values():
            rt.engine.log_entry.disconnect()  # engine thread stopped; log directly below
            self.tab_log.append(rt.engine.log_summary())
            rt.engine.stop_logging()
        self.obs.stop()
        if self._tray:
            self._tray.hide()

    def _show_about(self):
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<h3>{APP_NAME}</h3>"
            "<p>Real-time stream bitrate monitor with OBS scene protection.</p>"
            "<p>Monitors one or more streams on your ingest server (Oryx SRS, MediaMTX, "
            "or a custom endpoint) and automatically switches OBS scenes "
            "or toggles source visibility when a stream drops or struggles.</p>"
            "<p><b>Features:</b></p>"
            "<ul>"
            "<li>Several streams at once, each with its own thresholds and actions</li>"
            "<li>Real-time bitrate graph with rolling average</li>"
            "<li>Per-state scene switch <i>or</i> source visibility toggle, with per-scene targets</li>"
            "<li>Grace period, recovery delay, and cooldown timers</li>"
            "<li>Oryx/SRS, MediaMTX, SRT Live Server, BELABOX cloud, nginx-rtmp,<br>"
            "Node-Media-Server, Nimble Streamer and RIST, with server templates</li>"
            "<li>SRT/RIST packet loss and round-trip time limits</li>"
            "<li>Backup feeds and an only-while-streaming option</li>"
            "<li>Rehearse buttons to test your setup before going live</li>"
            "<li>Browser-source overlay, OBS custom events, recording chapters</li>"
            "<li>Audio alerts and Discord / Slack / custom webhooks</li>"
            "<li>System-wide hotkey to turn auto-switch on and off</li>"
            "<li>Presets, CSV logging and session summaries</li>"
            "<li>Start with Windows, update notices, system tray</li>"
            "</ul>"
            f"<p>Version {APP_VERSION}</p>",
        )
