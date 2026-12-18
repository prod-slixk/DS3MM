"""Mods tab: the download queue (Mod Manager Download links from nexusmods.com) and the mod library.

Thin over :class:`~ds3modmanager.core.download_manager.DownloadManager` and
:mod:`~ds3modmanager.core.library`. Nothing here touches the network: the manager's worker does, and
its job updates reach :meth:`ModsTab.job_changed` on the GUI thread (the main window relays them).
Every label that can show Nexus, archive or manifest text is plain text. Folders are opened in
Explorer only after checking that they are folders: a file (an installer!) is never opened.
"""
from __future__ import annotations

import ntpath
import os
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QFile, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from ..context import AppContext
from ..core import library
from ..core.config import ConfigError, validate_mods_dir
from ..core.download_manager import DownloadManagerError, JobSnapshot, JobState
from ..core.library import InstalledMod
from ..core.modengine import save_rule_problem
from ..core.nexus import mod_page_url
from ..core.profiles import LOADER_ME3, ProfileError
from . import dialogs, theme
from .chrome import Page, section, tidy
from .explore_tab import _plain_label

HOW_TO = (
    "Downloads start when you click 'Mod Manager Download' on a mod's Files tab on nexusmods.com "
    "(set this up in Settings)."
)
JOB_COLUMNS = ("Download", "State", "Progress", "Message")
LIBRARY_COLUMNS = ("Name", "Version", "Kind", "Nexus ID", "Folder", "Used in")
USED_IN_COLUMN = 5
KIND_LABELS = {"loose": "Game files", "dll": "DLL mod", "unknown": "Not a mod"}
PROFILE_KINDS = ("loose", "dll")  # what a profile can load
STATE_LABELS = {
    JobState.QUEUED: "Waiting",
    JobState.RESOLVING: "Checking",
    JobState.DOWNLOADING: "Downloading",
    JobState.EXTRACTING: "Unpacking",
    JobState.NEEDS_CHOICE: "Choose a version",
    JobState.INSTALLING: "Installing",
    JobState.INSTALLED: "Installed",
    JobState.INSTALLER_SAVED: "Installer saved (not run)",
    JobState.FAILED: "Failed",
    JobState.CANCELLED: "Cancelled",
}
UNKNOWN_NOTE = (
    "No game files or DLLs were found in this download, so it can't be added to a profile."
)
ROOT_SELF_LABEL = "(the top of the archive)"
MAX_MESSAGES = 200
_BUSY_STATES = (JobState.RESOLVING, JobState.EXTRACTING, JobState.INSTALLING)
_ROLE = Qt.ItemDataRole.UserRole


def open_url(url: QUrl | str) -> bool:
    """Open ``url`` (a web page, or a folder as a file URL) with the desktop. Tests replace this."""
    return QDesktopServices.openUrl(url if isinstance(url, QUrl) else QUrl(url))


def move_to_trash(folder: Path) -> bool:
    """Move ``folder`` to the Recycle Bin. Tests replace this."""
    result = QFile.moveToTrash(str(folder))
    return result[0] if isinstance(result, tuple) else bool(result)


def choose_root(parent: QWidget | None, candidates: Sequence[str]) -> str | None:
    """Ask which of an archive's mod folders to install; returns one of ``candidates`` or None. Tests replace this."""
    labels = [ROOT_SELF_LABEL if c == library.ROOT_SELF else c for c in candidates]
    label, ok = QInputDialog.getItem(
        parent, "Choose a version",
        "This archive contains several mod folders (for example one per version).\nChoose the one to install:",
        labels, 0, False,
    )
    if not ok or label not in labels:
        return None
    return list(candidates)[labels.index(label)]


def choose_profile(parent: QWidget | None, names: Sequence[str]) -> str | None:
    """Ask which profile to add a mod to; returns one of ``names`` or None. Tests replace this."""
    name, ok = QInputDialog.getItem(parent, "Add to profile", "Add the mod folder to this profile:", list(names), 0, False)
    return name if ok and name in names else None


def format_size(size: int) -> str:
    value = float(max(0, size))
    if value < 1024:
        return f"{int(value)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} TB"  # pragma: no cover


