"""Main window: persistent offline-warning banner over five tabs, the download queue and nxm link routing.

Tabs: Profiles, Mods, Explore Nexus, Saves, Settings. The window owns the
:class:`~ds3modmanager.core.download_manager.DownloadManager` (built by an injectable factory) and
routes ``nxm://`` links (:meth:`MainWindow.handle_link`): Dark Souls III links are queued, links for
other games are passed on to the app that handled nxm links before DS3 Mod Manager took them over.
Job updates arrive on the download worker thread and are relayed to the Mods tab on the GUI thread
through the process-wide dispatcher (see :mod:`ds3modmanager.ui.explore_tab`).
"""
from __future__ import annotations

import ctypes
import hashlib
import ntpath
import os
import subprocess
import sys
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QLabel, QMainWindow, QTabWidget, QVBoxLayout, QWidget

from ..context import AppContext
from ..core import library
from ..core import nxm
from ..core import secrets as key_store
from ..core.config import Settings
from ..core.download_manager import DownloadManager, DownloadManagerError, JobSnapshot
from ..core.nxm import HandlerRecord, NxmError, parse_nxm
from ..ipc import IpcMessage
from . import dialogs
from .explore_tab import ExploreTab, _get_dispatcher
from .mods_tab import ModsTab
from .profiles_tab import ProfilesTab
from .saves_tab import SavesTab
from .settings_tab import SettingsTab, is_this_app

BANNER_TEXT = "Modded profiles launch OFFLINE. Never go online on a modded save — soft-ban risk."
CLOSE_CONFIRM_TEXT = "Downloads in progress will be cancelled. Quit?"
FORWARD_REPEAT_SECONDS = 10.0  # the same link is not passed on twice this quickly (stops a loop between apps)

ManagerFactory = Callable[[AppContext, Callable[[JobSnapshot], None]], Any]


# ----- starting another program (the previous nxm handler) -----


