"""
Presets tab: save, load, import, export configuration presets.
"""
from datetime import datetime
from pathlib import Path
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QLabel,
    QPushButton, QListWidget, QListWidgetItem, QLineEdit, QFileDialog, QMessageBox,
)
from PyQt6.QtCore import Qt, pyqtSignal


class PresetsTab(QWidget):
    preset_loaded = pyqtSignal()

    def __init__(self, config_manager, parent=None):
        super().__init__(parent)
        self.cfg = config_manager
        self._build_ui()
        self._refresh_list()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(16)

        # Save new preset
        save_group = QGroupBox("Save Current Settings as Preset")
        save_layout = QHBoxLayout()
        self.preset_name_input = QLineEdit()
        self.preset_name_input.setPlaceholderText("Enter preset name...")
        btn_save = QPushButton("Save Preset")
        btn_save.setProperty("accent", True)
        btn_save.clicked.connect(self._save_preset)
        save_layout.addWidget(self.preset_name_input, stretch=1)
        save_layout.addWidget(btn_save)
        save_group.setLayout(save_layout)
        layout.addWidget(save_group)

        # Preset list
        list_group = QGroupBox("Saved Presets")
        list_layout = QVBoxLayout()

        self.preset_list = QListWidget()
        self.preset_list.setMinimumHeight(200)
        self.preset_list.itemDoubleClicked.connect(lambda _item: self._load_preset())
        list_layout.addWidget(self.preset_list)
        self.empty_hint = QLabel(
            "No presets yet. A preset is a snapshot of all your settings, streams included: "
            "save one per show or venue and switch between them here."
        )
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setProperty("dim", True)
        list_layout.addWidget(self.empty_hint)

        btn_row = QHBoxLayout()
        btn_load = QPushButton("Load Selected")
        btn_load.setProperty("accent", True)
        btn_load.clicked.connect(self._load_preset)
        btn_delete = QPushButton("Delete")
        btn_delete.setProperty("danger", True)
        btn_delete.clicked.connect(self._delete_preset)

        self._selection_buttons = [btn_delete, btn_load]

        btn_row.addStretch()
        btn_row.addWidget(btn_delete)
        btn_row.addWidget(btn_load)
        list_layout.addLayout(btn_row)

        list_group.setLayout(list_layout)
        layout.addWidget(list_group)

        # Import / Export
        io_group = QGroupBox("Import / Export")
        io_layout = QHBoxLayout()
        btn_import = QPushButton("Import Preset...")
        btn_import.setToolTip("Add a preset file someone shared, or one you exported")
        btn_import.clicked.connect(self._import_preset)
        btn_export = QPushButton("Export Selected...")
        btn_export.setToolTip("Save a shareable copy: passwords, tokens and webhook URLs are left out")
        btn_export.clicked.connect(self._export_preset)
        self._selection_buttons.append(btn_export)
        self.preset_list.currentItemChanged.connect(lambda *_: self._update_buttons())
        io_layout.addWidget(btn_import)
        io_layout.addWidget(btn_export)
        io_layout.addStretch()
        io_group.setLayout(io_layout)
        layout.addWidget(io_group)

        layout.addStretch()

    def _refresh_list(self):
        self.preset_list.clear()
        names = self.cfg.list_presets()
        for name in names:
            info = self.cfg.preset_info(name)
            if info:
                when = datetime.fromtimestamp(info["modified"]).strftime("%Y-%m-%d %H:%M")
                n = len(info["streams"])
                label = (f"{name}    ({n} stream{'s' if n != 1 else ''}: "
                         f"{', '.join(info['streams'])}; saved {when})")
            else:
                label = f"{name}    (can't be read)"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self.preset_list.addItem(item)
        self.empty_hint.setVisible(not names)
        self.preset_list.setVisible(bool(names))
        self._update_buttons()

    def _update_buttons(self):
        selected = self.preset_list.currentItem() is not None
        for b in self._selection_buttons:
            b.setEnabled(selected)

    def _selected_name(self) -> str:
        item = self.preset_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else ""

    def _save_preset(self):
        name = self.preset_name_input.text().strip()
        if not name:
            QMessageBox.warning(self, "Save Preset", "Please enter a preset name.")
            return

        existing = self.cfg.list_presets()
        if name in existing:
            reply = QMessageBox.question(
                self, "Overwrite Preset",
                f"Preset '{name}' already exists. Overwrite?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        # Errors are reported instead of raised: an exception escaping a Qt
        # slot closes the whole app in PyQt6 (e.g. a "/" in the preset name).
        if not self.cfg.save_preset(name):
            QMessageBox.warning(self, "Save Preset", f"Preset not saved:\n{self.cfg.save_error}")
            return
        self._refresh_list()
        self.preset_name_input.clear()
        QMessageBox.information(
            self, "Preset Saved",
            f"Preset '{name}' saved. It holds the settings in effect now; "
            "unapplied changes on the Settings tab aren't included.")

    def _load_preset(self):
        name = self._selected_name()
        if not name:
            QMessageBox.information(self, "Load Preset", "Select a preset to load.")
            return
        info = self.cfg.preset_info(name)
        now = ", ".join(st.get("name", "Stream") for st in self.cfg.streams())
        then = ", ".join(info.get("streams", [])) or "unknown"
        reply = QMessageBox.question(
            self, "Load Preset",
            f"Load preset '{name}'?\n\n"
            f"It replaces all your settings, including the list of streams.\n"
            f"Streams now: {now}\nStreams in the preset: {then}\n\n"
            "Passwords, tokens and webhook URLs the preset leaves blank keep your current values.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            if self.cfg.load_preset(name):
                self.preset_loaded.emit()
            else:
                QMessageBox.warning(self, "Load Preset", f"Preset '{name}' couldn't be read.")

    def _delete_preset(self):
        name = self._selected_name()
        if not name:
            return
        reply = QMessageBox.question(
            self, "Delete Preset",
            f"Delete preset '{name}'? This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.cfg.delete_preset(name)
            except OSError as e:
                QMessageBox.warning(self, "Delete Preset", f"Could not delete preset:\n{e}")
            self._refresh_list()

    def _import_preset(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Preset", "", "JSON Files (*.json)"
        )
        if path:
            name = Path(path).stem
            if name in self.cfg.list_presets():
                reply = QMessageBox.question(
                    self, "Import Preset", f"A preset named '{name}' already exists. Replace it?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
            try:
                self.cfg.import_preset(path, name)
            except (OSError, ValueError) as e:
                QMessageBox.warning(self, "Import Preset", f"Could not import preset:\n{e}")
                return
            self._refresh_list()
            QMessageBox.information(self, "Import Preset",
                                    f"Imported as '{name}'. Load it to use it.")

    def _export_preset(self):
        name = self._selected_name()
        if not name:
            QMessageBox.information(self, "Export Preset", "Select a preset to export.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Preset", f"{name}.json", "JSON Files (*.json)"
        )
        if path:
            try:
                self.cfg.export_preset(name, path)
            except OSError as e:
                QMessageBox.warning(self, "Export Preset", f"Could not export preset:\n{e}")
                return
            QMessageBox.information(
                self, "Exported",
                f"Preset '{name}' exported. Passwords, tokens and webhook URLs are left out, "
                "so it's safe to share; whoever loads it keeps their own.",
            )
