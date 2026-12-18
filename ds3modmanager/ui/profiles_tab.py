"""Profiles page: create / edit / delete / duplicate / set active / launch. Thin over core.profiles.

The bonfire shows whether the selected profile can launch: the same checks as a real launch, without writing.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..core import library, modfiles
from ..core.config import ConfigError
from ..core.modengine import (
    LOADER_NAMES,
    LaunchPlan,
    ModEngineError,
    launch_problem,
    log_tail,
    prepare_launch,
    save_rule_problem,
    start,
)
from ..core.modfiles import ModContentError
from ..core.profiles import LOADER_ME2, LOADER_ME3, Profile, ProfileError
from ..core.saves import SaveError, SwapRecordError
from . import dialogs, theme
from .chrome import PAGE_MARGINS, Bonfire, NameDelegate, Page, tidy
from .mods_tab import KIND_LABELS

_ROLE = Qt.ItemDataRole.UserRole
_NO_SLOT = "(don't change the save)"
LOADER_CHOICES = ((LOADER_ME3, "me3 (recommended)"), (LOADER_ME2, "Mod Engine 2 (backup)"))
LOADER_HINTS = {
    LOADER_ME3: "me3 loads game-file mods and DLL mods, and blocks online play while the box below is ticked.",
    LOADER_ME2: "Mod Engine 2 loads game-file mods only. It can't block online play: set the game to offline in its own menu.",
}
NO_PROFILES = "Create a profile, add your mods to it, then launch the game from here."
LIST_WIDTH = 220
WATCH_INTERVAL_MS = 500
WATCH_CHECKS = 40  # 20 seconds: long enough to see me3 fail to start the game


def online_fact(profile: Profile) -> tuple[str, bool]:
    """What happens to online play under ``profile``, and whether that needs attention."""
    if not profile.offline:
        return "Allowed", bool(profile.mod_folders)
    if profile.loader == LOADER_ME3:
        return "Blocked", False
    return "Not blocked, set the game to offline", bool(profile.mod_folders)


def kind_of(folder: Path) -> str:
    """The kind of a mod folder that is not in the mod library."""
    if not folder.is_dir():
        return "Missing"
    try:
        return KIND_LABELS["loose" if modfiles.read_mod(folder).packages else "dll"]
    except ModContentError:
        return "Needs a look"


class ProfileDialog(QDialog):
    """Edit one profile. Does not validate: the store does, and the tab reopens this on error."""

    def __init__(self, profile: Profile, slots: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit profile")
        self.resize(660, 600)

        self.name_edit = QLineEdit(profile.name)
        self.folders = QListWidget()
        self.folders.addItems(profile.mod_folders)
        self.folders.setTextElideMode(Qt.TextElideMode.ElideLeft)  # the mod's name is at the end of the path
        self.folders.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.loader_box = QComboBox()
        for value, label in LOADER_CHOICES:
            self.loader_box.addItem(label, value)
        self.loader_box.setCurrentIndex(max(self.loader_box.findData(profile.loader), 0))
        self.loader_hint = theme.heading(role="quiet")
        self.loader_hint.setWordWrap(True)
        self.loader_box.currentIndexChanged.connect(self._show_loader_hint)
        self._show_loader_hint()
        self.offline_box = QCheckBox("Play offline (recommended for any profile with mods)")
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
        form.addRow("Mods (the top one wins):", folder_col)
        form.addRow("Mod loader:", self.loader_box)
        form.addRow("", self.loader_hint)
        form.addRow("", self.offline_box)
        form.addRow("Switch to save slot on launch:", self.slot_box)
        form.addRow("Notes:", self.notes_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _show_loader_hint(self) -> None:
        self.loader_hint.setText(LOADER_HINTS[self.loader_box.currentData()])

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
            loader=self.loader_box.currentData(),
        )


class ProfilesTab(Page):
    status = Signal(str)
    changed = Signal()  # profiles, active profile or live slot changed

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._running: Any = None  # the last started loader process, kept while it is watched
        self._watch_timer: QTimer | None = None

        self.list = QListWidget()
        self.list.setObjectName("profiles")
        self.list.setAccessibleName("Profiles")
        self.list.setFixedWidth(LIST_WIDTH)
        self.list.setItemDelegate(NameDelegate(self.list))
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.new_btn = QPushButton("New…")
        self.dup_btn = QPushButton("Duplicate")
        list_buttons = QHBoxLayout()
        list_buttons.addWidget(self.new_btn)
        list_buttons.addWidget(self.dup_btn)
        list_buttons.addStretch(1)
        left = QVBoxLayout()
        left.addWidget(theme.heading("Profiles", "section"))
        left.addWidget(theme.rule())
        left.addSpacing(6)
        left.addWidget(self.list, 1)
        left.addLayout(list_buttons)

        # the selected profile
        self.title = theme.heading()
        self.title.setWordWrap(True)
        self.active_btn = QPushButton("Set active")
        self.edit_btn = QPushButton("Edit…")
        self.del_btn = QPushButton("Delete…")
        top = QHBoxLayout()
        top.addWidget(self.title, 1)
        for button in (self.active_btn, self.edit_btn, self.del_btn):
            top.addWidget(button)

        self.loader_value, self.online_value, self.slot_value = (theme.heading(role="") for _ in range(3))
        self.facts = QWidget()
        facts = QGridLayout(self.facts)
        facts.setContentsMargins(0, 0, 0, 0)
        facts.setHorizontalSpacing(22)
        facts.setVerticalSpacing(7)
        rows = (("Mod loader", self.loader_value), ("Online play", self.online_value), ("Save slot", self.slot_value))
        for row, (name, value) in enumerate(rows):
            facts.addWidget(theme.heading(name, "quiet"), row, 0)
            facts.addWidget(value, row, 1)
        facts.setColumnStretch(1, 1)

        self.mods_table = tidy(QTableWidget(0, 2))
        self.mods_table.setHorizontalHeaderLabels(["Mods, the top one wins", "Kind"])
        self.mods_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.mods_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.mods_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header = self.mods_table.horizontalHeader()
        header.setSectionsClickable(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.detail = theme.heading(role="quiet")  # notes, or why there is nothing to show
        self.detail.setWordWrap(True)
        self.rule_label = theme.heading(role="problem")  # why the selected profile can't launch
        self.rule_label.setWordWrap(True)
        self.rule_label.hide()
        info = QVBoxLayout()
        info.addWidget(self.facts)
        info.addSpacing(12)
        info.addWidget(self.mods_table, 1)
        info.addWidget(self.detail)
        info.addWidget(self.rule_label)

        self.bonfire = Bonfire()
        self.state_label = theme.heading(role="cold")
        self.state_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.launch_btn = QPushButton("Launch")
        self.launch_btn.setObjectName("launch")
        hearth = QVBoxLayout()
        hearth.setSpacing(2)
        hearth.addStretch(1)
        hearth.addWidget(self.bonfire)
        hearth.addWidget(self.state_label)
        hearth.addSpacing(10)
        hearth.addWidget(self.launch_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        body = QHBoxLayout()
        body.addLayout(info, 1)
        body.addSpacing(18)
        body.addLayout(hearth)
        right = QVBoxLayout()
        right.addLayout(top)
        right.addWidget(theme.rule())
        right.addSpacing(10)
        right.addLayout(body, 1)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(*PAGE_MARGINS)
        layout.addLayout(left)
        layout.addSpacing(28)
        layout.addLayout(right, 1)

        self.new_btn.clicked.connect(self.new_profile)
        self.edit_btn.clicked.connect(self.edit_profile)
        self.dup_btn.clicked.connect(self.duplicate_profile)
        self.del_btn.clicked.connect(self.delete_profile)
        self.active_btn.clicked.connect(self.set_active)
        self.launch_btn.clicked.connect(self.launch)
        self.list.itemSelectionChanged.connect(self.recheck)
        self.list.itemDoubleClicked.connect(lambda _item: self.edit_profile())
        self.refresh()

    # ----- view -----

    def refresh(self, select: str | None = None) -> None:
        """Re-read the profiles and select ``select``, or keep the selection; with none, the active profile or the first."""
        active = self.ctx.settings.active_profile
        wanted = select or self.selected_name()
        profiles = self.ctx.profiles.list_profiles()
        names = [p.name for p in profiles]
        if wanted not in names:
            wanted = active if active in names else next(iter(names), None)
        with QSignalBlocker(self.list):  # one check at the end, not one per row
            self.list.clear()
            for p in profiles:
                tags = ["active"] if p.name == active else []
                if p.missing_folders():
                    tags.append("missing folder(s)")
                item = QListWidgetItem("\n".join([p.name, ", ".join(tags)]) if tags else p.name)
                item.setToolTip(theme.tooltip(p.name))
                item.setData(_ROLE, p.name)
                self.list.addItem(item)
                if p.name == wanted:
                    self.list.setCurrentItem(item)
        self.recheck()

    def selected_name(self) -> str | None:
        item = self.list.currentItem()
        return None if item is None else item.data(_ROLE)

    def recheck(self) -> None:
        """Show the selected profile and whether it can launch right now (only reads; nothing is written)."""
        name = self.selected_name()
        for b in (self.edit_btn, self.dup_btn, self.del_btn, self.active_btn):
            b.setEnabled(name is not None)
        if name is None:
            broken = len(self.ctx.profiles.broken)
            self._show_nothing("No profiles yet", f"{broken} unreadable profile file(s) were skipped." if broken else NO_PROFILES,
                               "Create a profile first")
            return
        try:
            p = self.ctx.profiles.get(name)
        except ProfileError as exc:
            self._show_nothing(name, f"⚠ {exc}", "This profile can't be read")
            return
        self.title.setText(p.name)
        self.facts.show()
        self.mods_table.show()
        self.loader_value.setText(LOADER_NAMES[p.loader])
        self._show_fact(self.online_value, *online_fact(p))
        self._show_fact(self.slot_value, p.save_slot or ("None chosen" if p.mod_folders else "Not changed"),
                        save_rule_problem(p) is not None)
        self._fill_mods(p)
        self.detail.setText(p.notes.strip())
        self.detail.setVisible(bool(p.notes.strip()))
        self._show_state(launch_problem(p, self.ctx.settings, self.ctx.paths))

    def _show_nothing(self, title: str, text: str, hint: str) -> None:
        self.title.setText(title)
        self.facts.hide()
        self.mods_table.hide()
        self.detail.setText(text)
        self.detail.show()
        self._show_state(None, hint)

    @staticmethod
    def _show_fact(label: QLabel, text: str, problem: bool) -> None:
        label.setText(text)
        theme.set_role(label, "problem" if problem else "")

    def _show_state(self, problem: ModEngineError | None, hint: str = "") -> None:
        """Light the bonfire and enable Launch if nothing blocks the profile, or say what does."""
        hint = problem.hint if problem is not None else hint
        ready = not hint
        self.bonfire.set_lit(ready)
        self.set_warm(ready)
        self.launch_btn.setEnabled(ready)
        self.state_label.setText(hint or "Ready to launch")
        theme.set_role(self.state_label, "ready" if ready else "cold")
        self.rule_label.setText(f"⚠ {problem}" if problem is not None else "")
        self.rule_label.setVisible(problem is not None)

    def _fill_mods(self, profile: Profile) -> None:
        try:
            installed = {os.path.normcase(mod.path): mod
                         for mod in library.list_installed(self.ctx.settings.effective_mods_dir(self.ctx.paths))}
        except OSError:
            installed = {}
        self.mods_table.setRowCount(len(profile.mod_folders))
        for row, folder in enumerate(profile.mod_folders):
            path = Path(folder)
            mod = installed.get(os.path.normcase(path))
            name = f"{mod.name} {mod.version}".strip() if mod is not None and mod.name else path.name or folder
            for column, text in enumerate((name, KIND_LABELS.get(mod.kind, "") if mod is not None else kind_of(path))):
                item = QTableWidgetItem(text)
                item.setToolTip(theme.tooltip(folder))
                self.mods_table.setItem(row, column, item)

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
            self.refresh(saved.name)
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
            self.refresh(saved.name)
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
        self.refresh(copy.name)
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
        """Write the config, optionally swap saves (confirmed), then start the profile's mod loader.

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

        count = len(profile.mod_folders)
        lines = [f"Launch '{profile.name}' with {count} mod{'' if count == 1 else 's'} through {plan.loader_name}?"]
        if needs_swap:
            lines += [
                "",
                f"The live save will be switched from '{current or 'unknown'}' to '{target}'.",
                "A backup is taken first and your current save is stored back into its slot.",
            ]
        if plan.notes:
            lines += [""] + plan.notes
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
            process = start(plan)
        except ModEngineError as exc:
            suffix = f"\n\nThe live save was already switched to '{target}'." if needs_swap else ""
            dialogs.show_error(self, f"Could not start {plan.loader_name}", f"{exc}{suffix}")
            return
        self.status.emit(f"Launched '{profile.name}'.")
        self._watch(process, plan)

    def _watch(self, process: Any, plan: LaunchPlan) -> None:
        """Tell the user if me3 stops with an error just after the start (it normally runs until the game exits)."""
        if plan.log_path is None or not hasattr(process, "poll"):
            return
        if self._watch_timer is not None:
            self._watch_timer.stop()
        self._running = process
        timer = QTimer(self)
        timer.setInterval(WATCH_INTERVAL_MS)
        left = [WATCH_CHECKS]

        def check() -> None:
            left[0] -= 1
            code = process.poll()
            if code is None and left[0] > 0:
                return
            timer.stop()
            if code:
                self._loader_stopped(code, plan)

        timer.timeout.connect(check)
        timer.start()
        self._watch_timer = timer

    def _loader_stopped(self, code: int, plan: LaunchPlan) -> None:
        tail = log_tail(plan)
        said = f"\n\nThe last thing it said:\n{tail}" if tail else ""
        dialogs.show_error(self, f"{plan.loader_name} stopped",
                           f"{plan.loader_name} stopped with an error (code {code}), so the game may not have started."
                           f"{said}\n\nFull log: {plan.log_path}")
