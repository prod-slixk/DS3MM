"""MainWindow: routing nxm links, starting the previous handler, the download manager wiring and closing.

The download manager is a fake unless a test says otherwise; no process is started (``start_process``
or ``subprocess.Popen`` is always patched) and the registry is conftest's in-memory fake.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication  # noqa: E402

from ds3modmanager.core import library  # noqa: E402
from ds3modmanager.core import secrets as key_store  # noqa: E402
from ds3modmanager.core.config import load_settings  # noqa: E402
from ds3modmanager.core.download_manager import (  # noqa: E402
    BAD_SAVED_KEY_MESSAGE,
    NO_KEY_MESSAGE,
    DownloadManager,
    DownloadManagerError,
    JobSnapshot,
    JobState,
    Submission,
)
from ds3modmanager.core.nxm import (  # noqa: E402
    REG_EXPAND_SZ,
    HandlerRecord,
    RegKey,
    RegValue,
    dump_previous_handler,
    handler_tree,
)
from ds3modmanager.core.secrets import SecretError  # noqa: E402
from ds3modmanager.ipc import SHOW, link_message  # noqa: E402
from ds3modmanager.ui import main_window  # noqa: E402
from ds3modmanager.ui.main_window import CLOSE_CONFIRM_TEXT, MainWindow  # noqa: E402

S1MM = r"D:\S1MM\S1ModManager.exe"
KEY = "zzFYUa2yB3AoJ2a4fPx-hw"
QUERY = f"?key={KEY}&expires=4102444800&user_id=4242"
DS3_LINK = f"nxm://darksouls3/mods/310/files/1116{QUERY}"
OTHER_LINK = f"nxm://skyrimspecialedition/mods/12/files/34{QUERY}"


class FakeManager:
    def __init__(self, on_change=None) -> None:
        self.on_change = on_change
        self.snapshots: dict[int, JobSnapshot] = {}
        self.submitted: list[str] = []
        self.error: Exception | None = None
        self.shutdowns = 0

    def add(self, state: JobState, **fields) -> JobSnapshot:
        snap = JobSnapshot(job_id=len(self.snapshots) + 1, mod_id=310, file_id=1116, state=state, title="Cinders", **fields)
        self.snapshots[snap.job_id] = snap
        return snap

    def submit_link(self, url: str) -> Submission:
        self.submitted.append(url)
        if self.error is not None:
            raise self.error
        return Submission(game="darksouls3", job_id=self.add(JobState.QUEUED).job_id)

    def jobs(self) -> list[JobSnapshot]:
        return list(self.snapshots.values())

    def job(self, job_id: int) -> JobSnapshot | None:
        return self.snapshots.get(job_id)

    def shutdown(self, timeout: float | None = 5.0) -> None:
        self.shutdowns += 1


@pytest.fixture
def started(monkeypatch) -> list[str]:
    commands: list[str] = []
    monkeypatch.setattr(main_window, "start_process", commands.append)
    return commands


@pytest.fixture
def win(ui_ctx):
    window = MainWindow(ui_ctx, manager_factory=lambda _ctx, on_change: FakeManager(on_change))
    yield window
    window.shutdown_downloads()


def remember_handler(win: MainWindow, tree: RegKey) -> None:
    win.ctx.settings.nxm_previous_handler = dump_previous_handler(HandlerRecord(tree=tree))


def shown_text(win: MainWindow) -> str:
    return win.statusBar().currentMessage() + "\n" + win.mods_tab.messages.toPlainText()


# ----- Dark Souls III links -----


def test_a_ds3_link_is_queued_and_the_mods_tab_is_shown(win: MainWindow, dialog_log, started) -> None:
    win.tabs.setCurrentWidget(win.saves_tab)
    win.handle_link(DS3_LINK)
    assert win.downloads.submitted == [DS3_LINK]
    assert win.tabs.currentWidget() is win.mods_tab and win.isVisible()
    assert win.statusBar().currentMessage() == "Download added: mod 310, file 1116."
    assert win.mods_tab.jobs_table.rowCount() == 1
    assert KEY not in shown_text(win) and dialog_log.shown == 0 and started == []


def test_messages_from_a_second_launch_are_routed(win: MainWindow) -> None:
    win.handle_message(SHOW)
    assert win.isVisible() and win.downloads.submitted == []
    win.showMinimized()
    win.handle_message(link_message(DS3_LINK))
    assert win.downloads.submitted == [DS3_LINK] and not win.isMinimized()


def test_a_refused_submission_is_shown_without_a_dialog(win: MainWindow, dialog_log) -> None:
    win.downloads.error = DownloadManagerError("The app is closing.")
    win.handle_link(DS3_LINK)
    assert "The app is closing." in win.mods_tab.messages.toPlainText() and dialog_log.shown == 0


def test_a_link_without_a_download_manager_is_reported(ui_ctx, dialog_log) -> None:
    def broken(_ctx, _on_change):
        raise RuntimeError("no threads")

    window = MainWindow(ui_ctx, manager_factory=broken)
    assert window.downloads is None and "no threads" in window.mods_tab.messages.toPlainText()
    window.handle_link(DS3_LINK)
    assert "not available" in shown_text(window) and dialog_log.shown == 0
    window.close()


@pytest.mark.parametrize("url", [
    "nxm://darksouls3/collections/abc/revisions/1",
    f"nxm://darksouls3/mods/0x1/files/2{QUERY}",
    "nxm://darksouls3/mods/310/files/1116",
    "nxm://%41/mods/1/files/2",
])
def test_an_invalid_link_gives_a_message_and_no_dialog(win: MainWindow, dialog_log, started, url: str) -> None:
    win.handle_link(url)
    assert win.statusBar().currentMessage() != ""
    assert win.statusBar().currentMessage() in win.mods_tab.messages.toPlainText()
    assert win.tabs.currentWidget() is win.mods_tab
    assert win.downloads.submitted == [] and started == [] and dialog_log.shown == 0
    assert KEY not in shown_text(win)


# ----- links for other games -----


def test_another_games_link_starts_the_previous_handler_with_the_exact_command(
    win: MainWindow, other_app_tree, started, dialog_log
) -> None:
    remember_handler(win, other_app_tree())
    win.handle_link(OTHER_LINK)
    assert started == [f'"{S1MM}" "{OTHER_LINK}"']
    assert win.statusBar().currentMessage() == "Passed a skyrimspecialedition link to S1ModManager.exe"
    assert win.downloads.submitted == [] and dialog_log.shown == 0 and KEY not in shown_text(win)


def test_extra_arguments_and_expandable_commands_are_kept(win: MainWindow, other_app_tree, started, monkeypatch) -> None:
    monkeypatch.setenv("VORTEX_HOME", r"C:\Apps\Vortex")
    command = RegKey(name="command", values=(RegValue("", REG_EXPAND_SZ, r'"%VORTEX_HOME%\Vortex.exe" "-d" "%1"'),))
    remember_handler(win, RegKey(name="nxm", values=(), subkeys=(
        RegKey(name="shell", values=(), subkeys=(RegKey(name="open", values=(), subkeys=(command,)),)),)))
    win.handle_link(OTHER_LINK)
    assert started == [rf'"C:\Apps\Vortex\Vortex.exe" "-d" "{OTHER_LINK}"']


@pytest.mark.parametrize("previous", ["none", "no handler before", "this exe", "another DS3ModManager.exe", "damaged"])
def test_another_games_link_without_a_usable_previous_handler_starts_nothing(
    win: MainWindow, started, dialog_log, monkeypatch, tmp_path: Path, previous: str
) -> None:
    exe = tmp_path / "Renamed.exe"  # not called DS3ModManager.exe: only the path identifies it
    monkeypatch.setattr(sys, "executable", str(exe))
    if previous == "no handler before":
        win.ctx.settings.nxm_previous_handler = dump_previous_handler(None)
    elif previous == "this exe":
        remember_handler(win, handler_tree(str(exe)))
    elif previous == "another DS3ModManager.exe":
        remember_handler(win, handler_tree(r"C:\Old copy\ds3modmanager.EXE"))
    elif previous == "damaged":
        win.ctx.settings.nxm_previous_handler = "{not json"
    win.handle_link(OTHER_LINK)
    assert started == [] and dialog_log.shown == 0
    assert "No other app is set up for skyrimspecialedition links" in win.mods_tab.messages.toPlainText()
    assert win.tabs.currentWidget() is win.mods_tab and KEY not in shown_text(win)


def test_the_same_link_is_not_passed_on_again_for_ten_seconds(win: MainWindow, other_app_tree, started, monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(main_window.time, "monotonic", lambda: now[0])
    remember_handler(win, other_app_tree())
    win.handle_link(OTHER_LINK)
    now[0] += 9.9
    win.handle_link(OTHER_LINK)
    assert len(started) == 1 and "a moment ago" in win.mods_tab.messages.toPlainText()
    win.handle_link(OTHER_LINK.replace("files/34", "files/35"))  # another link is passed on at once
    assert len(started) == 2
    now[0] += 0.2  # 10.1 s after the first
    win.handle_link(OTHER_LINK)
    assert len(started) == 3
    assert KEY not in shown_text(win) and KEY not in repr(win._recent_forwards)


def test_a_previous_handler_that_cannot_start_is_reported_without_the_link_key(
    win: MainWindow, other_app_tree, monkeypatch, dialog_log
) -> None:
    def fail(command: str) -> None:
        raise FileNotFoundError(2, "The system cannot find the file specified", command)

    monkeypatch.setattr(main_window, "start_process", fail)
    remember_handler(win, other_app_tree())
    win.handle_link(OTHER_LINK)
    text = win.mods_tab.messages.toPlainText()
    assert "S1ModManager.exe" in text and "cannot find the file" in text
    assert KEY not in shown_text(win) and dialog_log.shown == 0
    # a failed start does not count as passed on: trying again at once is allowed
    commands: list[str] = []
    monkeypatch.setattr(main_window, "start_process", commands.append)
    win.handle_link(OTHER_LINK)
    assert len(commands) == 1


# ----- start_process itself (subprocess.Popen patched) -----

# conftest's contained_download_ui replaces main_window.start_process in every test; this is the real one.
REAL_START_PROCESS = main_window.start_process


@pytest.fixture
def popen(monkeypatch) -> list[tuple[tuple, dict]]:
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(main_window.subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs)))
    return calls


def test_start_process_runs_the_exact_command_line_without_a_shell(popen) -> None:
    command = f'"{S1MM}" "{OTHER_LINK}"'
    REAL_START_PROCESS(command)
    (args, kwargs), = popen
    assert args == (command,) and kwargs["shell"] is False and kwargs["close_fds"] is True
    assert kwargs["env"] == dict(os.environ)  # not a PyInstaller build: nothing to clean


def test_start_process_from_the_built_exe_cleans_the_environment(popen, monkeypatch, tmp_path: Path) -> None:
    bundle = tmp_path / "DS3ModManager" / "_internal"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", str(bundle))
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "x")
    monkeypatch.setenv("KEEP_ME", "yes")
    neighbour = str(bundle) + "-not-ours"
    monkeypatch.setenv("PATH", os.pathsep.join([str(bundle), r"C:\Windows\System32", str(bundle / "PySide6").upper(), neighbour]))
    before = dict(os.environ)
    REAL_START_PROCESS("app.exe")
    env = popen[0][1]["env"]
    assert not [name for name in env if name.upper().startswith("_PYI_")]
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1" and env["KEEP_ME"] == "yes"
    assert env["PATH"] == os.pathsep.join([r"C:\Windows\System32", neighbour])
    assert dict(os.environ) == before  # our own environment is untouched


@pytest.mark.skipif(os.name != "nt", reason="SetDllDirectoryW is Windows only")
@pytest.mark.parametrize("fails", [False, True])
def test_start_process_lifts_the_bundle_dll_folder_only_while_starting(monkeypatch, tmp_path: Path, fails: bool) -> None:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32")

    def dll_directory() -> str:
        buffer = ctypes.create_unicode_buffer(1024)
        kernel32.GetDllDirectoryW(1024, buffer)
        return buffer.value

    during: list[str] = []

    def popen(*_args, **_kwargs) -> None:
        during.append(dll_directory())
        if fails:
            raise OSError("cannot start")

    original = dll_directory()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(main_window.subprocess, "Popen", popen)
    try:
        kernel32.SetDllDirectoryW(str(tmp_path))
        if fails:
            with pytest.raises(OSError):
                REAL_START_PROCESS("app.exe")
        else:
            REAL_START_PROCESS("app.exe")
        assert during == [""] and dll_directory() == str(tmp_path)
    finally:
        kernel32.SetDllDirectoryW(original or None)


# ----- the download manager and the window -----


def test_leftovers_are_cleared_before_the_manager_is_built(ui_ctx, monkeypatch) -> None:
    order: list = []
    monkeypatch.setattr(library, "cleanup_stale", lambda mods_dir: order.append(("cleanup", mods_dir)) or 0)
    window = MainWindow(ui_ctx, manager_factory=lambda _c, on_change: order.append("manager") or FakeManager(on_change))
    assert order == [("cleanup", ui_ctx.paths.default_mods_dir), "manager"]
    window.close()


def test_a_failing_cleanup_does_not_stop_the_app(ui_ctx, monkeypatch) -> None:
    def fail(_mods_dir):
        raise PermissionError("in use")

    monkeypatch.setattr(library, "cleanup_stale", fail)
    window = MainWindow(ui_ctx, manager_factory=lambda _c, on_change: FakeManager(on_change))
    assert window.downloads is not None
    window.close()


def test_job_updates_from_the_worker_thread_reach_the_mods_tab_on_the_gui_thread(win: MainWindow) -> None:
    manager = win.downloads
    snap = manager.add(JobState.DOWNLOADING, bytes_done=1, bytes_total=4)
    threads: list[threading.Thread] = []
    real = win.mods_tab.job_changed
    win.mods_tab.job_changed = lambda s: (threads.append(threading.current_thread()), real(s))
    worker = threading.Thread(target=lambda: manager.on_change(snap))
    worker.start()
    worker.join(5)
    assert threads == []  # queued for the GUI thread, not delivered on the worker
    deadline = time.monotonic() + 5
    while not threads and time.monotonic() < deadline:
        QCoreApplication.processEvents()
    assert threads == [threading.main_thread()] and win.mods_tab.jobs_table.rowCount() == 1
    del win.mods_tab.job_changed


@pytest.mark.parametrize("blob, expected", [(None, NO_KEY_MESSAGE), ("damaged", BAD_SAVED_KEY_MESSAGE)])
def test_the_real_manager_fails_a_job_clearly_without_a_usable_key(ui_ctx, monkeypatch, blob, expected) -> None:
    """The default factory, end to end: link -> worker thread -> failed row in the Mods tab. No network is reached."""
    def broken(_blob, **_kw):
        raise SecretError("not for this user")

    monkeypatch.setattr(key_store, "unprotect_text", broken)
    ui_ctx.settings.nexus_api_key_protected = blob
    window = MainWindow(ui_ctx)
    assert isinstance(window.downloads, DownloadManager)
    try:
        window.handle_link(DS3_LINK)
        table = window.mods_tab.jobs_table
        deadline = time.monotonic() + 10
        while table.item(0, 1).text() != "Failed" and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.005)
        assert table.item(0, 1).text() == "Failed" and expected in table.item(0, 3).text()
        assert KEY not in table.item(0, 3).text() + shown_text(window)
    finally:
        window.close()


# ----- closing -----

FINISHED = [JobState.INSTALLED, JobState.INSTALLER_SAVED, JobState.FAILED, JobState.CANCELLED]


@pytest.mark.parametrize("states", [[], FINISHED], ids=["no jobs", "only finished jobs"])
def test_closing_without_active_jobs_asks_nothing_and_shuts_down(win: MainWindow, dialog_log, states) -> None:
    for state in states:
        win.downloads.add(state)
    win.show()
    assert win.close()
    assert dialog_log.confirms == [] and win.downloads.shutdowns == 1
    win.shutdown_downloads()  # aboutToQuit calls it again
    assert win.downloads.shutdowns == 1


@pytest.mark.parametrize("state", [s for s in JobState if s not in FINISHED])
def test_closing_with_an_active_job_asks_first(win: MainWindow, dialog_log, state: JobState) -> None:
    snap = win.downloads.add(state)
    win.show()
    dialog_log.answer = False
    assert not win.close()
    assert win.isVisible() and win.downloads.shutdowns == 0
    assert dialog_log.confirms == [CLOSE_CONFIRM_TEXT] == ["Downloads in progress will be cancelled. Quit?"]
    dialog_log.answer = True
    assert win.close()
    assert not win.isVisible() and win.downloads.shutdowns == 1
    win.downloads.snapshots[snap.job_id] = replace(snap, state=JobState.CANCELLED)


def test_settings_refuses_a_new_mods_folder_while_the_window_has_active_jobs(win: MainWindow, dialog_log, tmp_path) -> None:
    snap = win.downloads.add(JobState.NEEDS_CHOICE)
    win.settings_tab.mods_edit.setText(str(tmp_path / "elsewhere"))
    win.settings_tab.save()
    assert len(dialog_log.errors) == 1 and win.ctx.settings.mods_dir is None
    win.downloads.snapshots[snap.job_id] = replace(snap, state=JobState.FAILED)
    win.settings_tab.save()
    assert load_settings(win.ctx.paths).mods_dir == str(tmp_path / "elsewhere")
    assert str(tmp_path / "elsewhere") in win.mods_tab.library_label.text()  # the Mods tab follows the change
