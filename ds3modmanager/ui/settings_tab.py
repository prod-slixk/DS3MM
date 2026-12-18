"""Settings tab: game folder, Mod Engine 2 launcher, backup folder, SteamID64 override."""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..core.config import ConfigError, detect_game_path, detect_steam_id, save_settings, validate_backup_dir
from . import dialogs


class SettingsTab(QWidget):
    settings_changed = Signal()
    status = Signal(str)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.game_edit = QLineEdit()
        self.me2_edit = QLineEdit()
        self.backup_edit = QLineEdit()
        self.steam_edit = QLineEdit()
        self.detected_label = QLabel()
        self.game_edit.setPlaceholderText(r"...\steamapps\common\DARK SOULS III\Game")
        self.me2_edit.setPlaceholderText("modengine2_launcher.exe")
        self.backup_edit.setPlaceholderText("Leave blank to use the default backup folder")
        self.steam_edit.setPlaceholderText("Leave blank to auto-detect")

        form = QFormLayout()
        form.addRow("Game folder:", self._row(self.game_edit, ("Browse…", self.browse_game), ("Auto-detect", self.autodetect_game)))
        form.addRow("Mod Engine 2 launcher:", self._row(self.me2_edit, ("Browse…", self.browse_me2)))
        form.addRow("Backup folder:", self._row(self.backup_edit, ("Browse…", self.browse_backup)))
        form.addRow("SteamID64 override:", self.steam_edit)
        form.addRow("Detected SteamID64:", self.detected_label)

        save_btn = QPushButton("Save settings")
        save_btn.clicked.connect(self.save)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(save_btn)
        layout.addStretch(1)
        self.refresh()

    @staticmethod
    def _row(edit: QLineEdit, *buttons: tuple[str, object]) -> QWidget:
        row = QWidget()
        box = QHBoxLayout(row)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(edit, 1)
        for label, slot in buttons:
            btn = QPushButton(label)
            btn.clicked.connect(slot)
            box.addWidget(btn)
        return row

    # ----- load / save -----

    def refresh(self) -> None:
        s = self.ctx.settings
        self.game_edit.setText(s.game_path or "")
        self.me2_edit.setText(s.me2_launcher_path or "")
        self.backup_edit.setText(s.backup_dir or "")
        self.steam_edit.setText(s.steam_id or "")
        try:
            detected = detect_steam_id(self.ctx.paths)
        except ConfigError:
            detected = None
        self.detected_label.setText(detected or "none found (has Dark Souls III been started once?)")

    def save(self) -> None:
        steam = self.steam_edit.text().strip() or None
        try:
            detect_steam_id(self.ctx.paths, override=steam)  # validates the override
        except ConfigError as exc:
            dialogs.show_error(self, "Invalid SteamID64", str(exc))
            return
        backup = self.backup_edit.text().strip() or None
        if backup is not None:
            try:
                validate_backup_dir(self.ctx.paths, backup)
            except ConfigError as exc:
                dialogs.show_error(self, "Invalid backup folder", str(exc))
                return
        s = self.ctx.settings
        s.game_path = self.game_edit.text().strip() or None
        s.me2_launcher_path = self.me2_edit.text().strip() or None
        s.backup_dir = backup
        s.steam_id = steam
        try:
            save_settings(self.ctx.paths, s)
        except OSError as exc:
            dialogs.show_error(self, "Could not save settings", str(exc))
            return
        self.status.emit("Settings saved.")
        self.settings_changed.emit()

    # ----- pickers -----

    def browse_game(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select the DARK SOULS III 'Game' folder", self.game_edit.text())
        if path:
            self.game_edit.setText(path)

    def autodetect_game(self) -> None:
        found = detect_game_path()
        if found is None:
            dialogs.show_info(self, "Not found", "Could not find Dark Souls III in any Steam library. Use Browse… instead.")
        else:
            self.game_edit.setText(str(found))

    def browse_me2(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select modengine2_launcher.exe", self.me2_edit.text(), "Executable (*.exe);;All files (*)")
        if path:
            self.me2_edit.setText(path)

    def browse_backup(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select the backup folder", self.backup_edit.text())
        if path:
            self.backup_edit.setText(path)
