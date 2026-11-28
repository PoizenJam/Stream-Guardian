"""
Log tab: event log with filters, search, colors and export.
"""
import html
from datetime import datetime
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QComboBox, QLineEdit,
    QPlainTextEdit, QFileDialog, QLabel, QCheckBox,
)

import app_log
from log_filter import FILTERS, classify, matches

TONE_COLORS = {"bad": "#d94848", "good": "#2f9e50"}


class LogTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._max_lines = 5000
        # (time, message, info): kept so filters and the timestamp toggle can re-render
        self._entries = []
        self._shown_count = 0
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        ctrl_row = QHBoxLayout()
        self.cmb_kind = QComboBox()
        self.cmb_kind.addItems(FILTERS)
        self.cmb_kind.setToolTip("Show every line, only problems, or only state changes and OBS actions")
        self.cmb_stream = QComboBox()
        self.cmb_stream.addItem("All streams", "")
        self.cmb_stream.setVisible(False)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search")
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(220)
        self.chk_autoscroll = QCheckBox("Auto-scroll")
        self.chk_autoscroll.setChecked(True)
        self.chk_timestamps = QCheckBox("Timestamps")
        self.chk_timestamps.setChecked(True)

        btn_clear = QPushButton("Clear Log")
        btn_clear.clicked.connect(self._clear)
        btn_export = QPushButton("Export Log...")
        btn_export.clicked.connect(self._export)

        for w in (self.cmb_kind, self.cmb_stream, self.search, self.chk_autoscroll, self.chk_timestamps):
            ctrl_row.addWidget(w)
        ctrl_row.addStretch()
        ctrl_row.addWidget(btn_clear)
        ctrl_row.addWidget(btn_export)
        layout.addLayout(ctrl_row)

        self.log_text = QPlainTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumBlockCount(self._max_lines)
        layout.addWidget(self.log_text)

        self._line_count = QLabel("0 entries")
        self._line_count.setProperty("dim", True)
        layout.addWidget(self._line_count)

        self.cmb_kind.currentIndexChanged.connect(self._rerender)
        self.cmb_stream.currentIndexChanged.connect(self._rerender)
        self.search.textChanged.connect(self._rerender)
        self.chk_timestamps.toggled.connect(self._rerender)

    def set_streams(self, names: list):
        """Offer a per-stream filter when there are 2+ streams."""
        current = self.cmb_stream.currentData()
        self.cmb_stream.blockSignals(True)
        self.cmb_stream.clear()
        self.cmb_stream.addItem("All streams", "")
        for name in names:
            self.cmb_stream.addItem(name, name)
        idx = self.cmb_stream.findData(current)
        self.cmb_stream.setCurrentIndex(max(idx, 0))
        self.cmb_stream.blockSignals(False)
        self.cmb_stream.setVisible(len(names) > 1)
        if idx < 0 and current:
            self._rerender()

    def append(self, message: str):
        # Every line also goes to the rolling log file (with full date/time)
        app_log.write(message)
        entry = (datetime.now(), message, classify(message))
        self._entries.append(entry)
        if len(self._entries) > self._max_lines:
            del self._entries[: len(self._entries) - self._max_lines]
        if self._shown(entry):
            self._shown_count = min(self._shown_count + 1, self._max_lines)
            self.log_text.appendHtml(self._format(entry))
            if self.chk_autoscroll.isChecked():
                bar = self.log_text.verticalScrollBar()
                bar.setValue(bar.maximum())
        self._update_count()

    def _shown(self, entry) -> bool:
        _, message, info = entry
        return matches(info, message, self.cmb_kind.currentText(),
                       self.cmb_stream.currentData() or "", self.search.text().strip())

    def _format(self, entry) -> str:
        ts, message, info = entry
        text = (f"[{ts.strftime('%H:%M:%S')}] " if self.chk_timestamps.isChecked() else "") + message
        text = html.escape(text)
        color = TONE_COLORS.get(info["tone"])
        # white-space: pre keeps runs of spaces that HTML would collapse
        style = "white-space: pre;" + (f" color: {color};" if color else "")
        return f'<span style="{style}">{text}</span>'

    def _rerender(self, *_):
        self.log_text.clear()
        self.log_text.setUpdatesEnabled(False)
        self._shown_count = 0
        for e in self._entries:
            if self._shown(e):
                self.log_text.appendHtml(self._format(e))
                self._shown_count += 1
        self.log_text.setUpdatesEnabled(True)
        self.log_text.verticalScrollBar().setValue(self.log_text.verticalScrollBar().maximum())
        self._update_count()

    def _update_count(self):
        total, shown = len(self._entries), self._shown_count
        self._line_count.setText(f"{total} entries" if shown == total else f"{shown} of {total} entries")

    def _clear(self):
        self._entries.clear()
        self._shown_count = 0
        self.log_text.clear()
        self._update_count()

    def _export(self):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Log", f"stream_guardian_log_{ts}.txt", "Text Files (*.txt)"
        )
        if path:
            # The full log with timestamps, whatever the current filter. UTF-8:
            # stream and scene names can hold characters cp1252 can't write.
            with open(path, "w", encoding="utf-8") as f:
                for when, message, _ in self._entries:
                    f.write(f"[{when.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
