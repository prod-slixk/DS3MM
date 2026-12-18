"""Profiles tab: create / edit / delete / duplicate / set active / launch. Thin over core.profiles."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..core.config import ConfigError
from ..core.modengine import ModEngineError, prepare_launch, save_rule_problem, start
from ..core.profiles import Profile, ProfileError
from ..core.saves import SaveError, SwapRecordError
from . import dialogs

_ROLE = Qt.ItemDataRole.UserRole
_NO_SLOT = "(don't change the save)"


class ProfileDialog(QDialog):
    """Edit one profile. Does not validate: the store does, and the tab reopens this on error."""

    def __init__(self, profile: Profile, slots: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit profile")
        self.resize(560, 480)

        self.name_edit = QLineEdit(profile.name)
        self.folders = QListWidget()
        self.folders.addItems(profile.mod_folders)
        self.offline_box = QCheckBox("Launch offline (recommended for any profile with mods)")
        self.offline_box.setChecked(profile.offline)
        self.slot_box = QComboBox()
        self.slot_box.addItem(_NO_SLOT, None)
        for s in slots:
            self.slot_box.addItem(s, s)
        if profile.save_slot is not None and profile.save_slot not in slots:
            self.slot_box.addItem(f"{profile.save_slot} (missing)", profile.save_slot)
        idx = self.slot_box.findData(profile.save_slot)
        self.slot_box.setCurrentIndex(max(idx, 0))
        self.notes_edit = QPlainTextEdit(profile.notes)

        add_btn = QPushButton("Add folder…")
        remove_btn = QPushButton("Remove")
        up_btn = QPushButton("Up")
        down_btn = QPushButton("Down")
        add_btn.clicked.connect(self._add_folder)
        remove_btn.clicked.connect(self._remove_folder)
        up_btn.clicked.connect(lambda: self._move(-1))
        down_btn.clicked.connect(lambda: self._move(1))
        folder_buttons = QHBoxLayout()
        for b in (add_btn, remove_btn, up_btn, down_btn):
            folder_buttons.addWidget(b)
        folder_buttons.addStretch(1)
        folder_col = QVBoxLayout()
        folder_col.addWidget(self.folders)
        folder_col.addLayout(folder_buttons)

        form = QFormLayout()
        form.addRow("Name:", self.name_edit)
        form.addRow("Mod folders (load order, top first):", folder_col)
        form.addRow("", self.offline_box)
        form.addRow("Switch to save slot on launch:", self.slot_box)
        form.addRow("Notes:", self.notes_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _add_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select a mod folder")
        if path:
            self.folders.addItem(path)

    def _remove_folder(self) -> None:
        row = self.folders.currentRow()
        if row >= 0:
            self.folders.takeItem(row)

    def _move(self, delta: int) -> None:
        row = self.folders.currentRow()
        target = row + delta
        if row < 0 or not 0 <= target < self.folders.count():
            return
        item = self.folders.takeItem(row)
        self.folders.insertItem(target, item)
        self.folders.setCurrentRow(target)

    def result_profile(self) -> Profile:
        return Profile(
            name=self.name_edit.text().strip(),
            mod_folders=[self.folders.item(i).text() for i in range(self.folders.count())],
            offline=self.offline_box.isChecked(),
            save_slot=self.slot_box.currentData(),
            notes=self.notes_edit.toPlainText(),
        )


class ProfilesTab(QWidget):
    status = Signal(str)
    changed = Signal()  # profiles, active profile or live slot changed

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.list = QListWidget()
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.rule_label = QLabel()  # the save rule, shown while the selected profile breaks it
        self.rule_label.setWordWrap(True)
        self.rule_label.setTextFormat(Qt.TextFormat.PlainText)
        self.rule_label.setStyleSheet("QLabel { color: #b3261e; font-weight: bold; }")
        self.rule_label.hide()

        self.new_btn = QPushButton("New…")
        self.edit_btn = QPushButton("Edit…")
        self.dup_btn = QPushButton("Duplicate")
        self.del_btn = QPushButton("Delete…")
        self.active_btn = QPushButton("Set active")
        self.launch_btn = QPushButton("Launch")

        row = QHBoxLayout()
        for b in (self.new_btn, self.edit_btn, self.dup_btn, self.del_btn, self.active_btn):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(self.launch_btn)

        layout = QVBoxLayout(self)
        layout.addWidget(self.list, 1)
        layout.addWidget(self.detail)
        layout.addWidget(self.rule_label)
        layout.addLayout(row)

        self.new_btn.clicked.connect(self.new_profile)
        self.edit_btn.clicked.connect(self.edit_profile)
        self.dup_btn.clicked.connect(self.duplicate_profile)
        self.del_btn.clicked.connect(self.delete_profile)
        self.active_btn.clicked.connect(self.set_active)
        self.launch_btn.clicked.connect(self.launch)
        self.list.itemSelectionChanged.connect(self._update_selection)
        self.list.itemDoubleClicked.connect(lambda _item: self.edit_profile())
        self.refresh()

    # ----- view -----

    def refresh(self) -> None:
        store = self.ctx.profiles
        selected = self.selected_name()
        self.list.clear()
        for p in store.list_profiles():
            label = p.name
            if p.name == self.ctx.settings.active_profile:
                label += "   ← active"
            if p.missing_folders():
                label += "   ⚠ missing folder(s)"
            item = QListWidgetItem(label)
            item.setData(_ROLE, p.name)
            self.list.addItem(item)
            if p.name == selected:
                self.list.setCurrentItem(item)
        self._update_selection()

    def selected_name(self) -> str | None:
        item = self.list.currentItem()
        return None if item is None else item.data(_ROLE)

    def _update_selection(self) -> None:
        name = self.selected_name()
        have = name is not None
        for b in (self.edit_btn, self.dup_btn, self.del_btn, self.active_btn, self.launch_btn):
            b.setEnabled(have)
        self._show_rule_problem(None)
        if not have:
            broken = len(self.ctx.profiles.broken)
            self.detail.setText(
                f"{broken} unreadable profile file(s) were skipped." if broken else "No profile selected."
            )
            return
        try:
            p = self.ctx.profiles.get(name)
        except ProfileError as exc:
            self.detail.setText(f"⚠ {exc}")
            return
        self._show_rule_problem(save_rule_problem(p))
        lines = [
            f"Mods: {len(p.mod_folders)}   Mode: {'offline' if p.offline else 'ONLINE'}   "
            f"Save slot: {p.save_slot or 'unchanged'}",
        ]
        lines += [f"  ⚠ missing: {f}" for f in p.missing_folders()]
        if p.notes.strip():
            lines.append(p.notes.strip())
        self.detail.setText("\n".join(lines))

    def _show_rule_problem(self, problem: str | None) -> None:
        """Show why the selected profile can't launch under the save rule (launch refuses it too)."""
        self.rule_label.setText(f"⚠ {problem}" if problem else "")
        self.rule_label.setVisible(bool(problem))

    # ----- CRUD -----

    def _slots(self) -> list[str]:
        try:
            return self.ctx.saves.list_slots()
        except SaveError:
            return []

    def _edit_loop(self, profile: Profile, apply) -> Profile | None:
        """Show the dialog until the store accepts the profile or the user cancels."""
        while True:
            dlg = ProfileDialog(profile, self._slots(), self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            profile = dlg.result_profile()
            try:
                apply(profile)
            except ProfileError as exc:
                dialogs.show_error(self, "Cannot save profile", str(exc))
                continue
            return profile

    def new_profile(self) -> None:
        saved = self._edit_loop(Profile(name=""), self.ctx.profiles.create)
        if saved is not None:
            self.status.emit(f"Created profile '{saved.name}'.")
            self.refresh()
            self.changed.emit()

    def edit_profile(self) -> None:
        name = self.selected_name()
        if name is None:
            return
        try:
            original = self.ctx.profiles.get(name)
        except ProfileError as exc:
            dialogs.show_error(self, "Cannot open profile", str(exc))
            return
        saved = self._edit_loop(original, lambda p: self.ctx.profiles.update(p, original_name=name))
        if saved is not None:
            self.status.emit(f"Saved profile '{saved.name}'.")
            self.refresh()
            self.changed.emit()

    def duplicate_profile(self) -> None:
        name = self.selected_name()
        if name is None:
            return
        try:
            copy = self.ctx.profiles.duplicate(name)
        except ProfileError as exc:
            dialogs.show_error(self, "Cannot duplicate", str(exc))
            return
        self.status.emit(f"Created '{copy.name}'.")
        self.refresh()
        self.changed.emit()

    def delete_profile(self) -> None:
        name = self.selected_name()
        if name is None:
            return
        if not dialogs.confirm(
            self,
            "Delete profile",
            f"Delete profile '{name}'?\n\nOnly the profile is removed — your mod folders and saves are not touched.",
        ):
            return
        try:
            self.ctx.profiles.delete(name)
        except ProfileError as exc:
            dialogs.show_error(self, "Cannot delete", str(exc))
            return
        self.status.emit(f"Deleted profile '{name}'.")
        self.refresh()
        self.changed.emit()

    def set_active(self) -> None:
        name = self.selected_name()
        if name is None:
            return
        try:
            self.ctx.profiles.set_active(name)
        except ProfileError as exc:
            dialogs.show_error(self, "Cannot set active", str(exc))
            return
        self.status.emit(f"'{name}' is now the active profile.")
        self.refresh()
        self.changed.emit()

    # ----- launch -----

    def launch(self) -> None:
        """Write the config, optionally swap saves (confirmed), then start Mod Engine 2.

        Nothing is changed until prepare_launch has accepted the profile, and the game is
        never started if the save swap fails.
        """
        name = self.selected_name()
        if name is None:
            return
        ctx = self.ctx
        try:
            profile = ctx.profiles.get(name)
            plan = prepare_launch(profile, ctx.settings, ctx.paths)
        except (ProfileError, ModEngineError, ConfigError, OSError) as exc:
            dialogs.show_error(self, "Cannot launch", str(exc))
            return

        ctx.saves.reload_live_slot()
        current = ctx.saves.current_slot
        target = profile.save_slot
        needs_swap = target is not None and not (current and current.casefold() == target.casefold())

        lines = [f"Launch '{profile.name}' with {len(profile.mod_folders)} mod folder(s)?"]
        if needs_swap:
            lines += [
                "",
                f"The live save will be switched from '{current or 'unknown'}' to '{target}'.",
                "A backup is taken first and your current save is stored back into its slot.",
            ]
        if plan.warnings:
            lines += [""] + [f"⚠ {w}" for w in plan.warnings]
        if not dialogs.confirm(self, "Launch", "\n".join(lines)):
            return

        if needs_swap:
            try:
                ctx.saves.swap_to(target)
            except SwapRecordError as exc:  # switched, but the settings write failed: do not start the game
                dialogs.show_error(
                    self, "Not launched — save switched but not recorded", f"{exc}\n\nThe game was not started."
                )
                self.changed.emit()
                return
            except SaveError as exc:
                dialogs.show_error(self, "Not launched — save switch failed", f"{exc}\n\nThe game was not started.")
                self.changed.emit()
                return
            self.changed.emit()

        try:
            start(plan)
        except ModEngineError as exc:
            suffix = f"\n\nThe live save was already switched to '{target}'." if needs_swap else ""
            dialogs.show_error(self, "Could not start Mod Engine 2", f"{exc}{suffix}")
            return
        self.status.emit(f"Launched '{profile.name}'.")
