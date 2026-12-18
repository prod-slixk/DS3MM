"""Saves tab: live-slot indicator, backups, slot switching and restore. Thin over core.saves."""
from __future__ import annotations

import html
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QWidget,
)

from ..context import AppContext
from ..core.saves import RESERVED_SLOTS, SaveError, SwapRecordError
from . import dialogs, theme
from .chrome import Page, section

_ROLE = Qt.ItemDataRole.UserRole


class SavesTab(Page):
    status = Signal(str)
    changed = Signal()  # slots, backups or the live slot changed

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx

        self.live_label = QLabel()
        self.live_label.setWordWrap(True)
        self.live_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.slot_label = QLabel()
        self.slot_label.setTextFormat(Qt.TextFormat.RichText)
        self.setup_label = QLabel(
            "Slots are not set up yet. Setting up takes a backup, then copies your current live save into "
            "'vanilla' and 'modded'."
        )
        self.setup_label.setWordWrap(True)
        self.setup_btn = QPushButton("Set up vanilla && modded slots…")

        self.slots_list = QListWidget()
        self.slots_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.backups_list = QListWidget()
        self.backups_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

        self.backup_btn = QPushButton("Back up now")
        self.open_btn = QPushButton("Open save folder")
        self.new_slot_btn = QPushButton("New slot from live save…")
        self.switch_btn = QPushButton("Switch to selected slot…")
        self.restore_btn = QPushButton("Restore selected backup…")
        self.open_backups_btn = QPushButton("Open backup folder")

        slots_box, slots_layout = section("Save slots")
        slots_layout.addWidget(theme.heading("Switching takes a backup first.", "quiet"))
        slots_layout.addWidget(self.slots_list)
        row = QHBoxLayout()
        row.addWidget(self.switch_btn)
        row.addWidget(self.new_slot_btn)
        row.addStretch(1)
        slots_layout.addLayout(row)

        backups_box, backups_layout = section("Backups")
        backups_layout.addWidget(theme.heading("Newest first. This app never deletes them.", "quiet"))
        backups_layout.addWidget(self.backups_list)
        backups_layout.addWidget(self.restore_btn, 0, Qt.AlignmentFlag.AlignLeft)

        layout = self.page_layout("Saves", self.backup_btn, self.open_btn, self.open_backups_btn)
        theme.set_role(self.live_label, "quiet")
        layout.addWidget(self.slot_label)
        layout.addWidget(self.live_label)
        layout.addWidget(self.setup_label)
        layout.addWidget(self.setup_btn, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addSpacing(12)
        columns = QHBoxLayout()
        columns.setSpacing(28)
        columns.addWidget(slots_box, 1)
        columns.addWidget(backups_box, 1)
        layout.addLayout(columns, 1)

        self.setup_btn.clicked.connect(self.setup_slots)
        self.backup_btn.clicked.connect(self.backup_now)
        self.open_btn.clicked.connect(self.open_save_folder)
        self.open_backups_btn.clicked.connect(self.open_backup_folder)
        self.new_slot_btn.clicked.connect(self.new_slot)
        self.switch_btn.clicked.connect(self.switch)
        self.restore_btn.clicked.connect(self.restore)
        self.slots_list.itemSelectionChanged.connect(self._update_buttons)
        self.backups_list.itemSelectionChanged.connect(self._update_buttons)
        self.refresh()

    # ----- view -----

    def refresh(self) -> None:
        saves = self.ctx.saves
        saves.reload_live_slot()  # another window may have switched slots since we last looked
        have_live = False
        try:
            live = saves.find_live_save()
            have_live = live is not None
            self.live_label.setText(f"Live save: {live}" if live else f"No live save file found in {saves.live_dir()}")
        except SaveError as exc:
            self.live_label.setText(f"⚠ {exc}")
        current = saves.current_slot
        if current:
            self.slot_label.setText(f"Live save currently belongs to slot: <b>{html.escape(current)}</b>")
        else:
            self.slot_label.setText("Live save is <b>not linked to a slot yet</b>.")

        self.slots_list.clear()
        for name in saves.list_slots():
            is_live = current is not None and name.casefold() == current.casefold()
            item = QListWidgetItem(f"{name}   ← live" if is_live else name)
            item.setData(_ROLE, name)
            self.slots_list.addItem(item)

        self.backups_list.clear()
        for b in saves.list_backups():
            item = QListWidgetItem(f"{b.created:%Y-%m-%d %H:%M:%S}   {b.reason}   {b.size / 1024:.0f} KB")
            item.setData(_ROLE, str(b.path))
            self.backups_list.addItem(item)

        needs_setup = have_live and any(saves.slot_file(n) is None for n in RESERVED_SLOTS)
        self.setup_label.setVisible(needs_setup)
        self.setup_btn.setVisible(needs_setup)
        for b in (self.backup_btn, self.new_slot_btn):
            b.setEnabled(have_live)
        self._update_buttons()

    def _update_buttons(self) -> None:
        self.switch_btn.setEnabled(self.slots_list.currentItem() is not None)
        self.restore_btn.setEnabled(self.backups_list.currentItem() is not None)

    # ----- actions -----

    def setup_slots(self) -> None:
        if not dialogs.confirm(
            self,
            "Set up slots",
            "Take a backup of your live save, then copy it into the 'vanilla' and 'modded' slots?\n\n"
            "Both slots start as copies of what you have now.",
        ):
            return
        try:
            created = self.ctx.saves.seed_slots()
        except SwapRecordError as exc:  # the slots were created; only the settings write failed
            dialogs.show_error(self, "Slots set up, but not recorded", str(exc))
            self.refresh()
            self.changed.emit()
            return
        except SaveError as exc:
            dialogs.show_error(self, "Could not set up slots", str(exc))
            return
        self.status.emit(f"Created slots: {', '.join(created)}." if created else "Slots were already set up.")
        self.refresh()
        self.changed.emit()

    def backup_now(self) -> None:
        try:
            info = self.ctx.saves.backup_live("manual")
        except SaveError as exc:
            dialogs.show_error(self, "Backup failed", str(exc))
            return
        self.status.emit(f"Backed up to {info.path.name}")
        self.refresh()
        self.changed.emit()

    def new_slot(self) -> None:
        name, ok = QInputDialog.getText(self, "New slot", "Name for the new slot (a copy of the live save):")
        if not ok or not name.strip():
            return
        try:
            self.ctx.saves.create_slot(name.strip())
        except SaveError as exc:
            dialogs.show_error(self, "Could not create slot", str(exc))
            return
        self.status.emit(f"Created slot '{name.strip()}'.")
        self.refresh()
        self.changed.emit()

    def switch(self) -> None:
        item = self.slots_list.currentItem()
        if item is None:
            return
        target = item.data(_ROLE)
        self.ctx.saves.reload_live_slot()
        current = self.ctx.saves.current_slot
        if current and current.casefold() == target.casefold():
            dialogs.show_info(self, "Already live", f"Slot '{target}' is already the live save.")
            return
        saved_back = (
            f"Your in-progress play is saved back into '{current}'."
            if current
            else "The current live save is not linked to a slot, so it is kept as a backup only."
        )
        if not dialogs.confirm(
            self,
            "Switch live save",
            f"Switch the live save\n\n    from: {current or 'unknown'}\n    to:    {target}\n\n"
            f"A backup of your current live save is taken first. {saved_back}\n\n"
            "Make sure Dark Souls III is closed. Continue?",
        ):
            return
        try:
            result = self.ctx.saves.swap_to(target)
        except SwapRecordError as exc:  # the live save WAS switched; only the settings write failed
            dialogs.show_error(self, "Save switched, but not recorded", str(exc))
            self.refresh()
            self.changed.emit()
            return
        except SaveError as exc:
            dialogs.show_error(self, "Switch failed — live save untouched", str(exc))
            return
        note = " The live save was empty, so it was not stored into its old slot." if result.store_back_skipped else ""
        self.status.emit(
            f"Live save is now '{result.target}'. Backup: {result.backup.path.name if result.backup else 'none needed'}.{note}"
        )
        self.refresh()
        self.changed.emit()

    def restore(self) -> None:
        item = self.backups_list.currentItem()
        if item is None:
            return
        path = Path(item.data(_ROLE))
        if not dialogs.confirm(
            self,
            "Restore backup",
            f"Replace the live save with this backup?\n\n    {item.text()}\n\n"
            "Your current live save is backed up first. Make sure Dark Souls III is closed.",
        ):
            return
        try:
            self.ctx.saves.restore_backup(path)
        except SaveError as exc:
            dialogs.show_error(self, "Restore failed — live save untouched", str(exc))
            return
        self.status.emit(f"Restored {path.name}")
        self.refresh()
        self.changed.emit()

    def open_save_folder(self) -> None:
        try:
            folder = self.ctx.saves.live_dir()
        except SaveError as exc:
            dialogs.show_error(self, "Save folder not found", str(exc))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def open_backup_folder(self) -> None:
        folder = self.ctx.saves.backups_dir
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
