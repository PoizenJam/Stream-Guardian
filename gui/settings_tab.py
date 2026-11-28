"""
Settings tab: all configuration organized in groups.
Includes source visibility mode, audio alerts, webhook templates, hotkey config.
"""
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QGroupBox, QPushButton, QLineEdit, QSpinBox, QDoubleSpinBox,
    QCheckBox, QComboBox, QListWidget, QScrollArea, QKeySequenceEdit,
    QFrame, QFileDialog, QAbstractItemView, QMessageBox, QSlider,
    QStackedWidget, QRadioButton, QButtonGroup, QTextEdit,
    QInputDialog, QTableWidget, QHeaderView, QApplication, QTabWidget, QSizePolicy,
)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer, QUrl
from PyQt6.QtGui import QKeySequence, QDesktopServices

import os
import secrets
from pathlib import Path
from config_manager import APP_NAME, APP_INTERNAL_NAME, DEFAULT_CONFIG, comparable
from ui_logic import suggest_thresholds
from ingest_backends import BACKENDS, FIELDS, NOTES, TEMPLATES
import autostart

# Groups whose settings belong to the stream picked in the Streams selector
STREAM_TAG = " (this stream)"

# Audio file filter
AUDIO_FILTER = "Audio Files (*.wav *.mp3 *.ogg *.flac *.m4a);;All Files (*)"


def _file_picker_row(label_text: str, line_edit: QLineEdit, parent: QWidget) -> QHBoxLayout:
    """Helper: create a row with label, line edit, and browse button."""
    row = QHBoxLayout()
    row.addWidget(QLabel(label_text))
    row.addWidget(line_edit, stretch=1)
    btn = QPushButton("Browse...")

    def _browse():
        path, _ = QFileDialog.getOpenFileName(parent, f"Select {label_text}", "", AUDIO_FILTER)
        if path:
            line_edit.setText(path)

    btn.clicked.connect(_browse)
    row.addWidget(btn)
    play = QPushButton("Play")
    play.setToolTip("Hear this sound at the alert volume")
    play.clicked.connect(lambda: parent.preview_sound(line_edit.text().strip()))
    play.setEnabled(bool(line_edit.text().strip()))
    line_edit.textChanged.connect(lambda t: play.setEnabled(bool(t.strip())))
    row.addWidget(play)
    return row


class ProtectionModeWidget(QWidget):
    """Widget for configuring a single protection state (low bitrate or disconnect).
    Allows choosing between Scene Switch mode and Source Visibility Toggle mode."""

    def __init__(self, state_label: str, state_key: str, parent=None):
        super().__init__(parent)
        self.state_key = state_key  # "low_bitrate" or "disconnect"
        self._build_ui(state_label)

    def _build_ui(self, state_label: str):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # Mode selection
        mode_row = QHBoxLayout()
        self.rb_scene = QRadioButton("Switch Scene")
        self.rb_source = QRadioButton("Toggle Source Visibility")
        self.mode_group = QButtonGroup(self)
        self.mode_group.addButton(self.rb_scene, 0)
        self.mode_group.addButton(self.rb_source, 1)
        self.rb_scene.setChecked(True)
        mode_row.addWidget(QLabel(f"{state_label} Action:"))
        mode_row.addWidget(self.rb_scene)
        mode_row.addWidget(self.rb_source)
        mode_row.addStretch()
        layout.addLayout(mode_row)

        # Stacked widget for the two modes
        self.stack = QStackedWidget()

        # --- Page 0: Scene switch ---
        scene_page = QWidget()
        scene_layout = QHBoxLayout(scene_page)
        scene_layout.setContentsMargins(0, 0, 0, 0)
        scene_layout.addWidget(QLabel("Target Scene:"))
        self.scene_combo = QComboBox()
        self.scene_combo.setEditable(True)
        scene_layout.addWidget(self.scene_combo, stretch=1)
        self.stack.addWidget(scene_page)

        # --- Page 1: Source visibility ---
        source_page = QWidget()
        source_layout = QGridLayout(source_page)
        source_layout.setContentsMargins(0, 0, 0, 0)
        source_layout.setColumnStretch(1, 1)

        source_layout.addWidget(QLabel("Scene:"), 0, 0)
        self.source_scene_combo = QComboBox()
        self.source_scene_combo.setEditable(True)
        source_layout.addWidget(self.source_scene_combo, 0, 1)

        self.btn_fetch_sources = QPushButton("Fetch Sources")
        source_layout.addWidget(self.btn_fetch_sources, 0, 2)

        source_layout.addWidget(QLabel("Source:"), 1, 0)
        self.source_name_combo = QComboBox()
        self.source_name_combo.setEditable(True)
        source_layout.addWidget(self.source_name_combo, 1, 1, 1, 2)

        source_layout.addWidget(QLabel("Action:"), 2, 0)
        self.action_combo = QComboBox()
        self.action_combo.addItems(["hide", "show"])
        source_layout.addWidget(self.action_combo, 2, 1, 1, 2)

        self.stack.addWidget(source_page)

        layout.addWidget(self.stack)

        # Connect mode switch
        self.rb_scene.toggled.connect(lambda checked: self._show_page(0 if checked else 1))
        self._show_page(0)

    def _show_page(self, index: int):
        """QStackedWidget sizes itself to its largest page; ignoring the hidden
        page's size stops the one-line Scene page reserving the space of the
        four-row Source page."""
        for i in range(self.stack.count()):
            if i == index:
                self.stack.widget(i).setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            else:
                self.stack.widget(i).setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.stack.setCurrentIndex(index)
        self.stack.adjustSize()

    def update_scene_combos(self, scenes: list):
        for combo in [self.scene_combo, self.source_scene_combo]:
            current = combo.currentText()
            combo.clear()
            combo.addItems(scenes)
            # Keep an empty choice empty: otherwise the first OBS scene would
            # quietly become the target on the next Apply
            combo.setCurrentText(current)

    def update_source_combo(self, sources: list):
        current = self.source_name_combo.currentText()
        self.source_name_combo.clear()
        self.source_name_combo.addItems(sources)
        if current:
            self.source_name_combo.setCurrentText(current)


