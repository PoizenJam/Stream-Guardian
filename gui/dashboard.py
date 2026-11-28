"""
Dashboard tab: real-time bitrate graph, stats display, connection indicators.
"""
import time
import numpy as np
import pyqtgraph as pg
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QGroupBox, QPushButton, QFrame, QSizePolicy, QSpinBox, QComboBox,
    QScrollArea,
)
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont, QColor, QPainter

from gui.themes import COLORS_DARK, COLORS_LIGHT
from ui_logic import friendly_error


def state_bands(graph: list) -> list:
    """Runs of non-normal samples as [(start, end, state, test)].

    graph: [(t, kbps, state, test)]. A run ends at the first sample after it,
    so a band covers the time the state was actually held."""
    bands = []
    run = None   # [start, state, test]
    for t, _kbps, state, test in graph:
        key = None if state == "NORMAL" else (state, bool(test))
        if run and (key is None or (run[1], run[2]) != key):
            bands.append((run[0], t, run[1], run[2]))
            run = None
        if key and run is None:
            run = [t, state, bool(test)]
    if run and graph:
        bands.append((run[0], graph[-1][0], run[1], run[2]))
    return bands


class ElidedLabel(QLabel):
    """A label that shortens its text with "..." to whatever width it gets,
    instead of cutting it off mid-letter."""
    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        hint.setWidth(self.fontMetrics().horizontalAdvance("Abc..."))
        return hint

    def paintEvent(self, event):
        painter = QPainter(self)
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width())
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(self.rect(), int(self.alignment() | Qt.AlignmentFlag.AlignVCenter), text)


class StatusIndicator(QWidget):
    """Small colored dot + label for connection status. Click opens the
    matching settings."""
    clicked = pyqtSignal()

    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._dot = QFrame()
        self._dot.setFixedSize(10, 10)
        self._label = QLabel(label)
        self._status = ElidedLabel("Disconnected")
        self._status.setProperty("dim", True)

        layout.addWidget(self._dot)
        layout.addWidget(self._label)
        layout.addWidget(self._status, stretch=1)
        layout.addStretch()

        self.set_status(False, "Disconnected")

    def set_label(self, label: str):
        self._label.setText(label)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def set_status(self, connected: bool, message: str = ""):
        raw = message or ("Connected" if connected else "Disconnected")
        text = raw if connected else friendly_error(raw)
        self._status.setText(text)
        self._status.setMaximumWidth(self._status.fontMetrics().horizontalAdvance(text) + 4)
        tip = raw if raw != text else text
        self.setToolTip(f"{tip}\nClick to open the matching settings.")
        self._dot.setStyleSheet(
            f"background-color: {'#3ec45c' if connected else '#e04040'}; border: none; border-radius: 5px;")
        self._status.setProperty("status_good", connected)
        self._status.setProperty("status_bad", not connected)
        self._status.style().unpolish(self._status)
        self._status.style().polish(self._status)


