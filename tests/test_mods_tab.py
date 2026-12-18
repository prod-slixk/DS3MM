"""Mods tab: the download queue and the mod library, over a fake download manager and real folders in a temp dir."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt, QUrl  # noqa: E402
from PySide6.QtWidgets import QInputDialog, QLabel, QProgressBar  # noqa: E402

from ds3modmanager.core import library  # noqa: E402
from ds3modmanager.core.download_manager import DownloadManagerError, JobSnapshot, JobState  # noqa: E402
from ds3modmanager.core.library import MANIFEST_NAME  # noqa: E402
from ds3modmanager.core.profiles import Profile  # noqa: E402
from ds3modmanager.ui import mods_tab  # noqa: E402
from ds3modmanager.ui.mods_tab import HOW_TO, STATE_LABELS, UNKNOWN_NOTE, ModsTab, progress_view  # noqa: E402

FINISHED = {JobState.INSTALLED, JobState.INSTALLER_SAVED, JobState.FAILED, JobState.CANCELLED}
MARKUP = "<b>Cinders</b><img src='file:///x'>"


class FakeManager:
    def __init__(self) -> None:
        self.snapshots: dict[int, JobSnapshot] = {}
        self.cancelled: list[int] = []
        self.chosen: list[tuple[int, str]] = []
        self.choose_error: Exception | None = None

    def add(self, state: JobState, **fields) -> JobSnapshot:
        fields.setdefault("title", f"Mod {state.value}")
        snap = JobSnapshot(job_id=len(self.snapshots) + 1, mod_id=310, file_id=1116, state=state, **fields)
        self.snapshots[snap.job_id] = snap
        return snap

    def jobs(self) -> list[JobSnapshot]:
        return list(self.snapshots.values())

    def job(self, job_id: int) -> JobSnapshot | None:
        return self.snapshots.get(job_id)

    def cancel(self, job_id: int) -> bool:
        self.cancelled.append(job_id)
        self.snapshots[job_id] = replace(self.snapshots[job_id], state=JobState.CANCELLED)
        return True

    def choose(self, job_id: int, root: str) -> None:
        if self.choose_error is not None:
            raise self.choose_error
        self.chosen.append((job_id, root))
        self.snapshots[job_id] = replace(self.snapshots[job_id], state=JobState.INSTALLING, candidates=())

    def forget_finished(self) -> None:
        self.snapshots = {k: s for k, s in self.snapshots.items() if not s.state.is_finished}


@pytest.fixture
def manager() -> FakeManager:
    return FakeManager()


@pytest.fixture
def tab(ui_ctx, manager) -> ModsTab:
    return ModsTab(ui_ctx, manager=manager)


@pytest.fixture
def opened(monkeypatch) -> list:
    urls: list = []
    monkeypatch.setattr(mods_tab, "open_url", urls.append)
    return urls


def statuses_of(tab: ModsTab) -> list[str]:
    seen: list[str] = []
    tab.status.connect(seen.append)
    return seen


def install_fake(tab_or_dir, mod_id: int, kind: str = "loose", **fields) -> Path:
    """A library folder with a valid manifest (what core.library writes)."""
    mods_dir = tab_or_dir if isinstance(tab_or_dir, Path) else tab_or_dir.mods_dir()
    folder = mods_dir / f"{mod_id}-1"
    folder.mkdir(parents=True)
    raw = {"format": 1, "mod_id": mod_id, "file_id": 1, "name": f"Mod {mod_id}", "version": "1.0", "file_name": "x.zip",
           "kind": kind, "installed_at": "2026-01-01T00:00:00+00:00", "root": ".", "source_url": "https://evil.example/",
           "needs_review": False, "notes": [], **fields}
    (folder / MANIFEST_NAME).write_text(json.dumps(raw), encoding="utf-8")
    return folder


# ----- header -----


def test_the_header_shows_the_library_folder_and_how_to_start_a_download(tab: ModsTab) -> None:
    assert tab.library_label.text() == f"Mod library: {tab.ctx.paths.default_mods_dir}"
    assert tab.howto_label.text() == HOW_TO and "Mod Manager Download" in HOW_TO


def test_every_label_is_plain_text(tab: ModsTab, manager: FakeManager) -> None:
    labels = tab.findChildren(QLabel)
    assert labels and all(label.textFormat() is Qt.TextFormat.PlainText for label in labels)


def test_open_library_folder_creates_and_opens_the_folder(tab: ModsTab, opened) -> None:
    tab.open_library_btn.click()
    assert tab.mods_dir().is_dir() and opened == [QUrl.fromLocalFile(str(tab.mods_dir()))]


# ----- downloads -----


@pytest.mark.parametrize("state", list(JobState))
def test_every_state_is_rendered(tab: ModsTab, manager: FakeManager, state: JobState) -> None:
    manager.add(state, title=MARKUP, message="50% <i>done</i>", candidates=("a", "b"), bytes_done=512, bytes_total=1024)
    tab.refresh()
    table = tab.jobs_table
    assert [table.item(0, c).text() for c in (0, 1, 3)] == [MARKUP, STATE_LABELS[state], "50% <i>done</i>"]
    assert isinstance(table.cellWidget(0, 2), QProgressBar)
    table.selectRow(0)
    assert tab.job_detail_label.text() == "50% <i>done</i>"
    assert tab.cancel_btn.isEnabled() == (state not in FINISHED)
    assert tab.choose_btn.isEnabled() == (state is JobState.NEEDS_CHOICE)
    assert tab.clear_btn.isEnabled() == (state in FINISHED)
    assert not tab.show_btn.isEnabled()  # no kept file


def test_progress_view_covers_known_unknown_and_huge_sizes() -> None:
    def view(state=JobState.DOWNLOADING, **fields):
        return progress_view(JobSnapshot(job_id=1, mod_id=1, file_id=1, state=state, title="", **fields))

    assert view(bytes_done=512, bytes_total=1024) == (0, 1000, 500, "50% (512 B of 1.0 KB)")
    assert view(bytes_done=2048, bytes_total=1024)[2] == 1000  # never past the end
    assert view(bytes_done=6 * 1024**3, bytes_total=12 * 1024**3) == (0, 1000, 500, "50% (6.0 GB of 12.0 GB)")
    assert view(bytes_done=1536) == (0, 0, 0, "1.5 KB")  # unknown size: busy
    assert view(JobState.EXTRACTING)[:2] == (0, 0)


def test_the_progress_bar_follows_updates_past_two_gigabytes(tab: ModsTab, manager: FakeManager) -> None:
    snap = manager.add(JobState.DOWNLOADING, bytes_done=0, bytes_total=8 * 1024**3)
    tab.job_changed(snap)
    manager.snapshots[1] = replace(snap, bytes_done=6 * 1024**3)
    tab.job_changed(manager.snapshots[1])
    bar = tab.jobs_table.cellWidget(0, 2)
    assert tab.jobs_table.rowCount() == 1 and (bar.maximum(), bar.value()) == (1000, 750)


def test_a_late_update_never_overwrites_a_newer_state_and_forgotten_jobs_stay_gone(tab: ModsTab, manager: FakeManager) -> None:
    old = manager.add(JobState.DOWNLOADING)
    manager.snapshots[1] = replace(old, state=JobState.FAILED)
    tab.job_changed(old)
    assert tab.jobs_table.item(0, 1).text() == "Failed"
    tab.clear_btn.click()
    assert tab.jobs_table.rowCount() == 0 and manager.jobs() == []
    tab.job_changed(old)
    assert tab.jobs_table.rowCount() == 0


def test_cancel_cancels_the_selected_job_only(tab: ModsTab, manager: FakeManager) -> None:
    manager.add(JobState.DOWNLOADING)
    manager.add(JobState.QUEUED)
    tab.refresh()
    tab.cancel_btn.click()  # nothing selected: disabled
    assert manager.cancelled == []
    tab.jobs_table.selectRow(1)
    tab.cancel_btn.click()
    assert manager.cancelled == [2]
    assert [tab.jobs_table.item(r, 1).text() for r in (0, 1)] == ["Downloading", "Cancelled"]


def test_choose_version_passes_the_picked_folder_on(tab: ModsTab, manager: FakeManager, monkeypatch) -> None:
    manager.add(JobState.NEEDS_CHOICE, candidates=("v1", "v2"))
    tab.refresh()
    tab.jobs_table.selectRow(0)
    offered: list = []
    answers = iter([None, "v2"])
    monkeypatch.setattr(mods_tab, "choose_root", lambda _p, candidates: offered.append(candidates) or next(answers))
    tab.choose_btn.click()  # dialog cancelled
    assert manager.chosen == [] and tab.jobs_table.item(0, 1).text() == "Choose a version"
    tab.choose_btn.click()
    assert manager.chosen == [(1, "v2")] and offered == [("v1", "v2")] * 2
    assert tab.jobs_table.item(0, 1).text() == "Installing" and not tab.choose_btn.isEnabled()


def test_a_refused_choice_is_reported_without_a_dialog(tab: ModsTab, manager: FakeManager, monkeypatch, dialog_log) -> None:
    manager.add(JobState.NEEDS_CHOICE, candidates=("v1",))
    manager.choose_error = DownloadManagerError("This download is not waiting for a choice.")
    tab.refresh()
    tab.jobs_table.selectRow(0)
    monkeypatch.setattr(mods_tab, "choose_root", lambda *_a: "v1")
    tab.choose_btn.click()
    assert "not waiting for a choice" in tab.messages.toPlainText() and dialog_log.shown == 0


def test_choose_root_maps_the_top_of_the_archive_back(qapp, monkeypatch) -> None:
    monkeypatch.setattr(QInputDialog, "getItem", lambda _p, _t, _l, items, *_a: (items[0], True))
    assert mods_tab.choose_root(None, (".", "v2")) == "."
    monkeypatch.setattr(QInputDialog, "getItem", lambda _p, _t, _l, items, *_a: (items[1], False))
    assert mods_tab.choose_root(None, (".", "v2")) is None


def test_clear_finished_keeps_active_jobs(tab: ModsTab, manager: FakeManager) -> None:
    for state in (JobState.FAILED, JobState.DOWNLOADING, JobState.INSTALLED):
        manager.add(state)
    tab.refresh()
    tab.clear_btn.click()
    assert [s.state for s in manager.jobs()] == [JobState.DOWNLOADING]
    assert tab.jobs_table.rowCount() == 1 and not tab.clear_btn.isEnabled()


@pytest.mark.parametrize("state, kept", [(JobState.INSTALLER_SAVED, "installer_path"), (JobState.FAILED, "archive_path")])
def test_show_in_folder_opens_the_folder_and_never_the_file(
    tab: ModsTab, manager: FakeManager, opened, tmp_path: Path, state: JobState, kept: str
) -> None:
    saved = tmp_path / "kept" / "setup.exe"
    saved.parent.mkdir()
    saved.write_bytes(b"MZ")
    manager.add(state, **{kept: saved})
    tab.refresh()
    tab.jobs_table.selectRow(0)
    tab.show_btn.click()
    assert opened == [QUrl.fromLocalFile(str(saved.parent))]


def test_show_in_folder_opens_nothing_if_the_folder_is_gone_or_is_a_file(
    tab: ModsTab, manager: FakeManager, opened, tmp_path: Path
) -> None:
    program = tmp_path / "program.exe"
    program.write_bytes(b"MZ")
    manager.add(JobState.INSTALLER_SAVED, installer_path=tmp_path / "gone" / "setup.exe")
    manager.add(JobState.INSTALLER_SAVED, installer_path=program / "setup.exe")  # the "folder" is a program
    tab.refresh()
    seen = statuses_of(tab)
    for row in (0, 1):
        tab.jobs_table.selectRow(row)
        tab.show_btn.click()
    assert opened == [] and len(seen) == 2 and all("no longer exists" in text for text in seen)


def test_the_library_refreshes_when_a_job_is_installed(tab: ModsTab, manager: FakeManager) -> None:
    snap = manager.add(JobState.INSTALLING, title="Cinders")
    tab.job_changed(snap)
    assert tab.library_table.rowCount() == 0
    install_fake(tab, 310, name="Cinders")
    seen = statuses_of(tab)
    manager.snapshots[1] = replace(snap, state=JobState.INSTALLED)
    tab.job_changed(manager.snapshots[1])
    assert tab.library_table.item(0, 0).text() == "Cinders" and seen == ["Installed Cinders."]


# ----- library -----


def test_library_rows_show_the_manifest_as_plain_cells(tab: ModsTab) -> None:
    install_fake(tab, 310, name=MARKUP, version="2.0")
    install_fake(tab, 311, kind="dll")
    install_fake(tab, 312, kind="unknown")
    tab.refresh()
    rows = sorted([tab.library_table.item(r, c).text() for c in range(5)] for r in range(3))
    assert rows == sorted([
        [MARKUP, "2.0", "Game files", "310", "310-1"],
        ["Mod 311", "1.0", "DLL mod", "311", "311-1"],
        ["Mod 312", "1.0", "Not a mod", "312", "312-1"],
    ])


def select_mod(tab: ModsTab, mod_id: int) -> None:
    for row in range(tab.library_table.rowCount()):
        if tab.library_table.item(row, 3).text() == str(mod_id):
            tab.library_table.selectRow(row)
            return
    raise AssertionError(f"mod {mod_id} is not listed")


def test_a_download_that_is_not_a_mod_cannot_be_added_to_a_profile(tab: ModsTab, monkeypatch) -> None:
    tab.ctx.profiles.create(Profile(name="Modded"))
    install_fake(tab, 310, kind="unknown")
    tab.refresh()
    select_mod(tab, 310)
    assert not tab.add_btn.isEnabled() and UNKNOWN_NOTE in tab.mod_note_label.text()
    monkeypatch.setattr(mods_tab, "choose_profile", lambda *_a: "Modded")
    tab.add_selected_to_profile()  # even a direct call adds nothing
    assert tab.ctx.profiles.get("Modded").mod_folders == []


@pytest.mark.parametrize("loader, hint", [("me3", False), ("me2", True)])
def test_a_dll_mod_can_be_added_and_mod_engine_2_profiles_are_pointed_to_me3(tab: ModsTab, monkeypatch, loader, hint) -> None:
    tab.ctx.profiles.create(Profile(name="Modded", save_slot="modded", loader=loader))
    folder = install_fake(tab, 310, kind="dll")
    tab.refresh()
    select_mod(tab, 310)
    monkeypatch.setattr(mods_tab, "choose_profile", lambda *_a: "Modded")
    seen = statuses_of(tab)
    tab.add_btn.click()
    assert tab.ctx.profiles.get("Modded").mod_folders == [str(folder)]
    assert ("set its mod loader to me3" in seen[-1]) is hint


def test_an_outdated_dll_note_is_replaced(tab: ModsTab) -> None:
    old = next(iter(library._OUTDATED_NOTES))
    install_fake(tab, 310, kind="dll", notes=[old])
    tab.refresh()
    select_mod(tab, 310)
    assert tab.mod_note_label.text() == library.DLL_MOD_NOTE


# ----- removing -----


def test_remove_moves_the_folder_to_the_recycle_bin_after_asking(tab: ModsTab, monkeypatch, dialog_log) -> None:
    folder = install_fake(tab, 310, name="Cinders")
    tab.ctx.profiles.create(Profile(name="Modded", mod_folders=[str(folder)], save_slot="modded"))
    tab.refresh()
    select_mod(tab, 310)
    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        path.rename(path.with_name(".gone"))
        return True

    monkeypatch.setattr(mods_tab, "move_to_trash", trash)
    dialog_log.answer = False
    tab.remove_btn.click()
    assert trashed == [] and folder.is_dir()
    dialog_log.answer = True
    tab.remove_btn.click()
    assert trashed == [folder] and tab.library_table.rowCount() == 0
    assert "Recycle Bin" in dialog_log.confirms[-1] and "Used by: Modded" in dialog_log.confirms[-1]
    assert tab.ctx.profiles.get("Modded").mod_folders == [str(folder)]


def test_a_failed_removal_is_reported(tab: ModsTab, monkeypatch, dialog_log) -> None:
    folder = install_fake(tab, 310)
    tab.refresh()
    select_mod(tab, 310)
    monkeypatch.setattr(mods_tab, "move_to_trash", lambda _p: False)
    tab.remove_btn.click()
    assert folder.is_dir() and "could not be moved" in dialog_log.errors[0][1]


def test_add_to_profile_appends_the_folder_once_and_saves(tab: ModsTab, monkeypatch, dialog_log) -> None:
    store = tab.ctx.profiles
    store.create(Profile(name="Modded", mod_folders=[r"C:\Mods\First"], save_slot="modded", notes="keep me"))
    store.create(Profile(name="Other"))
    folder = install_fake(tab, 310, name="Cinders")
    tab.refresh()
    select_mod(tab, 310)
    offered: list = []
    monkeypatch.setattr(mods_tab, "choose_profile", lambda _p, names: offered.append(list(names)) or "Modded")
    changes: list[int] = []
    tab.changed.connect(lambda: changes.append(1))
    seen = statuses_of(tab)
    tab.add_btn.click()
    assert sorted(offered[0]) == ["Modded", "Other"]
    saved = store.get("Modded")  # re-read from disk
    assert saved.mod_folders == [r"C:\Mods\First", str(folder)] and saved.notes == "keep me"
    assert store.get("Other").mod_folders == []
    assert changes == [1] and seen == ["Added Cinders to profile 'Modded'."]
    tab.add_btn.click()
    assert store.get("Modded").mod_folders == [r"C:\Mods\First", str(folder)]
    assert changes == [1] and "already in profile" in seen[-1] and dialog_log.shown == 0


def test_a_folder_already_listed_with_other_spelling_is_not_added_again(tab: ModsTab, monkeypatch) -> None:
    folder = install_fake(tab, 310)
    tab.ctx.profiles.create(Profile(name="Modded", mod_folders=[str(folder).upper() + "\\"]))
    tab.refresh()
    select_mod(tab, 310)
    monkeypatch.setattr(mods_tab, "choose_profile", lambda *_a: "Modded")
    tab.add_btn.click()
    assert len(tab.ctx.profiles.get("Modded").mod_folders) == 1


def test_adding_to_a_profile_without_a_modded_slot_says_what_is_missing(tab: ModsTab, monkeypatch) -> None:
    tab.ctx.profiles.create(Profile(name="New"))
    install_fake(tab, 310)
    tab.refresh()
    select_mod(tab, 310)
    monkeypatch.setattr(mods_tab, "choose_profile", lambda *_a: "New")
    seen = statuses_of(tab)
    tab.add_btn.click()
    assert "Pick a modded save slot" in seen[0]


def test_a_cancelled_chooser_or_no_profiles_changes_nothing(tab: ModsTab, monkeypatch, dialog_log) -> None:
    install_fake(tab, 310)
    tab.refresh()
    select_mod(tab, 310)
    tab.add_btn.click()  # no profiles yet
    assert len(dialog_log.infos) == 1
    tab.ctx.profiles.create(Profile(name="Modded"))
    monkeypatch.setattr(mods_tab, "choose_profile", lambda *_a: None)
    tab.add_btn.click()
    assert tab.ctx.profiles.get("Modded").mod_folders == []


def test_open_folder_and_open_on_nexus(tab: ModsTab, opened) -> None:
    folder = install_fake(tab, 310)
    tab.refresh()
    assert not tab.open_folder_btn.isEnabled() and not tab.open_nexus_btn.isEnabled()
    select_mod(tab, 310)
    tab.open_folder_btn.click()
    tab.open_nexus_btn.click()
    # the page address comes from the mod id, not from the manifest's source_url
    assert opened == [QUrl.fromLocalFile(str(folder)), "https://www.nexusmods.com/darksouls3/mods/310"]