class SettingsTab(QWidget):
    settings_changed = pyqtSignal()
    request_sources = pyqtSignal(str, str)  # scene_name, state_key (for routing response)
    # Emitted from the webhook test thread; delivered on the GUI thread
    _webhook_test_result = pyqtSignal(bool, str)
    request_setup_check = pyqtSignal()
    request_play = pyqtSignal(str, int)  # file, volume 0-100

    def __init__(self, config_manager, parent=None):
        """config_manager: the ConfigManager. Per-stream fields read and write
        self.view, the StreamConfig of the stream picked at the top."""
        super().__init__(parent)
        self.cfg = config_manager
        self.view = self.cfg.stream_view(self.cfg.streams()[0]["id"])
        # Edits to another stream were kept in config when switching streams
        # but not applied yet, so they count as unapplied too
        self._carried_edits = False
        self._build_ui()
        self._refresh_stream_combo()
        self._load_from_config()
        self._webhook_test_result.connect(self._show_webhook_test_result)
        # Dirty check: cheap (a form-to-dict pass), so a timer beats wiring
        # every widget's change signal. Runs only while the tab is visible.
        self._dirty_timer = QTimer(self)
        self._dirty_timer.setInterval(500)
        self._dirty_timer.timeout.connect(self._update_dirty)
        # Once a change is announced, everything in config is in effect
        self.settings_changed.connect(self._on_announced)

    def _build_ui(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        container = QWidget()
        main_layout = QVBoxLayout(container)
        main_layout.setSpacing(16)

        # === Streams ===
        streams_group = QGroupBox("Streams")
        sg = QVBoxLayout()
        row = QHBoxLayout()
        row.addWidget(QLabel("Editing stream:"))
        self.stream_combo = QComboBox()
        self.stream_combo.setMinimumWidth(180)
        self.stream_combo.currentIndexChanged.connect(self._on_stream_combo)
        row.addWidget(self.stream_combo, stretch=1)
        for text, slot, tip in (
            ("Add...", self._add_stream, "Add another stream to monitor (starts as a copy of this one)"),
            ("Rename...", self._rename_stream, "Rename this stream"),
            ("Remove", self._remove_stream, "Stop monitoring this stream"),
        ):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            row.addWidget(b)
        self.btn_remove_stream = b
        sg.addLayout(row)
        note = QLabel(
            "Groups marked \"(this stream)\" (on the Stream, Protection and Alerts tabs) belong to "
            "the stream picked here; everything else is shared. Switching streams keeps your edits; "
            "click Apply Settings to put them into effect."
        )
        note.setProperty("dim", True)
        note.setWordWrap(True)
        sg.addWidget(note)
        streams_group.setLayout(sg)
        main_layout.addWidget(streams_group)

        # === Ingest Server Connection ===
        srs_group = QGroupBox("Ingest Server API Connection" + STREAM_TAG)
        srs_layout = QGridLayout()

        # -- Template and backend at the top --
        self.srs_template = QComboBox()
        self.srs_template.addItem("Fill in for a server type...", None)
        for name, values in TEMPLATES:
            self.srs_template.addItem(name, values)
        self.srs_template.setToolTip(
            "Fills in the backend and the usual address for that server.\n"
            "Check the address and stream name afterwards, then Apply."
        )
        self.srs_template.activated.connect(self._apply_template)
        srs_layout.addWidget(QLabel("Template:"), 0, 0)
        srs_layout.addWidget(self.srs_template, 0, 1)

        self.srs_backend = QComboBox()
        for backend_id, label in BACKENDS:
            self.srs_backend.addItem(label, backend_id)
        self.srs_backend.setToolTip("Which kind of server receives this stream")
        self.srs_backend.currentIndexChanged.connect(
            lambda _i: self._on_backend_changed(self.srs_backend.currentData()))
        srs_layout.addWidget(QLabel("Backend:"), 1, 0)
        srs_layout.addWidget(self.srs_backend, 1, 1)

        self.srs_note = QLabel()
        self.srs_note.setProperty("dim", True)
        self.srs_note.setWordWrap(True)
        srs_layout.addWidget(self.srs_note, 2, 0, 1, 2)

        self.srs_stats_url = QLineEdit()
        self.srs_stats_url.setPlaceholderText("e.g. http://localhost:8181/stats")
        self.srs_stats_url.setToolTip(
            "The full address of the server's stats page, as you'd open it in a browser.\n"
            "Treated like a password in exported presets and diagnostics, because\n"
            "a BELABOX cloud stats URL contains your stream key."
        )
        self.srs_receiver_id = QLineEdit()
        self.srs_receiver_id.setPlaceholderText("e.g. 0.0.0.0:1234")
        self.srs_receiver_id.setToolTip("Nimble's SRT receiver: its listener address and port")
        self.srs_multipath = QCheckBox("Bonded (multipath) input")
        self.srs_multipath.setToolTip(
            "For bonded RIST inputs: uses the combined payload bitrate and weights\n"
            "round-trip time by each path's traffic, so a weak path carrying little\n"
            "traffic doesn't count as a problem."
        )

        self.srs_host = QLineEdit()
        self.srs_host.setPlaceholderText("e.g. mainframe  or  192.168.1.50")
        self.srs_host.setToolTip(
            "Hostname or IP of your ingest server.\n"
            "Just the hostname, with no protocol prefix (no http://).\n\n"
            "Examples:\n"
            "  mainframe\n"
            "  192.168.1.50\n"
            "  srs.example.com"
        )

        self.srs_port = QSpinBox()
        self.srs_port.setRange(1, 65535)
        self.srs_port.setToolTip(
            "HTTP API port.\n\n"
            "Common values:\n"
            "  2022: Oryx default\n"
            "  1985: SRS standalone\n"
            "  9997: MediaMTX default API port"
        )

        self.srs_ssl = QCheckBox("Use HTTPS")
        self.srs_ssl.setToolTip("Check if your API uses HTTPS instead of HTTP")

        self.srs_api_path = QLineEdit()
        self.srs_api_path.setPlaceholderText("/api/v1/streams/")
        self.srs_api_path.setToolTip(
            "API endpoint path for stream statistics.\n"
            "Default for Oryx: /api/v1/streams/\n"
            "MediaMTX uses /v3/paths/list (set automatically).\n\n"
            "For generic mode, set your custom path here."
        )

        self.srs_token = QLineEdit()
        self.srs_token.setPlaceholderText("optional")
        self.srs_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.srs_token.setToolTip(
            "Credentials for the stats API, if it needs any.\n\n"
            "Oryx: the API Secret from its dashboard (System > API Secret).\n"
            "irl-srt-server: the API key from sls.conf.\n"
            "MediaMTX, Node-Media-Server: user:password for a protected API.\n"
            "A value without a colon is sent as a bearer token.\n"
            "Leave empty when the API is open."
        )

        self.srs_app = QLineEdit()
        self.srs_app.setPlaceholderText("e.g. live")
        self.srs_app.setToolTip(
            "The application part of the publish URL:\n"
            "  rtmp://server/live/streamkey  ->  application 'live'\n"
            "(Oryx, nginx-rtmp, Node-Media-Server, Nimble)"
        )

        self.srs_stream = QLineEdit()
        self.srs_stream.setPlaceholderText("e.g. MyStream  (empty = any stream)")
        self.srs_stream.setToolTip(
            "Which stream to watch:\n"
            "  Oryx: the stream name; MediaMTX: the path name\n"
            "  SRT Live Server, BELABOX: the stream ID (e.g. publish/live/feed1)\n"
            "  nginx-rtmp, Node-Media-Server, Nimble: the stream key\n\n"
            "Oryx, MediaMTX and SRT Live Server: empty watches the first live stream."
        )

        self.srs_poll = QSpinBox()
        self.srs_poll.setRange(100, 30000)
        self.srs_poll.setSuffix(" ms")
        self.srs_poll.setSingleStep(100)
        self.srs_poll.setToolTip(
            "How often to poll the API for bitrate data.\n"
            "Lower = more responsive but more API calls.\n\n"
            "Recommended: 1000 ms (1 second)"
        )

        self.srs_raw_bitrate = QCheckBox("Use raw bitrate (instant estimate from recv_bytes)")
        self.srs_raw_bitrate.setToolTip(
            "Raw mode: computes instantaneous bitrate from byte-count deltas\n"
            "between polls. Updates every poll interval with real-time values.\n\n"
            "When OFF (Oryx only): reads recv_30s from SRS, a 30-second\n"
            "rolling average computed server-side.\n\n"
            "MediaMTX always uses raw mode."
        )

        self.srs_raw_window = QSpinBox()
        self.srs_raw_window.setRange(1, 30)
        self.srs_raw_window.setToolTip(
            "Number of poll samples to average when computing raw bitrate.\n"
            "Higher = smoother but slower to respond.\n"
            "Lower = more jittery but truly instant.\n\n"
            "At 1000ms poll interval:\n"
            "  3 = average over ~3 seconds\n"
            "  10 = average over ~10 seconds"
        )

        # Generic-only: JSON key path
        self.srs_generic_key = QLineEdit()
        self.srs_generic_key.setPlaceholderText("e.g. stream.bitrate_kbps")
        self.srs_generic_key.setToolTip(
            "Dot-separated path to the bitrate value in the JSON response.\n\n"
            "Examples:\n"
            "  bitrate_kbps\n"
            "  data.stream.bitrate\n"
            "  streams.0.kbps\n\n"
            "The value at this path should be a number in kbps."
        )

        # Labels we'll need references to for show/hide
        self._srs_labels = {}

        row = 3  # rows 0-2 are template, backend and note
        self._srs_fields = {}
        for label_text, widget, key in [
            ("Host:", self.srs_host, "host"),
            ("API Port:", self.srs_port, "port"),
            ("", self.srs_ssl, "ssl"),
            ("API Path:", self.srs_api_path, "api_path"),
            ("Stats URL:", self.srs_stats_url, "stats_url"),
            ("API Token:", self.srs_token, "token"),
            ("Stream App:", self.srs_app, "app"),
            ("Stream Name:", self.srs_stream, "stream"),
            ("SRT Receiver:", self.srs_receiver_id, "receiver_id"),
            ("", self.srs_multipath, "multipath"),
            ("Poll Interval:", self.srs_poll, "poll"),
            ("", self.srs_raw_bitrate, "raw"),
            ("Raw Avg Window:", self.srs_raw_window, "raw_window"),
            ("Bitrate JSON Key:", self.srs_generic_key, "generic_key"),
        ]:
            lbl = QLabel(label_text)
            lbl.setToolTip(widget.toolTip())
            srs_layout.addWidget(lbl, row, 0)
            self._srs_labels[key] = lbl
            self._srs_fields[key] = widget
            srs_layout.addWidget(widget, row, 1)
            row += 1

        srs_group.setLayout(srs_layout)
        main_layout.addWidget(srs_group)

        # === OBS Connection ===
        obs_group = QGroupBox("OBS WebSocket Connection")
        obs_layout = QGridLayout()

        self.obs_host = QLineEdit()
        self.obs_host.setPlaceholderText("e.g. localhost")
        self.obs_host.setToolTip(
            "Hostname/IP where OBS Studio is running.\n"
            "Usually 'localhost' if OBS is on the same machine."
        )
        self.obs_port = QSpinBox()
        self.obs_port.setRange(1, 65535)
        self.obs_port.setToolTip(
            "OBS WebSocket server port.\n"
            "Default: 4455 (OBS 28+ built-in WebSocket)\n\n"
            "Check: OBS > Tools > WebSocket Server Settings"
        )
        self.obs_password = QLineEdit()
        self.obs_password.setPlaceholderText("Leave empty if no password set in OBS")
        self.obs_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.obs_password.setToolTip(
            "WebSocket authentication password.\n"
            "Set in OBS > Tools > WebSocket Server Settings.\n"
            "Leave empty if authentication is disabled."
        )
        self.obs_reconnect = QSpinBox()
        self.obs_reconnect.setRange(1, 300)
        self.obs_reconnect.setSuffix(" s")
        self.obs_reconnect.setToolTip("How often to retry connecting if OBS is not reachable")

        for i, (label, widget) in enumerate([
            ("Host:", self.obs_host),
            ("Port:", self.obs_port),
            ("Password:", self.obs_password),
            ("Reconnect Interval:", self.obs_reconnect),
        ]):
            obs_layout.addWidget(QLabel(label), i, 0)
            obs_layout.addWidget(widget, i, 1)

        obs_group.setLayout(obs_layout)
        main_layout.addWidget(obs_group)

        # === Thresholds ===
        thresh_group = QGroupBox("Bitrate Thresholds" + STREAM_TAG)
        thresh_layout = QGridLayout()

        self.thresh_low = QSpinBox()
        self.thresh_low.setRange(0, 100000)
        self.thresh_low.setSuffix(" kbps")
        self.thresh_low.setSingleStep(100)

        self.thresh_disc = QSpinBox()
        self.thresh_disc.setRange(0, 100000)
        self.thresh_disc.setSuffix(" kbps")
        self.thresh_disc.setSingleStep(50)

        self.thresh_window = QSpinBox()
        self.thresh_window.setRange(1, 120)
        self.thresh_window.setSuffix(" s")

        self.thresh_grace = QSpinBox()
        self.thresh_grace.setRange(0, 60)
        self.thresh_grace.setSuffix(" s")
        self.thresh_grace.setToolTip("Wait this long below threshold before triggering a switch")

        self.thresh_recovery = QSpinBox()
        self.thresh_recovery.setRange(0, 120)
        self.thresh_recovery.setSuffix(" s")
        self.thresh_recovery.setToolTip("Require stable bitrate for this long before switching back")

        self.thresh_cooldown = QSpinBox()
        self.thresh_cooldown.setRange(0, 300)
        self.thresh_cooldown.setSuffix(" s")
        self.thresh_cooldown.setToolTip("Minimum time between scene switches")

        for i, (label, widget, tip) in enumerate([
            ("Low Bitrate Threshold:", self.thresh_low,
             "Switch to low-bitrate scene when average falls below this"),
            ("Disconnect Threshold:", self.thresh_disc,
             "Switch to disconnect scene when average falls below this"),
            ("Averaging Window:", self.thresh_window,
             "Compute average over this rolling window"),
            ("Grace Period:", self.thresh_grace,
             "Seconds below threshold before triggering"),
            ("Recovery Delay:", self.thresh_recovery,
             "Seconds of stable bitrate before switching back"),
            ("Cooldown:", self.thresh_cooldown,
             "Minimum seconds between any two auto-switches"),
        ]):
            lbl = QLabel(label)
            lbl.setToolTip(tip)
            widget.setToolTip(tip)
            thresh_layout.addWidget(lbl, i, 0)
            thresh_layout.addWidget(widget, i, 1)

        # Live numbers from this stream to pick thresholds against
        helper = QHBoxLayout()
        self.lbl_live = QLabel("Live: no data from this stream yet")
        self.lbl_live.setProperty("dim", True)
        self.lbl_live.setWordWrap(True)
        self.btn_suggest = QPushButton("Suggest")
        self.btn_suggest.setEnabled(False)
        self.btn_suggest.setToolTip("Needs at least a minute of this stream running normally")
        self.btn_suggest.clicked.connect(self._suggest_thresholds)
        helper.addWidget(self.lbl_live, stretch=1)
        helper.addWidget(self.btn_suggest)
        thresh_layout.addLayout(helper, 6, 0, 1, 2)
        self._suggestion = None

        thresh_group.setLayout(thresh_layout)
        main_layout.addWidget(thresh_group)

        # === False Positive Mitigation ===
        # Adaptive encoders (Moblin SRT, x264 capped CRF, etc.) legitimately
        # drop their bitrate on dark or static scenes, and that's not a network
        # problem. These options help Stream Guardian tell the difference.
        fp_group = QGroupBox("False Positive Mitigation (Adaptive Bitrate)" + STREAM_TAG)
        fp_layout = QGridLayout()

        self.fp_trust_offline = QCheckBox(
            "Only treat the stream as disconnected when the ingest server reports it offline"
        )
        self.fp_trust_offline.setToolTip(
            "RECOMMENDED. When enabled, the disconnect state is driven by\n"
            "the ingest server's own stream-online signal (Oryx, MediaMTX,\n"
            "and generic backends all report this) instead of the bitrate\n"
            "threshold. This prevents an adaptive encoder briefly dipping\n"
            "below the disconnect threshold on a static scene from being\n"
            "treated as a real disconnect.\n\n"
            "Disable to fall back to the legacy bitrate-only behaviour."
        )

        self.fp_wait_first = QCheckBox("Wait for the stream to go live before protecting it")
        self.fp_wait_first.setToolTip(
            "RECOMMENDED. Until the ingest server first reports this stream live,\n"
            "it shows as \"Waiting for stream\": OBS isn't switched, no alerts are\n"
            "sent and no drop is counted. So Stream Guardian can run before the\n"
            "show without sending OBS to your BRB scene.\n\n"
            "Once the stream has been live, a drop is protected as usual.\n"
            "Rehearsals work while waiting."
        )

        self.fp_floor = QSpinBox()
        self.fp_floor.setRange(0, 100000)
        self.fp_floor.setSuffix(" kbps")
        self.fp_floor.setSingleStep(50)
        self.fp_floor.setToolTip(
            "Adaptive bitrate floor. If the average bitrate is at or above\n"
            "this value AND the stream is stable (see Stability CV below),\n"
            "the LOW BITRATE trigger is suppressed.\n\n"
            "Set this to your encoder's expected static-scene minimum.\n"
            "For a 3000 kbps target with adaptive bitrate, 500 to 800 kbps\n"
            "is typical. Set to 0 to disable this check entirely."
        )

        self.fp_cv = QDoubleSpinBox()
        self.fp_cv.setRange(0.0, 2.0)
        self.fp_cv.setSingleStep(0.05)
        self.fp_cv.setDecimals(2)
        self.fp_cv.setToolTip(
            "Stability threshold expressed as coefficient of variation\n"
            "(standard deviation / mean) over the averaging window.\n\n"
            "A real network problem produces erratic bitrate (high CV).\n"
            "An encoder coasting on a static scene produces a smooth low\n"
            "plateau (low CV). Below this value, the stream is considered\n"
            "stable and the adaptive-floor suppression applies.\n\n"
            "0.25 is a sensible default. Lower = stricter (suppress only\n"
            "very smooth streams). Higher = more lenient."
        )

        fp_layout.addWidget(self.fp_trust_offline, 0, 0, 1, 2)
        fp_layout.addWidget(self.fp_wait_first, 1, 0, 1, 2)
        fp_layout.addWidget(QLabel("Adaptive Bitrate Floor:"), 2, 0)
        fp_layout.addWidget(self.fp_floor, 2, 1)
        fp_layout.addWidget(QLabel("Stability CV Threshold:"), 3, 0)
        fp_layout.addWidget(self.fp_cv, 3, 1)

        fp_help = QLabel(
            "Tip: With Moblin or any SRT/RIST adaptive source, leave\n"
            "\"trust ingest offline\" enabled and set the floor a few hundred\n"
            "kbps below your normal minimum. Keep the bitrate \"Disconnect\n"
            "Threshold\" above as a fallback for backends that don't reliably\n"
            "report offline status."
        )
        fp_help.setProperty("dim", True)
        fp_help.setWordWrap(True)
        fp_layout.addWidget(fp_help, 4, 0, 1, 2)

        fp_group.setLayout(fp_layout)
        main_layout.addWidget(fp_group)

        # === SRT Link Quality (MediaMTX) ===
        link_group = QGroupBox("SRT / RIST Link Quality" + STREAM_TAG)
        link_layout = QGridLayout()

        self.link_enabled = QCheckBox("Read link stats (packet loss, round-trip time)")
        self.link_enabled.setToolTip(
            "Reads the publisher's link stats where the server reports them and\n"
            "shows them on the dashboard: MediaMTX (SRT publishers), Nimble and\n"
            "RIST give packet loss and round-trip time; SRT Live Server and\n"
            "BELABOX give round-trip time only."
        )
        self.link_max_loss = QDoubleSpinBox()
        self.link_max_loss.setRange(0.0, 100.0)
        self.link_max_loss.setSingleStep(0.5)
        self.link_max_loss.setDecimals(1)
        self.link_max_loss.setSuffix(" %")
        self.link_max_loss.setSpecialValueText("Off")
        self.link_max_loss.setToolTip(
            "Enter low-bitrate protection when packet loss over the averaging\n"
            "window goes above this. Loss here counts packets SRT had to\n"
            "re-request, so it rises before the picture actually breaks up.\n"
            "0 = off. Watch the dashboard on a good day to pick a value."
        )
        self.link_max_rtt = QSpinBox()
        self.link_max_rtt.setRange(0, 10000)
        self.link_max_rtt.setSingleStep(50)
        self.link_max_rtt.setSuffix(" ms")
        self.link_max_rtt.setSpecialValueText("Off")
        self.link_max_rtt.setToolTip(
            "Enter low-bitrate protection when the smoothed round-trip time\n"
            "goes above this. Keep it well under your SRT latency setting.\n"
            "0 = off."
        )
        self.link_rtt_disc = QSpinBox()
        self.link_rtt_disc.setRange(0, 30000)
        self.link_rtt_disc.setSingleStep(250)
        self.link_rtt_disc.setSuffix(" ms")
        self.link_rtt_disc.setSpecialValueText("Off")
        self.link_rtt_disc.setToolTip(
            "Treat the stream as disconnected when the round-trip time goes above\n"
            "this: a link that slow isn't delivering usable video even if some\n"
            "bytes still arrive. Set it above Max Round-Trip Time. 0 = off."
        )
        link_layout.addWidget(self.link_enabled, 0, 0, 1, 2)
        link_layout.addWidget(QLabel("Max Packet Loss:"), 1, 0)
        link_layout.addWidget(self.link_max_loss, 1, 1)
        link_layout.addWidget(QLabel("Max Round-Trip Time:"), 2, 0)
        link_layout.addWidget(self.link_max_rtt, 2, 1)
        link_layout.addWidget(QLabel("Disconnected Above:"), 3, 0)
        link_layout.addWidget(self.link_rtt_disc, 3, 1)
        link_help = QLabel(
            "Max Packet Loss and Max Round-Trip Time trigger low-bitrate protection; Disconnected "
            "Above triggers disconnect protection. All use the same grace period, recovery delay "
            "and cooldown as the bitrate thresholds."
        )
        link_help.setProperty("dim", True)
        link_help.setWordWrap(True)
        link_layout.addWidget(link_help, 4, 0, 1, 2)
        link_group.setLayout(link_layout)
        main_layout.addWidget(link_group)

        # === Protection Actions (Low Bitrate) ===
        low_group = QGroupBox("Low Bitrate Protection" + STREAM_TAG)
        low_layout = QVBoxLayout()
        self.protection_low = ProtectionModeWidget("Low Bitrate", "low_bitrate")
        self.protection_low.btn_fetch_sources.clicked.connect(
            lambda: self._fetch_sources_for("low_bitrate")
        )
        low_layout.addWidget(self.protection_low)
        low_group.setLayout(low_layout)
        main_layout.addWidget(low_group)

        # === Protection Actions (Disconnect) ===
        disc_group = QGroupBox("Disconnect Protection" + STREAM_TAG)
        disc_layout = QVBoxLayout()
        self.protection_disc = ProtectionModeWidget("Disconnect", "disconnect")
        self.protection_disc.btn_fetch_sources.clicked.connect(
            lambda: self._fetch_sources_for("disconnect")
        )
        disc_layout.addWidget(self.protection_disc)
        disc_group.setLayout(disc_layout)
        main_layout.addWidget(disc_group)

        # === Per-scene targets ===
        ov_group = QGroupBox("Per-Scene Targets" + STREAM_TAG)
        ov_layout = QVBoxLayout()
        ov_help = QLabel(
            "Use a different protection scene depending on the scene you're on. When the stream "
            "drops while you're on a scene in the first column, Stream Guardian switches to that "
            "row's scene instead of the normal Low Bitrate / Disconnect target. Leave a target "
            "blank to use the normal one. Only applies to the \"Switch Scene\" action."
        )
        ov_help.setProperty("dim", True)
        ov_help.setWordWrap(True)
        ov_layout.addWidget(ov_help)
        self._scene_names = []  # from OBS, for the scene pickers in this table
        self.overrides_table = QTableWidget(0, 3)
        self.overrides_table.setHorizontalHeaderLabels(["When on scene", "Low bitrate scene", "Disconnect scene"])
        self.overrides_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.overrides_table.verticalHeader().setVisible(False)
        self.overrides_table.setMaximumHeight(140)
        ov_layout.addWidget(self.overrides_table)
        ov_btns = QHBoxLayout()
        btn_ov_add = QPushButton("Add Row")
        btn_ov_add.clicked.connect(lambda: self._add_override_row({}))
        btn_ov_rem = QPushButton("Remove Selected")
        btn_ov_rem.clicked.connect(self._remove_override_rows)
        ov_btns.addStretch()
        ov_btns.addWidget(btn_ov_add)
        ov_btns.addWidget(btn_ov_rem)
        ov_layout.addLayout(ov_btns)
        ov_group.setLayout(ov_layout)
        main_layout.addWidget(ov_group)

        # === Backup feed ===
        backup_group = QGroupBox("Backup Feed" + STREAM_TAG)
        bl = QGridLayout()
        self.backup_stream = QComboBox()
        self.backup_stream.setToolTip(
            "Another stream that can stand in for this one, for example a second\n"
            "encoder or a different connection carrying the same camera."
        )
        self.backup_scene = QComboBox()
        self.backup_scene.setEditable(True)
        self.backup_scene.setToolTip("The OBS scene that shows the backup feed")
        self.backup_on_low = QCheckBox("Also switch to the backup on low bitrate")
        self.backup_on_low.setToolTip(
            "Off: the backup is used only when this stream is disconnected; low\n"
            "bitrate runs the normal Low Bitrate action. On: low bitrate uses the\n"
            "backup too, while the backup is healthy."
        )
        self.lbl_backup_role = QLabel()
        self.lbl_backup_role.setWordWrap(True)
        self.lbl_backup_role.setStyleSheet("color: #e0a030;")
        backup_help = QLabel(
            "While this stream is down and the backup is live and healthy, OBS shows the backup "
            "scene instead of the Disconnect action. If the backup drops too, the normal action "
            "takes over. The backup stream only monitors: it switches nothing and sends no "
            "alerts of its own."
        )
        backup_help.setProperty("dim", True)
        backup_help.setWordWrap(True)
        bl.addWidget(QLabel("Backup stream:"), 0, 0)
        bl.addWidget(self.backup_stream, 0, 1)
        bl.addWidget(QLabel("Backup scene:"), 1, 0)
        bl.addWidget(self.backup_scene, 1, 1)
        bl.addWidget(self.backup_on_low, 2, 0, 1, 2)
        bl.addWidget(self.lbl_backup_role, 3, 0, 1, 2)
        bl.addWidget(backup_help, 4, 0, 1, 2)
        bl.setColumnStretch(1, 1)
        backup_group.setLayout(bl)
        main_layout.addWidget(backup_group)

        # === When to protect ===
        when_group = QGroupBox("When to Protect")
        wl2 = QVBoxLayout()
        self.only_while_streaming = QCheckBox("Only while OBS is streaming")
        self.only_while_streaming.setToolTip(
            "Before you start streaming and after you stop, Stream Guardian\n"
            "switches nothing and shows streams as \"Paused\". Stopping the stream\n"
            "during an outage puts your scene back. Rehearsals still work."
        )
        wl2.addWidget(self.only_while_streaming)
        when_group.setLayout(wl2)
        main_layout.addWidget(when_group)

        # === Transitions ===
        trans_group = QGroupBox("OBS Transitions")
        trans_layout = QGridLayout()

        self.scene_use_transition = QCheckBox("Use custom transition for auto-switches")
        self.scene_transition = QComboBox()
        self.scene_transition.setEditable(True)
        self.scene_transition_dur = QSpinBox()
        self.scene_transition_dur.setRange(0, 10000)
        self.scene_transition_dur.setSuffix(" ms")
        self.scene_transition_dur.setSingleStep(50)

        trans_layout.addWidget(self.scene_use_transition, 0, 0, 1, 2)
        trans_layout.addWidget(QLabel("Transition:"), 1, 0)
        trans_layout.addWidget(self.scene_transition, 1, 1)
        trans_layout.addWidget(QLabel("Duration:"), 2, 0)
        trans_layout.addWidget(self.scene_transition_dur, 2, 1)

        trans_group.setLayout(trans_layout)
        main_layout.addWidget(trans_group)

        # === Scene Whitelist ===
        wl_group = QGroupBox("Scene Whitelist (no auto-switching on these scenes)")
        wl_layout = QVBoxLayout()

        self.whitelist = QListWidget()
        self.whitelist.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.whitelist.setMaximumHeight(120)

        wl_btn_row = QHBoxLayout()
        self.wl_scene_combo = QComboBox()
        self.wl_scene_combo.setEditable(True)
        btn_add_wl = QPushButton("Add")
        btn_add_wl.clicked.connect(self._add_whitelist)
        btn_rem_wl = QPushButton("Remove Selected")
        btn_rem_wl.clicked.connect(self._remove_whitelist)

        wl_btn_row.addWidget(self.wl_scene_combo, stretch=1)
        wl_btn_row.addWidget(btn_add_wl)
        wl_btn_row.addWidget(btn_rem_wl)

        wl_layout.addWidget(self.whitelist)
        wl_layout.addLayout(wl_btn_row)
        wl_group.setLayout(wl_layout)
        main_layout.addWidget(wl_group)

        # === Override Hotkey ===
        hotkey_group = QGroupBox("Auto-Switch Hotkey")
        hotkey_layout = QGridLayout()
        hotkey_layout.addWidget(QLabel("Toggle hotkey:"), 0, 0)
        self.hotkey_edit = QKeySequenceEdit()
        self.hotkey_edit.setMaximumSequenceLength(1)
        self.hotkey_edit.setClearButtonEnabled(True)
        self.hotkey_edit.setToolTip(
            "Click here, then press the key combination (for example Ctrl+Shift+F12).\n"
            "It turns auto-switch on and off system-wide, including while OBS\n"
            "or a game has focus (Windows). Takes effect when you click Apply Settings.\n"
            "The Log tab says if another app already owns the combination."
        )
        hotkey_layout.addWidget(self.hotkey_edit, 0, 1)
        self.lbl_hotkey_status = QLabel()
        self.lbl_hotkey_status.setWordWrap(True)
        hotkey_layout.addWidget(self.lbl_hotkey_status, 2, 0, 1, 2)
        hotkey_layout.addWidget(QLabel("Remind me when off for:"), 1, 0)
        self.reminder_min = QSpinBox()
        self.reminder_min.setRange(0, 240)
        self.reminder_min.setSuffix(" min")
        self.reminder_min.setSpecialValueText("Never")
        self.reminder_min.setToolTip(
            "Shows a tray notification when auto-switch has been off this long,\n"
            "and again at the same interval until it's back on."
        )
        hotkey_layout.addWidget(self.reminder_min, 1, 1, Qt.AlignmentFlag.AlignLeft)
        hotkey_layout.setColumnStretch(1, 1)
        hotkey_group.setLayout(hotkey_layout)
        main_layout.addWidget(hotkey_group)

        # === Audio Notifications ===
        audio_group = QGroupBox("Audio Alerts")
        audio_layout = QVBoxLayout()

        self.notif_audio = QCheckBox("Enable audio alerts on state changes")
        audio_layout.addWidget(self.notif_audio)

        # Volume slider
        vol_row = QHBoxLayout()
        vol_row.addWidget(QLabel("Volume:"))
        self.audio_volume = QSlider(Qt.Orientation.Horizontal)
        self.audio_volume.setRange(0, 100)
        self.audio_volume.setValue(80)
        self.audio_volume_label = QLabel("80%")
        self.audio_volume.valueChanged.connect(
            lambda v: self.audio_volume_label.setText(f"{v}%")
        )
        vol_row.addWidget(self.audio_volume, stretch=1)
        vol_row.addWidget(self.audio_volume_label)
        audio_layout.addLayout(vol_row)

        # Per-event audio files
        self.audio_low = QLineEdit()
        self.audio_low.setPlaceholderText("No file selected")
        audio_layout.addLayout(
            _file_picker_row("Low Bitrate Sound:", self.audio_low, self)
        )

        self.audio_disc = QLineEdit()
        self.audio_disc.setPlaceholderText("No file selected")
        audio_layout.addLayout(
            _file_picker_row("Disconnect Sound:", self.audio_disc, self)
        )

        self.audio_recovery = QLineEdit()
        self.audio_recovery.setPlaceholderText("No file selected")
        audio_layout.addLayout(
            _file_picker_row("Recovery Sound:", self.audio_recovery, self)
        )

        audio_group.setLayout(audio_layout)
        main_layout.addWidget(audio_group)

        # === Webhook Notifications ===
        webhook_group = QGroupBox("Webhook Notifications")
        webhook_layout = QVBoxLayout()

        self.notif_webhook = QCheckBox("Enable webhook notifications (Discord, Slack, custom)")
        webhook_layout.addWidget(self.notif_webhook)

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel("Webhook URL:"))
        self.notif_webhook_url = QLineEdit()
        self.notif_webhook_url.setPlaceholderText("https://discord.com/api/webhooks/...")
        url_row.addWidget(self.notif_webhook_url, stretch=1)
        webhook_layout.addLayout(url_row)

        webhook_layout.addWidget(QLabel("Message Templates (placeholders: {bitrate}, {stream}):"))

        self.webhook_low_msg = QLineEdit()
        self.webhook_low_msg.setPlaceholderText(DEFAULT_CONFIG["notifications"]["webhook_low_bitrate_msg"])
        wlm_row = QHBoxLayout()
        wlm_row.addWidget(QLabel("Low Bitrate:"))
        wlm_row.addWidget(self.webhook_low_msg, stretch=1)
        webhook_layout.addLayout(wlm_row)

        self.webhook_disc_msg = QLineEdit()
        self.webhook_disc_msg.setPlaceholderText(DEFAULT_CONFIG["notifications"]["webhook_disconnect_msg"])
        wdm_row = QHBoxLayout()
        wdm_row.addWidget(QLabel("Disconnect:"))
        wdm_row.addWidget(self.webhook_disc_msg, stretch=1)
        webhook_layout.addLayout(wdm_row)

        self.webhook_recover_msg = QLineEdit()
        self.webhook_recover_msg.setPlaceholderText(DEFAULT_CONFIG["notifications"]["webhook_recovery_msg"])
        wrm_row = QHBoxLayout()
        wrm_row.addWidget(QLabel("Recovery:"))
        wrm_row.addWidget(self.webhook_recover_msg, stretch=1)
        webhook_layout.addLayout(wrm_row)

        # Flood limit
        lim_row = QHBoxLayout()
        lim_row.addWidget(QLabel("At most"))
        self.webhook_limit = QSpinBox()
        self.webhook_limit.setRange(0, 100)
        self.webhook_limit.setSpecialValueText("unlimited")
        self.webhook_limit.setToolTip(
            "Limits how many webhook messages are sent per 10 minutes (all streams together),\n"
            "so a connection that keeps bouncing doesn't flood your channel. Skipped alerts\n"
            "are counted and mentioned in the next message. 0 = no limit."
        )
        lim_row.addWidget(self.webhook_limit)
        lim_row.addWidget(QLabel("messages per 10 minutes"))
        lim_row.addStretch()
        webhook_layout.addLayout(lim_row)

        # Test button
        btn_test_webhook = QPushButton("Send Test Notification")
        btn_test_webhook.clicked.connect(self._test_webhook)
        webhook_layout.addWidget(btn_test_webhook)

        webhook_group.setLayout(webhook_layout)
        main_layout.addWidget(webhook_group)

        # === Per-stream alert overrides ===
        salert_group = QGroupBox("Alerts for This Stream (optional)" + STREAM_TAG)
        sa = QVBoxLayout()
        sa_help = QLabel(
            "Leave a field blank to use the shared setting above. Useful with several streams, "
            "e.g. a different sound when the side camera drops."
        )
        sa_help.setProperty("dim", True)
        sa_help.setWordWrap(True)
        sa.addWidget(sa_help)
        self.alert_msg = {}
        for key, label in (("low_bitrate", "Low bitrate message:"), ("disconnect", "Disconnect message:"),
                           ("recovery", "Recovery message:")):
            row = QHBoxLayout()
            lbl = QLabel(label)
            lbl.setMinimumWidth(150)
            row.addWidget(lbl)
            edit = QLineEdit()
            edit.setPlaceholderText("(shared message)")
            row.addWidget(edit, stretch=1)
            sa.addLayout(row)
            self.alert_msg[key] = edit
        self.alert_sound = {}
        for key, label in (("low_bitrate", "Low bitrate sound:"), ("disconnect", "Disconnect sound:"),
                           ("recovery", "Recovery sound:")):
            edit = QLineEdit()
            edit.setPlaceholderText("(shared sound)")
            sa.addLayout(_file_picker_row(label, edit, self))
            self.alert_sound[key] = edit
        salert_group.setLayout(sa)
        main_layout.addWidget(salert_group)

        # === Graph Settings ===
        graph_group = QGroupBox("Graph Settings")
        graph_layout = QGridLayout()

        self.graph_history = QSpinBox()
        self.graph_history.setRange(10, 600)
        self.graph_history.setSuffix(" s")
        self.graph_show_avg = QCheckBox("Show average line")
        self.graph_show_thresh = QCheckBox("Show threshold lines")

        graph_layout.addWidget(QLabel("History Window:"), 0, 0)
        graph_layout.addWidget(self.graph_history, 0, 1)
        graph_layout.addWidget(self.graph_show_avg, 1, 0, 1, 2)
        graph_layout.addWidget(self.graph_show_thresh, 2, 0, 1, 2)

        graph_group.setLayout(graph_layout)
        main_layout.addWidget(graph_group)

        # === Logging ===
        log_group = QGroupBox("Bitrate Logging (CSV)")
        log_layout = QVBoxLayout()

        log_desc = QLabel(
            "Record bitrate data to a CSV file (one per stream) for diagnosing connection issues.\n"
            "One row per poll: timestamp, bitrate_kbps, avg_kbps, state, event, packet_loss_pct, "
            "rtt_ms. Session summaries are added as rows too.\n"
            "Can also be switched on and off from the dashboard."
        )
        log_desc.setProperty("dim", True)
        log_desc.setWordWrap(True)
        log_layout.addWidget(log_desc)

        self.log_enabled = QCheckBox("Enable CSV logging")
        log_layout.addWidget(self.log_enabled)

        dir_row = QHBoxLayout()
        dir_row.addWidget(QLabel("Log Directory:"))
        self.log_dir = QLineEdit()
        self.log_dir.setPlaceholderText(f"Default: ~/{APP_INTERNAL_NAME}/logs")
        self.log_dir.setToolTip(
            "Folder where CSV log files are saved. Each stream gets a new\n"
            "file whenever logging starts, for example:\n"
            "  bitrate_Main_20260227_143000.csv"
        )
        btn_browse_log = QPushButton("Browse...")
        btn_browse_log.clicked.connect(self._browse_log_dir)
        btn_open_log = QPushButton("Open Folder")
        btn_open_log.setToolTip("Open the folder the CSV files go to")
        btn_open_log.clicked.connect(self._open_log_dir)
        dir_row.addWidget(self.log_dir, stretch=1)
        dir_row.addWidget(btn_browse_log)
        dir_row.addWidget(btn_open_log)
        log_layout.addLayout(dir_row)

        log_group.setLayout(log_layout)
        main_layout.addWidget(log_group)

        # === GUI Preferences ===
        gui_group = QGroupBox("Appearance")
        gui_layout = QGridLayout()

        self.gui_theme = QComboBox()
        self.gui_theme.addItems(["dark", "light"])
        self.gui_minimize_tray = QCheckBox("Minimize to system tray")
        self.gui_always_top = QCheckBox("Always on top")

        gui_layout.addWidget(QLabel("Theme:"), 0, 0)
        gui_layout.addWidget(self.gui_theme, 0, 1)
        gui_layout.addWidget(self.gui_minimize_tray, 1, 0, 1, 2)
        gui_layout.addWidget(self.gui_always_top, 2, 0, 1, 2)

        gui_group.setLayout(gui_layout)
        main_layout.addWidget(gui_group)

        # === Startup & Updates ===
        start_group = QGroupBox("Startup && Updates")  # "&&": a single & is a Qt shortcut marker
        st = QVBoxLayout()
        self.start_with_windows = QCheckBox("Start with Windows (minimized to the system tray)")
        self.start_with_windows.setToolTip(
            "Adds Stream Guardian to your Windows sign-in startup list (per user, no admin\n"
            "needed). It starts hidden in the tray; click the tray icon to open it."
        )
        if not autostart.supported():
            self.start_with_windows.setEnabled(False)
            self.start_with_windows.setToolTip("Only available on Windows")
        self.start_minimized = QCheckBox("Always start minimized to the system tray")
        self.check_updates = QCheckBox("Check for a new version at launch (notice only, nothing is downloaded)")
        for w in (self.start_with_windows, self.start_minimized, self.check_updates):
            st.addWidget(w)
        start_group.setLayout(st)
        main_layout.addWidget(start_group)

        # === Integrations ===
        integ_group = QGroupBox("Integrations")
        ig = QVBoxLayout()
        self.obs_custom_event = QCheckBox("Send an OBS custom event on every state change")
        self.obs_custom_event.setToolTip(
            "Broadcasts an obs-websocket CustomEvent so tools like Streamer.bot,\n"
            "Advanced Scene Switcher or a browser source can react. Payload:\n"
            '{"source": "StreamGuardian", "event": "state_changed", "stream": ...,\n'
            ' "state": ..., "previous": ..., "test": true/false, "avg_kbps": ...}'
        )
        self.record_chapters = QCheckBox("Add a chapter marker to the OBS recording on each drop and recovery")
        self.record_chapters.setToolTip(
            "Needs OBS 30.2 or newer, recording in Hybrid MP4 format.\n"
            "Only while recording; tests are not marked."
        )
        ig.addWidget(self.obs_custom_event)
        ig.addWidget(self.record_chapters)
        integ_group.setLayout(ig)
        main_layout.addWidget(integ_group)

        # === Overlay ===
        ovl_group = QGroupBox("Local Web Server: Overlay and Remote Control")
        ol = QGridLayout()
        self.overlay_enabled = QCheckBox("Serve a live status overlay")
        self.overlay_port = QSpinBox()
        self.overlay_port.setRange(1024, 65535)
        self.overlay_lan = QCheckBox("Allow other computers on my network (for OBS on another PC)")
        self.overlay_url = QLineEdit()
        self.overlay_url.setReadOnly(True)
        btn_copy = QPushButton("Copy URL")
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(self.overlay_url.text()))
        self.overlay_port.valueChanged.connect(self._update_overlay_url)
        ol.addWidget(self.overlay_enabled, 0, 0, 1, 3)
        ol.addWidget(QLabel("Port:"), 1, 0)
        ol.addWidget(self.overlay_port, 1, 1)
        ol.addWidget(self.overlay_lan, 2, 0, 1, 3)
        ol.addWidget(QLabel("Browser Source URL:"), 3, 0)
        ol.addWidget(self.overlay_url, 3, 1)
        ol.addWidget(btn_copy, 3, 2)
        ovl_help = QLabel(
            "Add a Browser Source in OBS with this URL (width 400, height 80). Options: "
            "?stream=Name picks a stream, &hide_when_normal=1 only shows the badge during "
            "trouble, &show_bitrate=0 hides the kbps, &scale=1.5 resizes it."
        )
        ovl_help.setProperty("dim", True)
        ovl_help.setWordWrap(True)
        ol.addWidget(ovl_help, 4, 0, 1, 3)

        # Remote control API (same server and port)
        self.api_enabled = QCheckBox("Allow remote control (Stream Deck, Streamer.bot, chat bots)")
        self.api_enabled.setToolTip(
            "Lets other programs turn auto-switch on/off and run tests by opening a URL.\n"
            "Every command must include the token below, so a web page you visit can't\n"
            "control Stream Guardian."
        )
        self.api_enabled.toggled.connect(self._on_api_toggled)
        ol.addWidget(self.api_enabled, 5, 0, 1, 3)
        ol.addWidget(QLabel("Token:"), 6, 0)
        self.api_token = QLineEdit()
        self.api_token.setReadOnly(True)
        ol.addWidget(self.api_token, 6, 1)
        btn_new_token = QPushButton("New Token")
        btn_new_token.setToolTip("Make a new token (old URLs stop working)")
        btn_new_token.clicked.connect(self._new_api_token)
        ol.addWidget(btn_new_token, 6, 2)
        self.api_examples = QTextEdit()
        self.api_examples.setReadOnly(True)
        self.api_examples.setMaximumHeight(130)
        self.api_examples.setToolTip("Example URLs; GET or POST both work")
        ol.addWidget(self.api_examples, 7, 0, 1, 3)
        self.api_token.textChanged.connect(self._update_overlay_url)
        ovl_group.setLayout(ol)
        main_layout.addWidget(ovl_group)

        # === Apply / Reset ===
        btn_row = QHBoxLayout()
        btn_apply = QPushButton("Apply Settings")
        btn_apply.setProperty("accent", True)
        btn_apply.clicked.connect(self._apply)
        btn_reset = QPushButton("Reset to Defaults")
        btn_reset.clicked.connect(self._reset_defaults)
        btn_check = QPushButton("Check Setup Against OBS")
        btn_check.setToolTip(
            "Checks that every scene, source and transition in your settings exists in OBS.\n"
            "Click Apply Settings first if you've just changed something."
        )
        btn_check.clicked.connect(self.request_setup_check.emit)

        self.lbl_unapplied = QLabel("Unapplied changes")
        self.lbl_unapplied.setStyleSheet("color: #e0a030; font-weight: bold;")
        self.lbl_unapplied.setVisible(False)
        self.btn_apply = btn_apply

        btn_row.addWidget(btn_check)
        btn_row.addStretch()
        btn_row.addWidget(self.lbl_unapplied)
        btn_row.addWidget(btn_reset)
        btn_row.addWidget(btn_apply)

        # === Sub-tabs ===
        # The groups were built above in one column; move them onto pages.
        # The stream selector sits above the tabs because per-stream groups
        # are on both the Stream and Protection pages; the buttons sit below.
        pages = [
            ("Stream", [srs_group, thresh_group, fp_group, link_group]),
            ("Protection", [low_group, disc_group, ov_group, backup_group, wl_group, when_group]),
            ("OBS", [obs_group, trans_group, integ_group]),
            ("Alerts", [audio_group, webhook_group, salert_group]),
            ("App", [hotkey_group, start_group, ovl_group, log_group, graph_group, gui_group]),
        ]
        self.sub_tabs = QTabWidget()
        self.sub_tabs.setDocumentMode(True)
        for title, groups in pages:
            page = QWidget()
            page_layout = QVBoxLayout(page)
            page_layout.setSpacing(16)
            for g in groups:
                page_layout.addWidget(g)  # re-parents out of the old column
            page_layout.addStretch()
            page_scroll = QScrollArea()
            page_scroll.setWidgetResizable(True)
            page_scroll.setFrameShape(QFrame.Shape.NoFrame)
            page_scroll.setWidget(page)
            self.sub_tabs.addTab(page_scroll, title)
        container.deleteLater()
        scroll.deleteLater()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)
        outer.addWidget(streams_group)
        outer.addWidget(self.sub_tabs, stretch=1)
        outer.addLayout(btn_row)

    def show_page(self, title: str, stream_id: str = ""):
        """Jump to a sub-tab (and stream), e.g. from a dashboard status click."""
        for i in range(self.sub_tabs.count()):
            if self.sub_tabs.tabText(i) == title:
                self.sub_tabs.setCurrentIndex(i)
        idx = self.stream_combo.findData(stream_id) if stream_id else -1
        if idx >= 0:
            self.stream_combo.setCurrentIndex(idx)

    # --- Backend visibility ---

    def _on_backend_changed(self, backend: str):
        """Show the fields this backend uses, labelled its way."""
        spec = FIELDS.get(backend, FIELDS["oryx"])
        for key, widget in self._srs_fields.items():
            shown = key == "poll" or key in spec
            widget.setVisible(shown)
            label = self._srs_labels[key]
            label.setVisible(shown and bool(spec.get(key, label.text())))
            if spec.get(key):
                label.setText(spec[key])
        self.srs_note.setText(NOTES.get(backend, ""))
        self.srs_token.setPlaceholderText(
            "user:password (optional)" if spec.get("token") == "API Login:" else "optional")
        self.srs_stream.setPlaceholderText({
            "oryx": "e.g. MyStream  (empty = any stream)",
            "mediamtx": "e.g. MyStream  (empty = any stream)",
            "sls": "e.g. publish/live/feed1  (empty = first publisher)",
            "belabox": "the stream ID from your BELABOX account",
        }.get(backend, "the stream key (required)"))
        self.srs_stats_url.setPlaceholderText({
            "sls": "e.g. http://localhost:8181/stats",
            "belabox": "the stats URL from your BELABOX account",
            "nginx": "e.g. http://localhost/stat",
            "nms": "e.g. http://localhost:8000/api/streams",
            "nimble": "e.g. http://localhost:8082",
            "rist": "e.g. http://localhost:8681/stats",
        }.get(backend, ""))
        # Sensible port when switching between the host/port backends
        if backend == "mediamtx" and self.srs_port.value() in (2022, 1985):
            self.srs_port.setValue(9997)
        elif backend == "oryx" and self.srs_port.value() == 9997:
            self.srs_port.setValue(2022)

    def _apply_template(self, index: int):
        values = self.srs_template.itemData(index)
        self.srs_template.setCurrentIndex(0)
        if not values:
            return
        widgets = {"host": self.srs_host, "port": self.srs_port, "api_path": self.srs_api_path,
                   "stats_url": self.srs_stats_url, "stream_app": self.srs_app,
                   "stream_name": self.srs_stream, "srt_receiver_id": self.srs_receiver_id,
                   "rist_multipath": self.srs_multipath}
        idx = self.srs_backend.findData(values["backend"])
        if idx >= 0:
            self.srs_backend.setCurrentIndex(idx)
        for key, value in values.items():
            w = widgets.get(key)
            if isinstance(w, QSpinBox):
                w.setValue(int(value))
            elif isinstance(w, QCheckBox):
                w.setChecked(bool(value))
            elif w is not None:
                w.setText(str(value))

    # --- Load / Apply ---

    def _load_from_config(self):
        c = self.view

        idx = self.srs_backend.findData(c.get("srs", "backend"))
        self.srs_backend.setCurrentIndex(max(idx, 0))
        self._on_backend_changed(self.srs_backend.currentData())
        self.srs_stats_url.setText(c.get("srs", "stats_url") or "")
        self.srs_receiver_id.setText(c.get("srs", "srt_receiver_id") or "")
        self.srs_multipath.setChecked(bool(c.get("srs", "rist_multipath")))
        self.srs_host.setText(c.get("srs", "host"))
        self.srs_port.setValue(c.get("srs", "port"))
        self.srs_ssl.setChecked(c.get("srs", "use_ssl"))
        self.srs_api_path.setText(c.get("srs", "api_path"))
        self.srs_token.setText(c.get("srs", "auth_token"))
        self.srs_app.setText(c.get("srs", "stream_app"))
        self.srs_stream.setText(c.get("srs", "stream_name"))
        self.srs_poll.setValue(c.get("srs", "poll_interval_ms"))
        self.srs_raw_bitrate.setChecked(c.get("srs", "use_raw_bitrate"))
        self.srs_raw_window.setValue(c.get("srs", "raw_bitrate_avg_window"))
        self.srs_generic_key.setText(c.get("srs", "generic_bitrate_key"))

        # Update field visibility for current backend
        self._on_backend_changed(c.get("srs", "backend"))

        self.obs_host.setText(c.get("obs", "host"))
        self.obs_port.setValue(c.get("obs", "port"))
        self.obs_password.setText(c.get("obs", "password"))
        self.obs_reconnect.setValue(c.get("obs", "reconnect_interval_s"))

        self.thresh_low.setValue(c.get("thresholds", "low_bitrate_kbps"))
        self.thresh_disc.setValue(c.get("thresholds", "disconnect_kbps"))
        self.thresh_window.setValue(c.get("thresholds", "averaging_window_s"))
        self.thresh_grace.setValue(c.get("thresholds", "grace_period_s"))
        self.thresh_recovery.setValue(c.get("thresholds", "recovery_delay_s"))
        self.thresh_cooldown.setValue(c.get("thresholds", "cooldown_s"))
        self.fp_trust_offline.setChecked(c.get("thresholds", "trust_ingest_offline_for_disconnect"))
        self.fp_wait_first.setChecked(bool(c.get("thresholds", "wait_for_first_publish")))
        self._load_backup(c)
        self.only_while_streaming.setChecked(bool(c.get("obs", "only_while_streaming")))
        self.fp_floor.setValue(c.get("thresholds", "adaptive_floor_kbps"))
        self.fp_cv.setValue(c.get("thresholds", "stability_cv_threshold"))
        self.link_enabled.setChecked(c.get("srs", "link_stats_enabled"))
        self.link_max_loss.setValue(c.get("thresholds", "max_packet_loss_pct"))
        self.link_max_rtt.setValue(c.get("thresholds", "max_rtt_ms"))
        self.link_rtt_disc.setValue(int(c.get("thresholds", "max_rtt_disconnect_ms") or 0))

        # Protection modes
        self._load_protection(self.protection_low, "low_bitrate")
        self._load_protection(self.protection_disc, "disconnect")

        self.scene_use_transition.setChecked(c.get("scenes", "use_custom_transition"))
        self.scene_transition.setCurrentText(c.get("scenes", "transition_name"))
        self.scene_transition_dur.setValue(c.get("scenes", "transition_duration_ms"))

        self.whitelist.clear()
        for s in c.get("scenes", "whitelist"):
            self.whitelist.addItem(s)

        self.hotkey_edit.setKeySequence(QKeySequence(c.get("override", "hotkey") or ""))
        self.reminder_min.setValue(int(c.get("override", "reminder_min") or 0))

        # Audio
        self.notif_audio.setChecked(c.get("notifications", "audio_alerts"))
        self.audio_volume.setValue(c.get("notifications", "audio_volume"))
        self.audio_low.setText(c.get("notifications", "audio_low_bitrate"))
        self.audio_disc.setText(c.get("notifications", "audio_disconnect"))
        self.audio_recovery.setText(c.get("notifications", "audio_recovery"))

        # Webhook
        self.notif_webhook.setChecked(c.get("notifications", "webhook_enabled"))
        self.notif_webhook_url.setText(c.get("notifications", "webhook_url"))
        self.webhook_low_msg.setText(c.get("notifications", "webhook_low_bitrate_msg"))
        self.webhook_disc_msg.setText(c.get("notifications", "webhook_disconnect_msg"))
        self.webhook_recover_msg.setText(c.get("notifications", "webhook_recovery_msg"))

        self.graph_history.setValue(c.get("graph", "history_seconds"))
        self.graph_show_avg.setChecked(c.get("graph", "show_average_line"))
        self.graph_show_thresh.setChecked(c.get("graph", "show_threshold_lines"))

        self.log_enabled.setChecked(c.get("logging", "enabled"))
        self.log_dir.setText(c.get("logging", "directory"))

        self.gui_theme.setCurrentText(c.get("gui", "theme"))
        self.gui_minimize_tray.setChecked(c.get("gui", "minimize_to_tray"))
        self.gui_always_top.setChecked(c.get("gui", "always_on_top"))

        # Per-scene targets (this stream)
        self.overrides_table.setRowCount(0)
        for rule in c.get("scenes", "scene_overrides") or []:
            if isinstance(rule, dict):
                self._add_override_row(rule)

        # Startup, integrations, overlay (global)
        self.start_with_windows.setChecked(bool(c.get("startup", "start_with_windows")))
        self.start_minimized.setChecked(bool(c.get("gui", "start_minimized")))
        self.check_updates.setChecked(bool(c.get("startup", "check_updates")))
        self.obs_custom_event.setChecked(bool(c.get("integrations", "obs_custom_event")))
        self.record_chapters.setChecked(bool(c.get("integrations", "record_chapters")))
        self.overlay_enabled.setChecked(bool(c.get("overlay", "enabled")))
        self.overlay_port.setValue(int(c.get("overlay", "port")))
        self.overlay_lan.setChecked(bool(c.get("overlay", "allow_lan")))
        self.api_token.setText(c.get("overlay", "api_token"))
        self.api_enabled.blockSignals(True)
        self.api_enabled.setChecked(bool(c.get("overlay", "api_enabled")))
        self.api_enabled.blockSignals(False)
        self._update_overlay_url()

        self.webhook_limit.setValue(int(c.get("notifications", "webhook_max_per_10min")))
        for key in ("low_bitrate", "disconnect", "recovery"):
            self.alert_msg[key].setText(c.get("alerts", f"webhook_{key}_msg"))
            self.alert_sound[key].setText(c.get("alerts", f"audio_{key}"))

    def _load_protection(self, widget: ProtectionModeWidget, key: str):
        c = self.view
        mode = c.get("scenes", f"{key}_mode")
        if mode == "source":
            widget.rb_source.setChecked(True)
        else:
            widget.rb_scene.setChecked(True)

        widget.scene_combo.setCurrentText(c.get("scenes", f"{key}_scene"))
        widget.source_scene_combo.setCurrentText(c.get("scenes", f"{key}_source_scene"))
        widget.source_name_combo.setCurrentText(c.get("scenes", f"{key}_source_name"))

        action = c.get("scenes", f"{key}_source_action")
        widget.action_combo.setCurrentText(action)

    def _apply(self, emit: bool = True):
        # One save at the end instead of one file write per field
        with self.cfg.batch():
            self._apply_fields()
        self._carried_edits = False
        self._update_dirty()
        if emit:
            self.settings_changed.emit()

    # --- Unapplied changes ---

    def set_hotkey_status(self, text: str, ok: bool):
        self.lbl_hotkey_status.setText(text)
        self.lbl_hotkey_status.setStyleSheet("" if ok else "color: #e0a030;")
        self.lbl_hotkey_status.setProperty("dim", ok)
        self.lbl_hotkey_status.style().unpolish(self.lbl_hotkey_status)
        self.lbl_hotkey_status.style().polish(self.lbl_hotkey_status)
        self.lbl_hotkey_status.setVisible(bool(text))

    def preview_sound(self, path: str):
        if not os.path.isfile(path):
            QMessageBox.warning(self, "Play Sound", f"File not found:\n{path}")
            return
        self.request_play.emit(path, self.audio_volume.value())

    def _load_backup(self, c):
        """Backup picker lists the other streams; a stream that is some other
        stream's backup is told so."""
        self.backup_stream.blockSignals(True)
        self.backup_stream.clear()
        self.backup_stream.addItem("(none)", "")
        for st in self.cfg.streams():
            if st["id"] != self.view.id:
                self.backup_stream.addItem(st["name"], st["id"])
        idx = self.backup_stream.findData(c.get("scenes", "backup_stream") or "")
        self.backup_stream.setCurrentIndex(max(idx, 0))
        self.backup_stream.blockSignals(False)
        self.backup_scene.setCurrentText(c.get("scenes", "backup_scene") or "")
        self.backup_on_low.setChecked(bool(c.get("scenes", "backup_on_low")))
        users = [st["name"] for st in self.cfg.streams()
                 if st["id"] != self.view.id and (st.get("scenes") or {}).get("backup_stream") == self.view.id]
        self.lbl_backup_role.setText(
            f"This stream is the backup for {', '.join(users)}: it only monitors." if users else "")
        self.lbl_backup_role.setVisible(bool(users))

    # --- Threshold helper ---

    def update_live(self, stream_id: str, stats: dict):
        """Live numbers for the stream being edited (called while visible)."""
        if stream_id != self.view.id:
            return
        avg, cur = stats.get("session_avg_kbps", 0), stats.get("current_kbps", 0)
        self.lbl_live.setText(
            f"Live: now {cur:.0f} kbps, session average {avg:.0f}, "
            f"low {stats.get('session_min_kbps', 0):.0f}, peak {stats.get('session_peak_kbps', 0):.0f}"
        )
        self._suggestion = suggest_thresholds(avg, stats.get("uptime_s", 0))
        self.btn_suggest.setEnabled(self._suggestion is not None)
        if self._suggestion:
            low, disc = self._suggestion
            self.btn_suggest.setToolTip(
                f"Set Low to {low} kbps and Disconnect to {disc} kbps: a quarter and a\n"
                f"twentieth of this session's average. Click Apply Settings to use them.")

    def _suggest_thresholds(self):
        if self._suggestion:
            low, disc = self._suggestion
            self.thresh_low.setValue(low)
            self.thresh_disc.setValue(disc)

    def _form_differs(self) -> bool:
        with self.cfg.preview() as scratch:
            self._apply_fields()
            after = comparable(scratch)
        return after != comparable(self.cfg.config)

    def _on_announced(self):
        self._carried_edits = False

    def has_unapplied_changes(self) -> bool:
        return self._carried_edits or self._form_differs()

    def _update_dirty(self):
        dirty = self.has_unapplied_changes()
        if dirty != self.lbl_unapplied.isVisible():
            self.lbl_unapplied.setVisible(dirty)
            self.btn_apply.setText("Apply Settings *" if dirty else "Apply Settings")

    def showEvent(self, event):
        super().showEvent(event)
        self._dirty_timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._dirty_timer.stop()

    def discard_changes(self):
        """Forget unapplied edits: reload the form from what is in effect."""
        self._carried_edits = False
        self._load_from_config()
        self._update_dirty()

    def sync_external(self):
        """Settings also changed outside this tab (dashboard graph window and
        CSV log buttons, View menu): show them so Apply can't undo them."""
        for w, value in (
            (self.graph_history, self.cfg.get("graph", "history_seconds")),
            (self.log_enabled, self.cfg.get("logging", "enabled")),
            (self.gui_theme, self.cfg.get("gui", "theme")),
            (self.gui_always_top, self.cfg.get("gui", "always_on_top")),
        ):
            w.blockSignals(True)
            if isinstance(w, QComboBox):
                w.setCurrentText(value)
            elif isinstance(w, QCheckBox):
                w.setChecked(bool(value))
            else:
                w.setValue(value)
            w.blockSignals(False)

    def _apply_fields(self):
        c = self.view

        c.set("srs", "backend", self.srs_backend.currentData())
        c.set("srs", "stats_url", self.srs_stats_url.text().strip())
        c.set("srs", "srt_receiver_id", self.srs_receiver_id.text().strip())
        c.set("srs", "rist_multipath", self.srs_multipath.isChecked())
        c.set("srs", "host", self.srs_host.text() or "localhost")
        c.set("srs", "port", self.srs_port.value())
        c.set("srs", "use_ssl", self.srs_ssl.isChecked())
        c.set("srs", "api_path", self.srs_api_path.text() or "/api/v1/streams/")
        c.set("srs", "auth_token", self.srs_token.text())
        c.set("srs", "stream_app", self.srs_app.text())
        c.set("srs", "stream_name", self.srs_stream.text())
        c.set("srs", "poll_interval_ms", self.srs_poll.value())
        c.set("srs", "use_raw_bitrate", self.srs_raw_bitrate.isChecked())
        c.set("srs", "raw_bitrate_avg_window", self.srs_raw_window.value())
        c.set("srs", "generic_bitrate_key", self.srs_generic_key.text())

        c.set("obs", "host", self.obs_host.text() or "localhost")
        c.set("obs", "port", self.obs_port.value())
        c.set("obs", "password", self.obs_password.text())
        c.set("obs", "reconnect_interval_s", self.obs_reconnect.value())

        c.set("thresholds", "low_bitrate_kbps", self.thresh_low.value())
        c.set("thresholds", "disconnect_kbps", self.thresh_disc.value())
        c.set("thresholds", "averaging_window_s", self.thresh_window.value())
        c.set("thresholds", "grace_period_s", self.thresh_grace.value())
        c.set("thresholds", "recovery_delay_s", self.thresh_recovery.value())
        c.set("thresholds", "cooldown_s", self.thresh_cooldown.value())
        c.set("thresholds", "trust_ingest_offline_for_disconnect", self.fp_trust_offline.isChecked())
        c.set("thresholds", "wait_for_first_publish", self.fp_wait_first.isChecked())
        c.set("scenes", "backup_stream", self.backup_stream.currentData() or "")
        c.set("scenes", "backup_scene", self.backup_scene.currentText().strip())
        c.set("scenes", "backup_on_low", self.backup_on_low.isChecked())
        c.set("obs", "only_while_streaming", self.only_while_streaming.isChecked())
        c.set("thresholds", "adaptive_floor_kbps", self.fp_floor.value())
        c.set("thresholds", "stability_cv_threshold", self.fp_cv.value())
        c.set("srs", "link_stats_enabled", self.link_enabled.isChecked())
        c.set("thresholds", "max_packet_loss_pct", self.link_max_loss.value())
        c.set("thresholds", "max_rtt_ms", self.link_max_rtt.value())
        c.set("thresholds", "max_rtt_disconnect_ms", self.link_rtt_disc.value())

        # Protection modes
        self._apply_protection(self.protection_low, "low_bitrate")
        self._apply_protection(self.protection_disc, "disconnect")

        c.set("scenes", "use_custom_transition", self.scene_use_transition.isChecked())
        c.set("scenes", "transition_name", self.scene_transition.currentText())
        c.set("scenes", "transition_duration_ms", self.scene_transition_dur.value())

        wl = [self.whitelist.item(i).text() for i in range(self.whitelist.count())]
        c.set("scenes", "whitelist", wl)

        c.set("override", "hotkey",
              self.hotkey_edit.keySequence().toString(QKeySequence.SequenceFormat.PortableText))
        c.set("override", "reminder_min", self.reminder_min.value())

        # Audio
        c.set("notifications", "audio_alerts", self.notif_audio.isChecked())
        c.set("notifications", "audio_volume", self.audio_volume.value())
        c.set("notifications", "audio_low_bitrate", self.audio_low.text())
        c.set("notifications", "audio_disconnect", self.audio_disc.text())
        c.set("notifications", "audio_recovery", self.audio_recovery.text())

        # Webhook
        c.set("notifications", "webhook_enabled", self.notif_webhook.isChecked())
        c.set("notifications", "webhook_url", self.notif_webhook_url.text())
        c.set("notifications", "webhook_low_bitrate_msg", self.webhook_low_msg.text())
        c.set("notifications", "webhook_disconnect_msg", self.webhook_disc_msg.text())
        c.set("notifications", "webhook_recovery_msg", self.webhook_recover_msg.text())

        c.set("graph", "history_seconds", self.graph_history.value())
        c.set("graph", "show_average_line", self.graph_show_avg.isChecked())
        c.set("graph", "show_threshold_lines", self.graph_show_thresh.isChecked())

        c.set("logging", "enabled", self.log_enabled.isChecked())
        c.set("logging", "directory", self.log_dir.text())

        c.set("gui", "theme", self.gui_theme.currentText())
        c.set("gui", "minimize_to_tray", self.gui_minimize_tray.isChecked())
        c.set("gui", "always_on_top", self.gui_always_top.isChecked())

        rules = []
        for r in range(self.overrides_table.rowCount()):
            cells = [self._override_cell_text(r, col) for col in range(3)]
            if cells[0]:
                rules.append({"when_on": cells[0], "low": cells[1], "disconnect": cells[2]})
        c.set("scenes", "scene_overrides", rules)

        c.set("startup", "start_with_windows", self.start_with_windows.isChecked())
        c.set("gui", "start_minimized", self.start_minimized.isChecked())
        c.set("startup", "check_updates", self.check_updates.isChecked())
        c.set("integrations", "obs_custom_event", self.obs_custom_event.isChecked())
        c.set("integrations", "record_chapters", self.record_chapters.isChecked())
        c.set("overlay", "enabled", self.overlay_enabled.isChecked())
        c.set("overlay", "port", self.overlay_port.value())
        c.set("overlay", "allow_lan", self.overlay_lan.isChecked())
        c.set("overlay", "api_enabled", self.api_enabled.isChecked())
        c.set("overlay", "api_token", self.api_token.text())
        c.set("notifications", "webhook_max_per_10min", self.webhook_limit.value())
        for key in ("low_bitrate", "disconnect", "recovery"):
            c.set("alerts", f"webhook_{key}_msg", self.alert_msg[key].text().strip())
            c.set("alerts", f"audio_{key}", self.alert_sound[key].text().strip())

    def _apply_protection(self, widget: ProtectionModeWidget, key: str):
        c = self.view
        mode = "source" if widget.rb_source.isChecked() else "scene"
        c.set("scenes", f"{key}_mode", mode)
        c.set("scenes", f"{key}_scene", widget.scene_combo.currentText())
        c.set("scenes", f"{key}_source_scene", widget.source_scene_combo.currentText())
        c.set("scenes", f"{key}_source_name", widget.source_name_combo.currentText())
        c.set("scenes", f"{key}_source_action", widget.action_combo.currentText())

    def _reset_defaults(self):
        reply = QMessageBox.question(
            self, "Reset Settings",
            "Reset all settings to defaults? This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.cfg.reset()
            self._carried_edits = False
            self.reload_streams()
            self.settings_changed.emit()

    # --- Streams ---

    def _refresh_stream_combo(self):
        self.stream_combo.blockSignals(True)
        self.stream_combo.clear()
        for st in self.cfg.streams():
            self.stream_combo.addItem(st["name"], st["id"])
        idx = self.stream_combo.findData(self.view.id)
        if idx < 0:
            idx = 0
            self.view = self.cfg.stream_view(self.stream_combo.itemData(0))
        self.stream_combo.setCurrentIndex(idx)
        self.stream_combo.blockSignals(False)
        self.btn_remove_stream.setEnabled(len(self.cfg.streams()) > 1)

    def reload_streams(self):
        """After a preset load or reset: streams may have changed entirely."""
        self._carried_edits = False
        self._refresh_stream_combo()
        self._load_from_config()

    def _on_stream_combo(self, index: int):
        sid = self.stream_combo.itemData(index)
        if not sid or sid == self.view.id:
            return
        # Keep the edits made to the stream we're leaving (saved, not yet applied)
        if self._form_differs():
            self._carried_edits = True
        with self.cfg.batch():
            self._apply_fields()
        self.view = self.cfg.stream_view(sid)
        self._load_from_config()
        self._suggestion = None
        self.btn_suggest.setEnabled(False)
        self.lbl_live.setText("Live: waiting for data from this stream")

    def _add_stream(self):
        name, ok = QInputDialog.getText(
            self, "Add Stream",
            "Name for the new stream (for example \"Side Cam\").\n"
            "It starts as a copy of the stream you're editing; change its\n"
            "Stream Name / path and protection actions, then Apply.",
        )
        name = name.strip()
        if not ok or not name:
            return
        with self.cfg.batch():
            self._apply_fields()
        sid = self.cfg.add_stream(name, copy_from=self.view.id)
        self.view = self.cfg.stream_view(sid)
        self._refresh_stream_combo()
        self._load_from_config()
        self.settings_changed.emit()

    def _rename_stream(self):
        name, ok = QInputDialog.getText(self, "Rename Stream", "New name:", text=self.view.name)
        name = name.strip()
        if not ok or not name or name == self.view.name:
            return
        self.cfg.rename_stream(self.view.id, name)
        self._refresh_stream_combo()
        self.settings_changed.emit()

    def _remove_stream(self):
        if len(self.cfg.streams()) <= 1:
            return
        reply = QMessageBox.question(
            self, "Remove Stream",
            f"Stop monitoring '{self.view.name}' and delete its settings?\n"
            "Any protection it is showing in OBS right now is undone first.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.cfg.remove_stream(self.view.id)
        self.view = self.cfg.stream_view(self.cfg.streams()[0]["id"])
        self._refresh_stream_combo()
        self._load_from_config()
        self.settings_changed.emit()

    # --- Per-scene targets ---

    def _add_override_row(self, rule: dict):
        """Each cell is an editable scene picker filled from OBS (typing is
        still allowed, e.g. while OBS isn't connected)."""
        r = self.overrides_table.rowCount()
        self.overrides_table.insertRow(r)
        for col, key in enumerate(("when_on", "low", "disconnect")):
            combo = QComboBox()
            combo.setEditable(True)
            combo.addItem("")
            combo.addItems(self._scene_names)
            combo.setCurrentText(str(rule.get(key, "")))
            self.overrides_table.setCellWidget(r, col, combo)

    def _override_cell_text(self, row: int, col: int) -> str:
        w = self.overrides_table.cellWidget(row, col)
        return w.currentText().strip() if isinstance(w, QComboBox) else ""

    def _remove_override_rows(self):
        rows = sorted({i.row() for i in self.overrides_table.selectedIndexes()}, reverse=True)
        for r in rows:
            self.overrides_table.removeRow(r)

    def _update_overlay_url(self):
        base = f"http://127.0.0.1:{self.overlay_port.value()}"
        self.overlay_url.setText(f"{base}/")
        token = self.api_token.text()
        stream = self.view.name.replace(" ", "%20")
        self.api_examples.setPlainText(
            f"Status:            {base}/api/status\n"
            f"Auto-switch off:   {base}/api/autoswitch?state=off&token={token}\n"
            f"Auto-switch on:    {base}/api/autoswitch?state=on&token={token}\n"
            f"Toggle:            {base}/api/autoswitch?state=toggle&token={token}\n"
            f"Test disconnect:   {base}/api/test?kind=disconnect&stream={stream}&token={token}\n"
            f"Test low bitrate:  {base}/api/test?kind=low&stream={stream}&token={token}\n"
            f"End test:          {base}/api/test?kind=end&stream={stream}&token={token}"
        )

    def _on_api_toggled(self, on: bool):
        if on and not self.api_token.text():
            self._new_api_token()

    def _new_api_token(self):
        self.api_token.setText(secrets.token_urlsafe(12))

    # --- Helpers ---

    def _add_whitelist(self):
        scene = self.wl_scene_combo.currentText().strip()
        if scene:
            existing = [self.whitelist.item(i).text() for i in range(self.whitelist.count())]
            if scene not in existing:
                self.whitelist.addItem(scene)

    def _remove_whitelist(self):
        for item in self.whitelist.selectedItems():
            self.whitelist.takeItem(self.whitelist.row(item))

    def _open_log_dir(self):
        # Same default as the engine; created so there's something to open
        folder = self.log_dir.text().strip() or str(Path.home() / APP_INTERNAL_NAME / "logs")
        try:
            Path(folder).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, "Open Folder", f"Can't open that folder:\n{e}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _browse_log_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Select Log Directory")
        if d:
            self.log_dir.setText(d)

    def _fetch_sources_for(self, state_key: str):
        """Request source list from OBS for a given protection mode widget."""
        widget = self.protection_low if state_key == "low_bitrate" else self.protection_disc
        scene = widget.source_scene_combo.currentText().strip()
        if scene:
            self.request_sources.emit(scene, state_key)
        else:
            QMessageBox.information(
                self, "Fetch Sources", "Select a scene first."
            )

    def _test_webhook(self):
        """Send a test webhook notification."""
        import threading
        import requests as http_req

        url = self.notif_webhook_url.text().strip()
        if not url:
            QMessageBox.warning(self, "Test Webhook", "Enter a webhook URL first.")
            return

        def _post():
            try:
                if "discord.com/api/webhooks" in url:
                    payload = {
                        "content": f"Test notification from {APP_NAME}",
                        "username": APP_NAME,
                    }
                else:
                    payload = {
                        "text": f"Test notification from {APP_NAME}",
                        "source": APP_NAME,
                    }
                resp = http_req.post(url, json=payload, timeout=10)
                if resp.status_code >= 400:
                    self._webhook_test_result.emit(False, f"Server answered HTTP {resp.status_code}:\n{resp.text[:300]}")
                else:
                    self._webhook_test_result.emit(True, f"Delivered (HTTP {resp.status_code}).")
            except Exception as e:
                self._webhook_test_result.emit(False, str(e))

        threading.Thread(target=_post, daemon=True).start()

    def _show_webhook_test_result(self, ok: bool, detail: str):
        if ok:
            QMessageBox.information(self, "Test Webhook", f"Test notification sent. {detail}")
        else:
            QMessageBox.warning(self, "Test Webhook", f"Test notification failed.\n\n{detail}")

    # --- External updates ---

    def update_scene_combos(self, scenes: list):
        """Populate all scene combo boxes from OBS scene list."""
        for combo in [self.wl_scene_combo, self.backup_scene]:
            current = combo.currentText()
            combo.clear()
            combo.addItems(scenes)
            if current or combo is self.backup_scene:
                # An empty backup scene must stay empty, not become the first scene
                combo.setCurrentText(current)
        self.protection_low.update_scene_combos(scenes)
        self.protection_disc.update_scene_combos(scenes)
        # Per-scene target pickers
        self._scene_names = list(scenes)
        for r in range(self.overrides_table.rowCount()):
            for col in range(3):
                combo = self.overrides_table.cellWidget(r, col)
                if isinstance(combo, QComboBox):
                    current = combo.currentText()
                    combo.clear()
                    combo.addItem("")
                    combo.addItems(scenes)
                    combo.setCurrentText(current)

    def update_transition_combos(self, transitions: list):
        current = self.scene_transition.currentText()
        self.scene_transition.clear()
        self.scene_transition.addItems(transitions)
        if current:
            self.scene_transition.setCurrentText(current)

    def update_source_list(self, state_key: str, sources: list):
        """Populate source combo for a specific protection widget."""
        widget = self.protection_low if state_key == "low_bitrate" else self.protection_disc
        source_names = [name for _, name, _ in sources]
        widget.update_source_combo(source_names)