def _external_environment() -> dict[str, str]:
    """Our environment minus what a PyInstaller build adds, so another program starts as it normally would.

    ``PYINSTALLER_RESET_ENVIRONMENT=1`` makes a PyInstaller-built program start as a fresh instance,
    PyInstaller's private ``_PYI_*`` variables are dropped, and ``PATH`` entries inside our bundle go.
    """
    env = dict(os.environ)
    if not getattr(sys, "frozen", False):
        return env
    env = {k: v for k, v in env.items() if not k.upper().startswith("_PYI_")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle and env.get("PATH"):
        root = os.path.normcase(os.path.abspath(bundle)).rstrip("\\/")
        kept = [p for p in env["PATH"].split(os.pathsep)
                if p and not (os.path.normcase(os.path.abspath(p)) + os.sep).startswith(root + os.sep)]
        env["PATH"] = os.pathsep.join(kept)
    return env


@contextmanager
def _standard_dll_search() -> Iterator[None]:
    """In a PyInstaller build, undo its ``SetDllDirectoryW`` while a child starts (children inherit it).

    The previous DLL directory is put back afterwards, so this app keeps loading its own DLLs.
    """
    if not getattr(sys, "frozen", False) or os.name != "nt":
        yield
        return
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetDllDirectoryW.argtypes = [wintypes.DWORD, wintypes.LPWSTR]
    kernel32.GetDllDirectoryW.restype = wintypes.DWORD
    kernel32.SetDllDirectoryW.argtypes = [wintypes.LPCWSTR]
    kernel32.SetDllDirectoryW.restype = wintypes.BOOL
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetDllDirectoryW(len(buffer), buffer)
    previous = buffer.value if 0 < length < len(buffer) else None
    kernel32.SetDllDirectoryW(None)
    try:
        yield
    finally:
        if previous:
            kernel32.SetDllDirectoryW(previous)


def start_process(command: str) -> None:
    """Start ``command`` (a full Windows command line) as an independent program, never through a shell.

    Tests replace this. Errors are raised as :class:`OSError`.
    """
    with _standard_dll_search():
        subprocess.Popen(command, shell=False, close_fds=True, env=_external_environment())


# ----- the download manager -----


def api_key_getter(settings: Settings) -> Callable[[], str | None]:
    """``get_api_key`` for the manager: the stored key decrypted, or None if none is stored.

    A key that can't be decrypted raises :class:`~ds3modmanager.core.secrets.SecretError`, which the
    manager turns into a clear job failure.
    """

    def get_api_key() -> str | None:
        blob = settings.nexus_api_key_protected
        if not blob:
            return None
        return key_store.unprotect_text(blob)

    return get_api_key


def create_download_manager(ctx: AppContext, on_change: Callable[[JobSnapshot], None]) -> DownloadManager:
    return DownloadManager(ctx.paths, ctx.settings, get_api_key=api_key_getter(ctx.settings), on_change=on_change)


def job_relay(tab: ModsTab) -> Callable[[JobSnapshot], None]:
    """An ``on_change`` callback, safe to call from any thread, that delivers to ``tab`` on the GUI thread.

    It holds only a weak reference to the tab: updates for a destroyed tab are dropped.
    """
    dispatcher = _get_dispatcher()  # created now, on the GUI thread
    tab_ref = weakref.ref(tab)

    def on_change(snapshot: JobSnapshot) -> None:
        def deliver() -> None:  # GUI thread
            target = tab_ref()
            if target is not None and shiboken6.isValid(target):
                target.job_changed(snapshot)

        try:
            dispatcher.deliver.emit(deliver)
        except RuntimeError:  # the dispatcher is gone: the app is shutting down
            pass

    return on_change


class MainWindow(QMainWindow):
    def __init__(self, ctx: AppContext, *, manager_factory: ManagerFactory | None = None) -> None:
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle("DS3 Mod Manager")
        self.resize(1000, 680)
        self._downloads_stopped = False
        self._recent_forwards: dict[str, float] = {}

        self.banner = QLabel(BANNER_TEXT)
        self.banner.setObjectName("offlineBanner")
        self.banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.banner.setWordWrap(True)
        self.banner.setStyleSheet(
            "QLabel#offlineBanner { background: #7a1f1f; color: white; font-weight: bold; padding: 8px; }"
        )

        self.profiles_tab = ProfilesTab(ctx)
        self.mods_tab = ModsTab(ctx)
        self.explore_tab = ExploreTab(ctx)  # no network until the tab is first shown
        self.saves_tab = SavesTab(ctx)
        # Weak, so the tab (owned by Qt) doesn't keep the window alive through a reference cycle.
        active = weakref.WeakMethod(self.has_active_downloads)
        self.settings_tab = SettingsTab(ctx, downloads_active=lambda: bool((check := active()) and check()))
        self.downloads = self._start_downloads(manager_factory or create_download_manager)

        self.tabs = QTabWidget()
        self.tabs.addTab(self.profiles_tab, "Profiles")
        self.tabs.addTab(self.mods_tab, "Mods")
        self.tabs.addTab(self.explore_tab, "Explore Nexus")
        self.tabs.addTab(self.saves_tab, "Saves")
        self.tabs.addTab(self.settings_tab, "Settings")

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.banner)
        layout.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        # Tabs report through signals; the window keeps them in sync.
        for tab in (self.profiles_tab, self.mods_tab, self.explore_tab, self.saves_tab, self.settings_tab):
            tab.status.connect(self.statusBar().showMessage)
        self.profiles_tab.changed.connect(self.saves_tab.refresh)
        self.saves_tab.changed.connect(self.profiles_tab.refresh)
        self.mods_tab.changed.connect(self.profiles_tab.refresh)
        self.settings_tab.settings_changed.connect(self.saves_tab.refresh)
        self.settings_tab.settings_changed.connect(self.profiles_tab.refresh)
        self.settings_tab.settings_changed.connect(self.mods_tab.refresh)
        self.tabs.currentChanged.connect(self._refresh_current)

    def _refresh_current(self, _index: int) -> None:
        """Re-read from disk when a tab is shown (the save folder can change while the game runs).

        The Explore tab loads its first listing here, the first time it is shown, and ignores later calls.
        """
        widget = self.tabs.currentWidget()
        refresh = getattr(widget, "refresh", None)
        if callable(refresh):
            refresh()

    # ----- downloads -----

    def _start_downloads(self, factory: ManagerFactory) -> Any:
        """Clear leftovers of interrupted downloads, then build the manager (None if that fails)."""
        try:
            library.cleanup_stale(self.ctx.settings.effective_mods_dir(self.ctx.paths))
        except OSError:
            pass  # leftovers stay until the next start; they never affect installed mods
        try:
            manager = factory(self.ctx, job_relay(self.mods_tab))
        except Exception as exc:  # the rest of the app must keep working
            self.mods_tab.set_manager(None, f"{type(exc).__name__}: {exc}")
            return None
        self.mods_tab.set_manager(manager)
        return manager

    def has_active_downloads(self) -> bool:
        """True while any job is queued, running or waiting for a choice."""
        manager = self.downloads if hasattr(self, "downloads") else None
        if manager is None or self._downloads_stopped:
            return False
        return any(not snap.state.is_finished for snap in manager.jobs())

    def shutdown_downloads(self) -> None:
        """Stop the download worker (the running job is cancelled). Safe to call more than once."""
        if self._downloads_stopped:
            return
        self._downloads_stopped = True
        if self.downloads is not None:
            self.downloads.shutdown()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt name)
        if self.has_active_downloads() and not dialogs.confirm(self, "Quit DS3 Mod Manager", CLOSE_CONFIRM_TEXT):
            event.ignore()
            return
        self.shutdown_downloads()
        super().closeEvent(event)

    # ----- links from the browser -----

    def handle_message(self, message: IpcMessage) -> None:
        """A message from a later launch (see :mod:`ds3modmanager.ipc`)."""
        if message.kind == "nxm" and message.url is not None:
            self.handle_link(message.url)
        else:
            self.bring_to_front()

    def bring_to_front(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.raise_()
        self.activateWindow()

    def handle_link(self, url: str) -> None:
        """Route an ``nxm://`` link: queue a Dark Souls III download, or pass another game's link on."""
        self.bring_to_front()
        try:
            link = parse_nxm(url)
        except NxmError as exc:
            self._link_problem(str(exc))
            return
        if link.is_ds3:
            self._queue_download(url, link.mod_id, link.file_id)
        else:
            self._forward_link(url, link.game)

    def _link_problem(self, text: str) -> None:
        """Report a link that could not be used: status bar plus the Mods tab's message area (never modal)."""
        self.statusBar().showMessage(text)
        self.mods_tab.add_message(text)
        self.tabs.setCurrentWidget(self.mods_tab)

    def _queue_download(self, url: str, mod_id: int, file_id: int) -> None:
        if self.downloads is None or self._downloads_stopped:
            self._link_problem("Downloads are not available right now, so the link was not used.")
            return
        try:
            self.downloads.submit_link(url)
        except (NxmError, DownloadManagerError) as exc:
            self._link_problem(str(exc))
            return
        self.tabs.setCurrentWidget(self.mods_tab)
        self.statusBar().showMessage(f"Download added: mod {mod_id}, file {file_id}.")

    def _previous_handler(self) -> tuple[HandlerRecord | None, str]:
        text = self.ctx.settings.nxm_previous_handler
        if not text:
            return None, ""
        try:
            return nxm.load_previous_handler(text), ""
        except NxmError as exc:
            return None, str(exc)

    def _forward_link(self, url: str, game: str) -> None:
        record, why = self._previous_handler()
        if record is None or not record.command or is_this_app(record, sys.executable):
            text = (f"This Mod Manager Download link is for {game}, not Dark Souls III. No other app is set up "
                    f"for {game} links, so it was not opened.")
            self._link_problem(f"{text} ({why})" if why else text)
            return
        program = ntpath.basename(record.program or "") or "the previous app"
        fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()  # the URL holds a key: keep only a hash
        now = time.monotonic()
        last = self._recent_forwards.get(fingerprint)
        if last is not None and now - last < FORWARD_REPEAT_SECONDS:
            self._link_problem(f"This {game} link was passed to {program} a moment ago, so it was not passed again "
                               "(this stops two apps from handing it back and forth).")
            return
        try:
            command = record.forward_command(url)
            start_process(command)
        except NxmError as exc:
            self._link_problem(f"Could not pass the {game} link to {program}: {exc}")
            return
        except OSError as exc:  # the command line holds the link's key: report only the reason
            self._link_problem(f"Could not start {program} for the {game} link ({exc.strerror or type(exc).__name__}).")
            return
        self._recent_forwards = {k: t for k, t in self._recent_forwards.items() if now - t < FORWARD_REPEAT_SECONDS}
        self._recent_forwards[fingerprint] = now
        self.statusBar().showMessage(f"Passed a {game} link to {program}")