class StatCard(QFrame):
    """Individual stat display card."""
    def __init__(self, title: str, unit: str = "kbps", parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("""
            StatCard {
                border: 1px solid palette(mid);
                border-radius: 6px;
                padding: 8px;
            }
        """)

        # Fixed height: in a short window the panel scrolls instead of
        # squashing cards and Session Stats until their text overlaps.
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(0)

        self._title = QLabel(title)
        self._title.setProperty("dim", True)
        self._title.setAlignment(Qt.AlignmentFlag.AlignLeft)

        self._value = QLabel("-")
        font = QFont()
        font.setPointSize(16)
        font.setWeight(QFont.Weight.Bold)
        self._value.setFont(font)
        self._value.setAlignment(Qt.AlignmentFlag.AlignLeft)

        self._unit = QLabel(unit)
        self._unit.setProperty("dim", True)

        val_row = QHBoxLayout()
        val_row.setSpacing(5)
        val_row.addWidget(self._value, alignment=Qt.AlignmentFlag.AlignBaseline)
        val_row.addWidget(self._unit, alignment=Qt.AlignmentFlag.AlignBaseline)
        val_row.addStretch()

        layout.addWidget(self._title)
        layout.addLayout(val_row)

    def set_value(self, value: str, color: str = None):
        self._value.setText(value)
        if color:
            self._value.setStyleSheet(f"color: {color}; background: transparent;")
        else:
            self._value.setStyleSheet("background: transparent;")


class DashboardTab(QWidget):
    INGEST_LABELS = {"oryx": "Oryx", "mediamtx": "MediaMTX", "generic": "Ingest", "sls": "SLS",
                     "belabox": "BELABOX", "nginx": "nginx", "nms": "NMS", "nimble": "Nimble",
                     "rist": "RIST"}
    STATE_TEXT = {"NORMAL": "Normal", "LOW_BITRATE": "Low bitrate", "DISCONNECTED": "Disconnected",
                  "WAITING": "Waiting", "OBS_IDLE": "Paused", "BACKUP_LOW_BITRATE": "Backup low",
                  "BACKUP_DISCONNECTED": "Backup offline"}

    # A stream picked in the stream selector (stream id)
    stream_selected = pyqtSignal(str)
    # Getting-started card: a settings page to open, or the card dismissed
    open_settings = pyqtSignal(str)
    getting_started_hidden = pyqtSignal()

    def __init__(self, config_manager, parent=None):
        """config_manager: the StreamConfig of the stream on display. It also
        answers global settings (graph, logging, theme)."""
        super().__init__(parent)
        self.cfg = config_manager
        self._chips = {}  # stream id -> QLabel
        self._colors = COLORS_DARK if self.cfg.get("gui", "theme") == "dark" else COLORS_LIGHT
        self._build_ui()

    def _ingest_label(self) -> str:
        backend = self.cfg.get("srs", "backend")
        return self.INGEST_LABELS.get(backend, "Ingest")

    def refresh_ingest_label(self):
        """Called after settings are applied so the connection-row label
        reflects the currently selected backend (Oryx / MediaMTX / generic)."""
        self.srs_status.set_label(self._ingest_label())

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        # --- Stream selector + per-stream state chips (only with 2+ streams) ---
        self.stream_row = QWidget()
        sr = QHBoxLayout(self.stream_row)
        sr.setContentsMargins(0, 0, 0, 0)
        sr.addWidget(QLabel("Showing stream:"))
        self.stream_combo = QComboBox()
        self.stream_combo.setMinimumWidth(160)
        self.stream_combo.currentIndexChanged.connect(self._on_stream_combo)
        sr.addWidget(self.stream_combo)
        sr.addSpacing(16)
        self._chip_layout = QHBoxLayout()
        self._chip_layout.setSpacing(6)
        sr.addLayout(self._chip_layout)
        sr.addStretch()
        layout.addWidget(self.stream_row)
        self.stream_row.setVisible(False)

        # --- Setup check warning (hidden when everything checks out) ---
        self.setup_banner = QLabel()
        self.setup_banner.setWordWrap(True)
        self.setup_banner.setStyleSheet(
            "background-color: #e0a030; color: black; border-radius: 4px; padding: 6px 10px;"
        )
        self.setup_banner.setVisible(False)
        layout.addWidget(self.setup_banner)

        # --- Shown while auto-switch is off, so a paused state can't go unnoticed ---
        self.paused_banner = QLabel(
            "Protection paused: auto-switch is off, so OBS will not change scenes "
            "if a stream drops. Turn it back on with the Auto-switch button, the "
            "tray menu or your hotkey."
        )
        self.paused_banner.setWordWrap(True)
        self.paused_banner.setStyleSheet(
            "background-color: #e04040; color: white; border-radius: 4px; padding: 6px 10px;"
        )
        self.paused_banner.setVisible(False)
        layout.addWidget(self.paused_banner)

        # --- Getting started (hidden once every step is done or dismissed) ---
        self.getting_started = QFrame()
        self.getting_started.setFrameShape(QFrame.Shape.StyledPanel)
        gs = QGridLayout(self.getting_started)
        gs.setContentsMargins(10, 6, 10, 6)
        gs.setHorizontalSpacing(24)
        gs.addWidget(QLabel("<b>Getting started</b>"), 0, 0, 1, 2)
        btn_gs_hide = QPushButton("Hide")
        btn_gs_hide.setToolTip("Hide this checklist for good")
        btn_gs_hide.clicked.connect(self._hide_getting_started)
        gs.addWidget(btn_gs_hide, 0, 2, 2, 1, Qt.AlignmentFlag.AlignTop)
        self._gs_labels = []
        for i in range(4):
            lbl = QLabel()
            lbl.setTextFormat(Qt.TextFormat.RichText)
            lbl.linkActivated.connect(self.open_settings.emit)
            gs.addWidget(lbl, 1 + i // 2, i % 2)
            self._gs_labels.append(lbl)
        gs.setColumnStretch(1, 1)
        self.getting_started.setVisible(False)
        layout.addWidget(self.getting_started)

        # --- Connection status bar ---
        status_row = QHBoxLayout()
        self.srs_status = StatusIndicator(self._ingest_label())
        self.obs_status = StatusIndicator("OBS")
        self.stream_status = StatusIndicator("Stream")
        for i, ind in enumerate((self.srs_status, self.obs_status, self.stream_status)):
            if i:
                status_row.addSpacing(20)
            status_row.addWidget(ind, stretch=1)
        status_row.addStretch()

        # Checked = auto-switch on (the normal, protected state)
        self.btn_autoswitch = QPushButton("Auto-switch: On")
        self.btn_autoswitch.setCheckable(True)
        self.btn_autoswitch.setChecked(True)
        self.btn_autoswitch.setToolTip(
            "When on, Stream Guardian changes scenes or sources in OBS\n"
            "if a stream drops or struggles. Click to pause it."
        )
        self.btn_autoswitch.setFixedWidth(150)
        status_row.addWidget(self.btn_autoswitch)

        layout.addLayout(status_row)

        # --- Graph controls row ---
        graph_ctrl_row = QHBoxLayout()
        graph_ctrl_row.addWidget(QLabel("Graph Window:"))
        self.spin_graph_window = QSpinBox()
        self.spin_graph_window.setRange(10, 600)
        self.spin_graph_window.setValue(self.cfg.get("graph", "history_seconds"))
        self.spin_graph_window.setSuffix(" s")
        self.spin_graph_window.setSingleStep(10)
        self.spin_graph_window.setFixedWidth(100)
        self.spin_graph_window.setToolTip("How many seconds of history to show on the graph")
        self.spin_graph_window.valueChanged.connect(self._on_graph_window_changed)
        graph_ctrl_row.addWidget(self.spin_graph_window)

        graph_ctrl_row.addSpacing(20)

        # Quick-toggle for CSV bitrate logging
        self.btn_log_toggle = QPushButton("CSV log: Off")
        self.btn_log_toggle.setCheckable(True)
        self.btn_log_toggle.setFixedWidth(120)
        self.btn_log_toggle.setToolTip(
            "Record bitrate data to a CSV file for diagnosing\n"
            "connection issues and dropouts.\n"
            "Settings > App > Bitrate Logging has the details."
        )
        self.btn_log_toggle.setChecked(self.cfg.get("logging", "enabled"))
        self._update_log_btn(self.cfg.get("logging", "enabled"))
        self.btn_log_toggle.toggled.connect(self._on_log_toggle)
        graph_ctrl_row.addWidget(self.btn_log_toggle)

        graph_ctrl_row.addSpacing(20)

        # Rehearsal: run the real protection actions without a real outage
        graph_ctrl_row.addWidget(QLabel("Rehearse:"))
        self.btn_test_low = QPushButton("Test Low")
        self.btn_test_low.setToolTip(
            "Simulate low bitrate now: runs your Low Bitrate action in OBS.\n"
            "Skips grace period and cooldown, plays alert sounds,\n"
            "sends no webhooks, and isn't counted in session stats.\n"
            "Ends automatically after 2 minutes."
        )
        self.btn_test_disc = QPushButton("Test Disconnect")
        self.btn_test_disc.setToolTip(
            "Simulate a disconnect now: runs your Disconnect action in OBS.\n"
            "Same rules as Test Low."
        )
        self.btn_test_end = QPushButton("End Test")
        self.btn_test_end.setToolTip("Stop the simulation and restore your scene/sources")
        self.btn_test_end.setEnabled(False)
        for b in (self.btn_test_low, self.btn_test_disc, self.btn_test_end):
            graph_ctrl_row.addWidget(b)

        graph_ctrl_row.addStretch()
        layout.addLayout(graph_ctrl_row)

        # --- Main content: graph + stats ---
        content = QHBoxLayout()

        # Graph
        self.graph_widget = self._create_graph()
        content.addWidget(self.graph_widget, stretch=3)

        # Stats panel
        stats_panel = QVBoxLayout()
        stats_panel.setSpacing(8)

        self.card_current = StatCard("Current Bitrate")
        self.card_average = StatCard("Average Bitrate")
        self.card_scene = StatCard("Current Scene", unit="")
        self.card_state = StatCard("Stream State", unit="")
        self.card_link = StatCard("Link (loss / RTT)", unit="")
        self.card_link.setToolTip(
            "Packet loss over the averaging window and round-trip time of the\n"
            "SRT or RIST publisher, when the ingest server reports them\n"
            "(MediaMTX over SRT, Nimble, RIST; SRT Live Server and BELABOX\n"
            "report round-trip time only). Hidden for other streams."
        )
        self.card_link.setVisible(False)
        self._link_seen = False   # stays visible once seen, so a drop shows n/a instead of vanishing
        link_font = self.card_link._value.font()
        link_font.setPointSize(13)
        self.card_link._value.setFont(link_font)

        stats_panel.addWidget(self.card_current)
        stats_panel.addWidget(self.card_average)
        stats_panel.addWidget(self.card_scene)
        stats_panel.addWidget(self.card_state)
        stats_panel.addWidget(self.card_link)

        # Session stats group
        session_group = QGroupBox("Session Stats")
        session_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        session_layout = QGridLayout()
        session_layout.setHorizontalSpacing(10)
        session_layout.setVerticalSpacing(3)
        session_layout.setColumnStretch(1, 1)

        self.lbl_peak = QLabel("-")
        self.lbl_min = QLabel("-")
        self.lbl_session_avg = QLabel("-")
        self.lbl_drops = QLabel("0")
        self.lbl_uptime = QLabel("00:00:00")

        labels = [
            ("Peak:", self.lbl_peak, ""),
            ("Lowest (live):", self.lbl_min,
             "Lowest bitrate while the stream was sending data; offline time isn't counted"),
            ("Session Avg:", self.lbl_session_avg, "Average since the session started, offline time included"),
            ("Drops:", self.lbl_drops, ""),
            ("Uptime:", self.lbl_uptime, "Time since the session started (or the stream first went live)"),
        ]
        for i, (name, widget, tip) in enumerate(labels):
            lbl = QLabel(name)
            lbl.setProperty("dim", True)
            lbl.setToolTip(tip)
            widget.setToolTip(tip)
            widget.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            session_layout.addWidget(lbl, i, 0)
            session_layout.addWidget(widget, i, 1)

        session_group.setLayout(session_layout)
        stats_panel.addWidget(session_group)
        stats_panel.addStretch()

        stats_panel.setContentsMargins(0, 0, 4, 0)
        stats_widget = QWidget()
        stats_widget.setLayout(stats_panel)

        # Scrolls vertically only when the window is too short for the column
        stats_scroll = QScrollArea()
        stats_scroll.setWidget(stats_widget)
        stats_scroll.setWidgetResizable(True)
        stats_scroll.setFrameShape(QFrame.Shape.NoFrame)
        stats_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        stats_scroll.setMinimumWidth(200)
        stats_scroll.setMaximumWidth(250)
        stats_scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        content.addWidget(stats_scroll)

        layout.addLayout(content, stretch=1)

    def _create_graph(self):
        """Create pyqtgraph plot widget styled to match OBS."""
        c = self._colors

        pg.setConfigOptions(antialias=True)
        plot_widget = pg.PlotWidget()
        plot_widget.setBackground(c["graph_bg"])
        plot_widget.showGrid(x=True, y=True, alpha=0.15)
        plot_widget.setLabel("left", "Bitrate", units="kbps")
        plot_widget.setLabel("bottom", "Time", units="s")
        # The values are already kbps: without this, pyqtgraph rescales and
        # labels the axis "kkbps" (1.2 meaning 1200 kbps).
        plot_widget.getAxis("left").enableAutoSIPrefix(False)
        plot_widget.getAxis("bottom").enableAutoSIPrefix(False)

        # Legend must exist before the curves are added, or it stays empty
        self._legend = plot_widget.addLegend(offset=(10, 10))
        self._legend.setBrush(pg.mkBrush(c["bg_panel"] + "cc"))
        plot_widget.setMouseEnabled(x=False, y=True)
        # Lock Y minimum at 0, auto-range upper only
        plot_widget.enableAutoRange(axis="y", enable=False)
        plot_widget.setYRange(0, 10000)
        plot_widget.getViewBox().setLimits(yMin=0)

        # Bitrate line
        self.curve_bitrate = plot_widget.plot(
            pen=pg.mkPen(color=c["graph_bitrate"], width=2),
            name="Bitrate",
        )

        # Average line
        self.curve_average = plot_widget.plot(
            pen=pg.mkPen(color=c["graph_average"], width=2, style=Qt.PenStyle.DashLine),
            name="Average",
        )

        # Threshold lines
        self.line_low = pg.InfiniteLine(
            pos=self.cfg.get("thresholds", "low_bitrate_kbps"),
            angle=0,
            pen=pg.mkPen(color=c["graph_low"], width=1, style=Qt.PenStyle.DotLine),
            label="Low",
            labelOpts={"color": c["graph_low"], "position": 0.05},
        )
        self.line_disc = pg.InfiniteLine(
            pos=self.cfg.get("thresholds", "disconnect_kbps"),
            angle=0,
            pen=pg.mkPen(color=c["graph_disc"], width=1, style=Qt.PenStyle.DotLine),
            label="Disconnect",
            labelOpts={"color": c["graph_disc"], "position": 0.05},
        )
        plot_widget.addItem(self.line_low)
        plot_widget.addItem(self.line_disc)

        self._plot_widget = plot_widget
        self._band_items = []   # reused shaded regions for low/disconnected periods
        # Show the graph window's time span before the first sample arrives
        plot_widget.setXRange(-self.cfg.get("graph", "history_seconds"), 0, padding=0)
        self.refresh_graph_options()
        return plot_widget

    def refresh_graph_options(self):
        """Apply the Settings > Graph checkboxes (they were saved but never used)."""
        self.curve_average.setVisible(bool(self.cfg.get("graph", "show_average_line")))
        show_thresh = bool(self.cfg.get("graph", "show_threshold_lines"))
        self.line_low.setVisible(show_thresh)
        self.line_disc.setVisible(show_thresh)

    def update_graph(self, graph_data: list, avg_kbps: float):
        """Update the rolling graph with new data."""
        if not graph_data:
            return

        now = time.time()
        times = [p[0] - now for p in graph_data]
        values = [p[1] for p in graph_data]

        self.curve_bitrate.setData(times, values)
        self._draw_bands(state_bands(graph_data), now)

        # Rolling average curve: compute windowed average at each point
        if len(values) >= 2:
            window_s = self.cfg.get("thresholds", "averaging_window_s")
            poll_ms = self.cfg.get("srs", "poll_interval_ms")
            # Estimate samples per window
            samples_per_sec = 1000.0 / max(poll_ms, 100)
            kernel_size = max(int(window_s * samples_per_sec), 1)
            kernel_size = min(kernel_size, len(values))

            if kernel_size >= 2:
                vals = np.array(values, dtype=float)
                # Causal rolling average (no future peeking)
                kernel = np.ones(kernel_size) / kernel_size
                # Pad front to keep same length
                padded = np.concatenate([np.full(kernel_size - 1, vals[0]), vals])
                avg_curve = np.convolve(padded, kernel, mode='valid')
                self.curve_average.setData(times, avg_curve.tolist())
            else:
                self.curve_average.setData(times, values)
        else:
            self.curve_average.setData([], [])

        # Update threshold lines
        self.line_low.setValue(self.cfg.get("thresholds", "low_bitrate_kbps"))
        self.line_disc.setValue(self.cfg.get("thresholds", "disconnect_kbps"))

        # X axis: use dashboard spinner value
        history_s = self.spin_graph_window.value()
        self._plot_widget.setXRange(-history_s, 0)

        # Y axis: auto-scale max from data, keep min at 0
        if values:
            peak = max(values)
            low_thresh = self.cfg.get("thresholds", "low_bitrate_kbps")
            y_max = max(peak, low_thresh, avg_kbps) * 1.15
            y_max = max(y_max, 100)  # minimum visible range
            self._plot_widget.setYRange(0, y_max)

    def _draw_bands(self, bands: list, now: float):
        c = self._colors
        while len(self._band_items) < len(bands):
            item = pg.LinearRegionItem(movable=False)
            item.setZValue(-10)
            for line in item.lines:
                line.setPen(pg.mkPen(None))
            self._plot_widget.addItem(item)
            self._band_items.append(item)
        for i, item in enumerate(self._band_items):
            if i >= len(bands):
                item.setVisible(False)
                continue
            start, end, state, test = bands[i]
            color = QColor(c["danger"] if state == "DISCONNECTED" else c["warning"])
            # Rehearsals are shaded lighter so they read as practice, not outages
            color.setAlpha(25 if test else 60)
            item.setBrush(pg.mkBrush(color))
            item.setRegion((start - now, end - now))
            item.setVisible(True)

    def update_stats(self, stats: dict):
        """Update all stat cards from engine stats dict."""
        current = stats.get("current_kbps", 0)
        avg = stats.get("average_kbps", 0)
        state = stats.get("state", "NORMAL")

        low_thresh = self.cfg.get("thresholds", "low_bitrate_kbps")
        disc_thresh = self.cfg.get("thresholds", "disconnect_kbps")

        # Color current bitrate by threshold
        if stats.get("waiting"):
            color = self._colors["text_dim"]
        elif current < disc_thresh:
            color = self._colors["danger"]
        elif current < low_thresh:
            color = self._colors["warning"]
        else:
            color = self._colors["success"]

        self.card_current.set_value(f"{current:.0f}", color)
        self.card_average.set_value(f"{avg:.0f}")

        # State card
        state_colors = {
            "NORMAL": self._colors["success"],
            "LOW_BITRATE": self._colors["warning"],
            "DISCONNECTED": self._colors["danger"],
        }
        if stats.get("waiting"):
            self.card_state.set_value("Waiting for stream", self._colors["text_dim"])
        elif stats.get("idle") == "obs_not_streaming":
            self.card_state.set_value("Paused: OBS not streaming", self._colors["text_dim"])
        else:
            state_text = {"LOW_BITRATE": "Low bitrate"}.get(state, state.title())
            if stats.get("test"):
                state_text += " (test)"
            self.card_state.set_value(state_text, state_colors.get(state))

        # SRT link card
        link = stats.get("link") or {}
        if link.get("available") and not self._link_seen:
            self._link_seen = True
            self.card_link.setVisible(True)
        if link.get("available"):
            max_loss = self.cfg.get("thresholds", "max_packet_loss_pct")
            max_rtt = self.cfg.get("thresholds", "max_rtt_ms")
            loss = link.get("loss_pct")
            bad = (max_loss > 0 and loss is not None and loss > max_loss) or \
                  (max_rtt > 0 and link["rtt_ms"] > max_rtt)
            self.card_link.set_value(
                (f"{loss:.1f}% / " if loss is not None else "RTT ") + f"{link['rtt_ms']:.0f} ms",
                self._colors["warning"] if bad else None,
            )
        else:
            self.card_link.set_value("n/a")

        # Session stats
        self.lbl_peak.setText(f"{stats.get('session_peak_kbps', 0):.0f} kbps")
        self.lbl_min.setText(f"{stats.get('session_min_kbps', 0):.0f} kbps")
        self.lbl_session_avg.setText(f"{stats.get('session_avg_kbps', 0):.0f} kbps")
        self.lbl_drops.setText(str(stats.get("session_drops", 0)))

        uptime = int(stats.get("uptime_s", 0))
        h, m, s = uptime // 3600, (uptime % 3600) // 60, uptime % 60
        self.lbl_uptime.setText(f"{h:02d}:{m:02d}:{s:02d}")

    # --- Streams ---

    def set_streams(self, streams: list, selected_id: str):
        """streams: [(id, name)] in display order."""
        self.stream_combo.blockSignals(True)
        self.stream_combo.clear()
        for sid, name in streams:
            self.stream_combo.addItem(name, sid)
        idx = max(self.stream_combo.findData(selected_id), 0)
        self.stream_combo.setCurrentIndex(idx)
        self.stream_combo.blockSignals(False)
        # Rebuild chips
        for chip in self._chips.values():
            self._chip_layout.removeWidget(chip)
            chip.deleteLater()
        self._chips = {}
        for sid, name in streams:
            chip = QLabel(f"{name}: ...")
            chip.setStyleSheet("padding: 2px 8px; border-radius: 8px; border: 1px solid palette(mid);")
            self._chip_layout.addWidget(chip)
            self._chips[sid] = chip
        self.stream_row.setVisible(len(streams) > 1)

    def update_stream_chip(self, sid: str, name: str, state: str, test: bool):
        chip = self._chips.get(sid)
        if not chip:
            return
        colors = {"NORMAL": self._colors["success"], "LOW_BITRATE": self._colors["warning"],
                  "DISCONNECTED": self._colors["danger"]}
        text = f"{name}: {self.STATE_TEXT.get(state, state)}" + (" (test)" if test else "")
        if chip.text() != text:
            chip.setText(text)
            chip.setStyleSheet(
                f"padding: 2px 8px; border-radius: 8px; color: white; "
                f"background-color: {colors.get(state, '#777')};"
            )

    def _on_stream_combo(self, index: int):
        sid = self.stream_combo.itemData(index)
        if sid:
            self.stream_selected.emit(sid)

    def set_view(self, view):
        """Show another stream: thresholds, ingest label and graph follow it."""
        self.cfg = view
        self.refresh_ingest_label()
        self.line_low.setValue(self.cfg.get("thresholds", "low_bitrate_kbps"))
        self.line_disc.setValue(self.cfg.get("thresholds", "disconnect_kbps"))
        self.curve_bitrate.setData([], [])
        self.curve_average.setData([], [])
        self._draw_bands([], 0)
        self._link_seen = False
        self.card_link.setVisible(False)
        idx = self.stream_combo.findData(getattr(view, "id", None))
        if idx >= 0 and idx != self.stream_combo.currentIndex():
            self.stream_combo.blockSignals(True)
            self.stream_combo.setCurrentIndex(idx)
            self.stream_combo.blockSignals(False)

    def set_setup_issues(self, issues: list):
        if not issues:
            self.setup_banner.setVisible(False)
            return
        first = issues[0]
        more = f" (+{len(issues) - 1} more)" if len(issues) > 1 else ""
        self.setup_banner.setText(
            f"Setup check: {first}{more}. Protection may not work. "
            "Fix it in Settings, or see Help > Check Setup Against OBS."
        )
        self.setup_banner.setToolTip("\n".join(issues))
        self.setup_banner.setVisible(True)

    def set_test_mode(self, state_name: str):
        """Enable End Test only while a simulation runs."""
        active = bool(state_name)
        self.btn_test_end.setEnabled(active)
        self.btn_test_end.setStyleSheet(
            "background-color: #e0a030; color: black; border: none; "
            "border-radius: 4px; padding: 7px 12px;" if active else ""
        )

    def set_getting_started(self, steps: list):
        """steps: [(text, settings page, done)] from ui_logic.setup_steps."""
        if self.cfg.get("gui", "getting_started_hidden") or all(done for *_, done in steps):
            self.getting_started.setVisible(False)
            return
        link = self._colors["accent"]
        for i, (lbl, (text, page, done)) in enumerate(zip(self._gs_labels, steps), 1):
            if done:
                lbl.setText(f'<span style="color: {self._colors["success"]};">{i}. {text}: done</span>')
            elif page:
                lbl.setText(f'{i}. <a href="{page}" style="color: {link};">{text}</a>')
            else:
                lbl.setText(f"{i}. {text}")
            lbl.setToolTip("" if done or not page else f"Opens Settings > {page}")
        self.getting_started.setVisible(True)

    def _hide_getting_started(self):
        self.getting_started.setVisible(False)
        self.getting_started_hidden.emit()

    def set_autoswitch(self, on: bool):
        """Reflect the auto-switch state without re-emitting the toggle."""
        self.btn_autoswitch.blockSignals(True)
        self.btn_autoswitch.setChecked(on)
        self.btn_autoswitch.blockSignals(False)
        self.btn_autoswitch.setText("Auto-switch: On" if on else "Auto-switch: Off")
        self.btn_autoswitch.setStyleSheet("" if on else
            "background-color: #e04040; color: white; border: none; "
            "border-radius: 4px; padding: 7px 18px;")
        self.paused_banner.setVisible(not on)

    def update_scene(self, scene_name: str):
        self.card_scene.set_value(scene_name or "-")

    def refresh_theme(self):
        self._colors = COLORS_DARK if self.cfg.get("gui", "theme") == "dark" else COLORS_LIGHT
        c = self._colors
        self._plot_widget.setBackground(c["graph_bg"])
        self._legend.setBrush(pg.mkBrush(c["bg_panel"] + "cc"))
        self._legend.setLabelTextColor(c["text"])
        self.curve_bitrate.setPen(pg.mkPen(color=c["graph_bitrate"], width=2))
        self.curve_average.setPen(pg.mkPen(color=c["graph_average"], width=2, style=Qt.PenStyle.DashLine))
        self.line_low.setPen(pg.mkPen(color=c["graph_low"], width=1, style=Qt.PenStyle.DotLine))
        self.line_disc.setPen(pg.mkPen(color=c["graph_disc"], width=1, style=Qt.PenStyle.DotLine))

    def _on_graph_window_changed(self, value: int):
        """Save graph window to config when spinner changes."""
        self.cfg.set("graph", "history_seconds", value)
        self.cfg.save()

    def _on_log_toggle(self, enabled: bool):
        """Toggle CSV logging from dashboard."""
        self.cfg.set("logging", "enabled", enabled)
        self.cfg.save()
        self._update_log_btn(enabled)

    def _update_log_btn(self, enabled: bool):
        if enabled:
            self.btn_log_toggle.setText("CSV log: On")
            self.btn_log_toggle.setStyleSheet(
                "background-color: #3ec45c; color: white; border: none; "
                "border-radius: 4px; padding: 7px 12px;"
            )
        else:
            self.btn_log_toggle.setText("CSV log: Off")
            self.btn_log_toggle.setStyleSheet("")