def progress_view(snapshot: JobSnapshot) -> tuple[int, int, int, str]:
    """``(minimum, maximum, value, text)`` for a job's progress bar; ``maximum == 0`` means busy."""
    state = snapshot.state
    if state is JobState.DOWNLOADING:
        done, total = snapshot.bytes_done, snapshot.bytes_total
        if total:
            permille = max(0, min(1000, done * 1000 // total))
            return 0, 1000, permille, f"{permille // 10}% ({format_size(done)} of {format_size(total)})"
        return 0, 0, 0, format_size(done)
    if state in _BUSY_STATES:
        return 0, 0, 0, ""
    if state is JobState.INSTALLED:
        return 0, 1, 1, "Done"
    if state is JobState.INSTALLER_SAVED:
        return 0, 1, 1, "Saved"
    return 0, 1, 0, ""


def _same_path(a: str, b: str) -> bool:
    def norm(p: str) -> str:
        return ntpath.normcase(ntpath.normpath(p.strip()))

    return norm(a) == norm(b)


def _folder_of(snapshot: JobSnapshot) -> Path | None:
    """The folder that holds a finished job's kept file (installer or archive), if any."""
    if not snapshot.state.is_finished:
        return None
    target = snapshot.installer_path or snapshot.archive_path
    return Path(target).parent if target is not None else None


class ModsTab(Page):
    status = Signal(str)
    changed = Signal()  # a profile was changed (a mod folder was added)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None, *, manager: Any = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._manager = manager
        self._unavailable = ""
        self._jobs: dict[int, JobSnapshot] = {}
        self._job_ids: list[int] = []  # job id of each table row
        self._mods: list[InstalledMod] = []

        # header
        self.library_label = _plain_label()
        self.open_library_btn = QPushButton("Open library folder")
        self.howto_label = _plain_label(HOW_TO)
        for label in (self.library_label, self.howto_label):
            theme.set_role(label, "quiet")

        # downloads
        self.jobs_table = self._make_table(JOB_COLUMNS)
        jobs_header = self.jobs_table.horizontalHeader()
        jobs_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        jobs_header.resizeSection(0, 220)
        jobs_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        jobs_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        jobs_header.resizeSection(2, 220)
        jobs_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.job_detail_label = _plain_label()
        theme.set_role(self.job_detail_label, "quiet")
        self.cancel_btn = QPushButton("Cancel")
        self.choose_btn = QPushButton("Choose version…")
        self.show_btn = QPushButton("Show in folder")
        self.clear_btn = QPushButton("Clear finished")
        job_buttons = QHBoxLayout()
        for button in (self.cancel_btn, self.choose_btn, self.show_btn):
            job_buttons.addWidget(button)
        job_buttons.addStretch(1)
        job_buttons.addWidget(self.clear_btn)
        self.messages = QPlainTextEdit()
        self.messages.setReadOnly(True)
        self.messages.setMaximumBlockCount(MAX_MESSAGES)
        self.messages.setMaximumHeight(90)
        self.messages.hide()  # until there is one
        downloads_box, downloads_layout = section("Downloads")
        downloads_layout.addWidget(self.jobs_table, 1)
        downloads_layout.addWidget(self.job_detail_label)
        downloads_layout.addLayout(job_buttons)
        downloads_layout.addWidget(self.messages)

        # library
        self.library_table = self._make_table(LIBRARY_COLUMNS)
        lib_header = self.library_table.horizontalHeader()
        lib_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(LIBRARY_COLUMNS)):
            lib_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        lib_header.moveSection(USED_IN_COLUMN, 3)  # shown next to the kind
        self.mod_note_label = _plain_label()
        theme.set_role(self.mod_note_label, "quiet")
        self.add_btn = QPushButton("Add to profile…")
        self.open_folder_btn = QPushButton("Open folder")
        self.open_nexus_btn = QPushButton("Open on Nexus")
        self.remove_btn = QPushButton("Remove…")
        lib_buttons = QHBoxLayout()
        for button in (self.add_btn, self.open_folder_btn, self.open_nexus_btn):
            lib_buttons.addWidget(button)
        lib_buttons.addStretch(1)
        lib_buttons.addWidget(self.remove_btn)
        library_box, library_layout = section("Library")
        library_layout.addWidget(self.library_table, 1)
        library_layout.addWidget(self.mod_note_label)
        library_layout.addLayout(lib_buttons)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(downloads_box)
        splitter.addWidget(library_box)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([220, 380])

        layout = self.page_layout("Mods", self.open_library_btn)
        layout.addWidget(self.howto_label)
        layout.addWidget(self.library_label)
        layout.addSpacing(8)
        layout.addWidget(splitter, 1)

        self.open_library_btn.clicked.connect(self.open_library_folder)
        self.cancel_btn.clicked.connect(self.cancel_selected)
        self.choose_btn.clicked.connect(self.choose_selected)
        self.show_btn.clicked.connect(self.show_selected_in_folder)
        self.clear_btn.clicked.connect(self.clear_finished)
        self.add_btn.clicked.connect(self.add_selected_to_profile)
        self.open_folder_btn.clicked.connect(self.open_selected_folder)
        self.open_nexus_btn.clicked.connect(self.open_selected_on_nexus)
        self.remove_btn.clicked.connect(self.remove_selected)
        self.jobs_table.itemSelectionChanged.connect(self._update_job_buttons)
        self.library_table.itemSelectionChanged.connect(self._update_library_buttons)
        self.refresh()

    @staticmethod
    def _make_table(columns: Sequence[str]) -> QTableWidget:
        table = tidy(QTableWidget(0, len(columns)))
        table.setHorizontalHeaderLabels(list(columns))
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setSortingEnabled(False)
        table.setWordWrap(False)
        return table

    # ----- wiring -----

    def set_manager(self, manager: Any, unavailable: str = "") -> None:
        """Attach the download manager (None if downloads are unavailable, with the reason)."""
        self._manager = manager
        self._unavailable = unavailable
        if manager is None and unavailable:
            self.add_message(f"Downloads are not available: {unavailable}")
        self._rebuild_jobs()

    def refresh(self) -> None:
        """Re-read the library and the job list (no network)."""
        self.library_label.setText(f"Mod library: {self.mods_dir()}")
        self._rebuild_jobs()
        self.refresh_library()

    def mods_dir(self) -> Path:
        return self.ctx.settings.effective_mods_dir(self.ctx.paths)

    def add_message(self, text: str) -> None:
        """Add a line to the message area (plain text, newest last)."""
        stamp = datetime.now().strftime("%H:%M")
        self.messages.appendPlainText(f"{stamp}  {text}")
        self.messages.show()

    # ----- jobs -----

    def job_changed(self, snapshot: JobSnapshot) -> None:
        """A job changed (GUI thread). The latest state is read back from the manager, so a late
        update can never overwrite a newer one, and updates for forgotten jobs are dropped."""
        latest = snapshot
        if self._manager is not None:
            latest = self._manager.job(snapshot.job_id)
            if latest is None:
                return
        previous = self._jobs.get(latest.job_id)
        self._jobs[latest.job_id] = latest
        if latest.job_id in self._job_ids:
            self._fill_job_row(self._job_ids.index(latest.job_id), latest)
        else:
            self._insert_job_row(latest)
        if previous is None or previous.state is not latest.state:
            self._announce(latest)
        self._update_job_buttons()

    def _announce(self, snap: JobSnapshot) -> None:
        title = snap.title or f"Mod {snap.mod_id}"
        if snap.state is JobState.INSTALLED:
            self.refresh_library()
            self.status.emit(f"Installed {title}.")
        elif snap.state is JobState.FAILED:
            self.status.emit(f"Download failed: {title}.")
        elif snap.state is JobState.INSTALLER_SAVED:
            self.status.emit(f"{title} is an installer program. It was saved, not run.")
        elif snap.state is JobState.NEEDS_CHOICE:
            self.status.emit(f"Choose which version of {title} to install (Mods tab).")

    def _rebuild_jobs(self) -> None:
        selected = self.selected_job()
        snapshots = sorted(self._manager.jobs(), key=lambda s: s.job_id) if self._manager is not None else []
        self._jobs = {s.job_id: s for s in snapshots}
        self._job_ids = []
        self.jobs_table.setRowCount(0)
        for snap in snapshots:
            self._insert_job_row(snap)
        if selected is not None and selected.job_id in self._job_ids:
            self.jobs_table.selectRow(self._job_ids.index(selected.job_id))
        self._update_job_buttons()

    def _insert_job_row(self, snap: JobSnapshot) -> None:
        row = len(self._job_ids)
        for index, job_id in enumerate(self._job_ids):  # keep job-id order
            if job_id > snap.job_id:
                row = index
                break
        self._job_ids.insert(row, snap.job_id)
        self.jobs_table.insertRow(row)
        bar = QProgressBar()
        bar.setTextVisible(True)
        self.jobs_table.setCellWidget(row, 2, bar)
        self._fill_job_row(row, snap)

    def _fill_job_row(self, row: int, snap: JobSnapshot) -> None:
        cells = {0: snap.title or f"Mod {snap.mod_id}, file {snap.file_id}", 1: STATE_LABELS[snap.state], 3: snap.message}
        for column, text in cells.items():
            item = self.jobs_table.item(row, column)
            if item is None:
                item = QTableWidgetItem()
                self.jobs_table.setItem(row, column, item)
            item.setText(text)
            item.setData(_ROLE, snap.job_id)
        bar = self.jobs_table.cellWidget(row, 2)
        if isinstance(bar, QProgressBar):
            minimum, maximum, value, text = progress_view(snap)
            bar.setRange(minimum, maximum)
            bar.setValue(value)
            bar.setFormat(text)
        if self.selected_job_id() == snap.job_id:
            self._show_job_detail(snap)

    def selected_job_id(self) -> int | None:
        rows = self.jobs_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        return self._job_ids[row] if 0 <= row < len(self._job_ids) else None

    def selected_job(self) -> JobSnapshot | None:
        job_id = self.selected_job_id()
        return self._jobs.get(job_id) if job_id is not None else None

    def _show_job_detail(self, snap: JobSnapshot | None) -> None:
        if snap is None:
            self.job_detail_label.setText("")
            return
        lines = [snap.message] if snap.message else []
        lines += list(snap.notes)
        self.job_detail_label.setText("\n".join(lines))

    def _update_job_buttons(self) -> None:
        snap = self.selected_job()
        have_manager = self._manager is not None
        self.cancel_btn.setEnabled(have_manager and snap is not None and not snap.state.is_finished)
        self.choose_btn.setEnabled(have_manager and snap is not None and snap.state is JobState.NEEDS_CHOICE
                                   and bool(snap.candidates))
        self.show_btn.setEnabled(snap is not None and _folder_of(snap) is not None)
        self.clear_btn.setEnabled(have_manager and any(s.state.is_finished for s in self._jobs.values()))
        self._show_job_detail(snap)

    def cancel_selected(self) -> None:
        snap = self.selected_job()
        if snap is None or self._manager is None:
            return
        if self._manager.cancel(snap.job_id):
            self.status.emit(f"Cancelling {snap.title or 'the download'}…")
        self._refresh_job(snap.job_id)

    def choose_selected(self) -> None:
        snap = self.selected_job()
        if snap is None or self._manager is None or snap.state is not JobState.NEEDS_CHOICE or not snap.candidates:
            return
        root = choose_root(self, snap.candidates)
        if root is None:
            return
        try:
            self._manager.choose(snap.job_id, root)
        except DownloadManagerError as exc:
            self.add_message(str(exc))
            self.status.emit(str(exc))
        self._refresh_job(snap.job_id)

    def _refresh_job(self, job_id: int) -> None:
        if self._manager is None:
            return
        snap = self._manager.job(job_id)
        if snap is not None:
            self.job_changed(snap)

    def show_selected_in_folder(self) -> None:
        """Open the folder that holds the kept installer or archive (never the file itself)."""
        snap = self.selected_job()
        folder = _folder_of(snap) if snap is not None else None
        if folder is None:
            return
        self._open_folder(folder)

    def clear_finished(self) -> None:
        if self._manager is None:
            return
        self._manager.forget_finished()
        self._rebuild_jobs()

    # ----- library -----

    def refresh_library(self) -> None:
        selected = self.selected_mod()
        try:
            mods = library.list_installed(self.mods_dir())
        except OSError as exc:
            mods = []
            self.add_message(f"Could not read the mod library: {exc.strerror or exc}")
        self._mods = mods
        self.library_table.setRowCount(len(mods))
        for row, mod in enumerate(mods):
            cells = (mod.name or f"Mod {mod.mod_id}", mod.version, KIND_LABELS.get(mod.kind, "Unknown"),
                     str(mod.mod_id), mod.path.name, ", ".join(self._users_of(mod)))
            for column, text in enumerate(cells):
                self.library_table.setItem(row, column, QTableWidgetItem(text))
            if selected is not None and mod.path == selected.path:
                self.library_table.selectRow(row)
        self._update_library_buttons()

    def _users_of(self, mod: InstalledMod) -> list[str]:
        """The names of the profiles that load ``mod``."""
        return [p.name for p in self.ctx.profiles.list_profiles()
                if any(_same_path(existing, str(mod.path)) for existing in p.mod_folders)]

    def selected_mod(self) -> InstalledMod | None:
        rows = self.library_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        return self._mods[row] if 0 <= row < len(self._mods) else None

    def _update_library_buttons(self) -> None:
        mod = self.selected_mod()
        self.add_btn.setEnabled(mod is not None and mod.kind in PROFILE_KINDS)
        self.open_folder_btn.setEnabled(mod is not None)
        self.open_nexus_btn.setEnabled(mod is not None)
        self.remove_btn.setEnabled(mod is not None)
        if mod is None:
            self.mod_note_label.setText("")
            return
        lines = [] if mod.kind in PROFILE_KINDS or library.SAVE_FILE_NOTE in mod.notes else [UNKNOWN_NOTE]
        lines += [note for note in mod.notes if note]
        self.mod_note_label.setText("\n".join(lines))

    def add_selected_to_profile(self) -> None:
        mod = self.selected_mod()
        if mod is None or mod.kind not in PROFILE_KINDS:
            return
        store = self.ctx.profiles
        names = [p.name for p in store.list_profiles()]
        if not names:
            dialogs.show_info(self, "No profiles yet", "Create a profile in the Profiles tab first, then add mods to it.")
            return
        name = choose_profile(self, names)
        if name is None:
            return
        folder = str(mod.path)
        title = mod.name or mod.path.name
        try:
            profile = store.get(name)
            if any(_same_path(existing, folder) for existing in profile.mod_folders):
                self.status.emit(f"{title} is already in profile '{profile.name}'.")
                return
            profile.mod_folders.append(folder)
            store.update(profile)
        except ProfileError as exc:
            dialogs.show_error(self, "Cannot add to profile", str(exc))
            return
        message = f"Added {title} to profile '{profile.name}'."
        if save_rule_problem(profile) is not None:
            message += " Pick a modded save slot for it in the Profiles tab before launching."
        if mod.kind == "dll" and profile.loader != LOADER_ME3:
            message += " This profile uses Mod Engine 2, which can't load it: set its mod loader to me3."
        self.status.emit(message)
        self.refresh_library()
        self.changed.emit()

    def remove_selected(self) -> None:
        """Move the selected mod's folder to the Recycle Bin (confirmed). Profiles are left as they are."""
        mod = self.selected_mod()
        if mod is None:
            return
        title = mod.name or mod.path.name
        users = self._users_of(mod)
        text = f"Move '{title}' to the Recycle Bin?\n\nFolder: {mod.path}"
        if users:
            text += (f"\n\nUsed by: {', '.join(users)}. A profile that uses it can't launch until you download the mod "
                     "again or take it out of the profile.")
        if not dialogs.confirm(self, "Remove mod", text):
            return
        if library.read_manifest(mod.path) is None or not move_to_trash(mod.path):
            dialogs.show_error(self, "Could not remove the mod",
                               f"The folder could not be moved to the Recycle Bin:\n{mod.path}\n\n"
                               "Close any program that uses it, then try again.")
        else:
            self.status.emit(f"Moved {title} to the Recycle Bin.")
        self.refresh_library()
        self.changed.emit()

    def open_selected_folder(self) -> None:
        mod = self.selected_mod()
        if mod is not None:
            self._open_folder(mod.path)

    def open_selected_on_nexus(self) -> None:
        mod = self.selected_mod()
        if mod is None:
            return
        url = mod_page_url(mod.mod_id)  # built from the id, never taken from the manifest
        if open_url(url) is False:
            self.status.emit("Couldn't open your web browser.")
            return
        self.status.emit(f"Opened {url} in your browser.")

    def open_library_folder(self) -> None:
        folder = self.mods_dir()
        try:
            validate_mods_dir(self.ctx.paths, self.ctx.settings, str(folder))
            folder.mkdir(parents=True, exist_ok=True)
        except (ConfigError, OSError) as exc:
            text = f"The mod library folder can't be opened: {exc}"
            self.add_message(text)
            self.status.emit(text)
            return
        self._open_folder(folder)

    def _open_folder(self, folder: Path) -> None:
        """Open ``folder`` in Explorer, only if it really is a folder (a file would be run)."""
        if not os.path.isdir(folder):
            self.status.emit(f"The folder no longer exists: {folder}")
            return
        if open_url(QUrl.fromLocalFile(str(folder))) is False:
            self.status.emit("Couldn't open the folder.")
