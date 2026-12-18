"""Shared fixtures. All tests run against temp dirs and fake .sl2 bytes — never real saves.

No test may use the network or change the registry: :func:`no_network` makes every real connection
attempt fail, :func:`no_registry_writes` does the same for winreg writes, :func:`fake_nxm_registry`
points the nxm handler code at an in-memory registry, :func:`offline_explore_tab` keeps the Explore
Nexus tab's defaults (real client, worker thread, browser) out of tests that don't bring their own
fakes, and :func:`contained_download_ui` does the same for the download UI (process start, browser,
Explorer, key-check thread).
"""
from __future__ import annotations

import os
import socket
import urllib.request
from pathlib import Path

import pytest

# Must be set before any QApplication exists: the UI tests run without a display.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from ds3modmanager.core.config import AppPaths
from ds3modmanager.core.nexus import ModPage, NexusError


class NetworkAccessBlocked(RuntimeError):
    """A test tried to open a real network connection."""


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Make any real network attempt raise at once, and fail the test even if the error was caught."""
    attempts: list[str] = []

    def blocked(*args, **kwargs):
        attempts.append(repr(args)[:200])
        raise NetworkAccessBlocked("tests must never use the network")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(urllib.request, "urlopen", blocked)
    yield attempts
    assert not attempts, f"a test tried to use the network: {attempts}"


class RegistryWriteBlocked(RuntimeError):
    """A test tried to change the real Windows registry."""


_WINREG_WRITERS = ("CreateKey", "CreateKeyEx", "DeleteKey", "DeleteKeyEx", "DeleteValue", "SetValue", "SetValueEx",
                   "SaveKey", "LoadKey", "ConnectRegistry")


@pytest.fixture(autouse=True)
def no_registry_writes(monkeypatch):
    """Make every winreg function that could change the registry raise, and fail the test if one was called.

    Reading stays possible, but no test needs it: the nxm handler code is tested with a fake backend.
    """
    try:
        import winreg
    except ImportError:  # not Windows: there is no registry to protect
        yield []
        return
    attempts: list[str] = []

    def make_blocker(name: str):
        def blocked(*args, **kwargs):
            attempts.append(name)
            raise RegistryWriteBlocked(f"tests must never write to the registry (winreg.{name})")
        return blocked

    for name in _WINREG_WRITERS:
        if hasattr(winreg, name):
            monkeypatch.setattr(winreg, name, make_blocker(name))
    yield attempts
    assert not attempts, f"a test tried to change the registry: {attempts}"


class FakeNxmRegistry:
    """An in-memory ``HKCU\\Software\\Classes\\nxm`` (see core.nxm.RegistryBackend). Empty at the start."""

    def __init__(self) -> None:
        self.tree = None
        self.calls: list[str] = []

    def read_tree(self):
        self.calls.append("read")
        return self.tree

    def delete_tree(self) -> None:
        self.calls.append("delete")
        self.tree = None

    def write_tree(self, tree) -> None:
        from ds3modmanager.core.nxm import RegKey

        self.calls.append("write")
        self.tree = RegKey(name="nxm", values=tree.values, subkeys=tree.subkeys)


@pytest.fixture(autouse=True)
def fake_nxm_registry(monkeypatch) -> FakeNxmRegistry:
    """Every nxm handler call without an explicit backend uses an in-memory registry, never the real one.

    This covers the Settings tab, which reads the current handler whenever it is shown. Tests that
    check registration either patch ``nxm.read_handler`` / ``register_handler`` / ``restore_handler``
    or use this fixture's backend.
    """
    from ds3modmanager.core import nxm

    backend = FakeNxmRegistry()
    monkeypatch.setattr(nxm, "default_backend", lambda: backend)
    return backend


@pytest.fixture(autouse=True)
def contained_download_ui(monkeypatch):
    """The download UI's hooks to the outside world in tests: no process start, no browser or Explorer,
    the API key check runs inline. Anything that reaches these defaults fails the test.

    Tests that expect one of these calls patch it again with their own recorder.
    """
    try:
        from ds3modmanager.ui import main_window, mods_tab, settings_tab
    except ImportError:  # PySide6 missing: there are no UI tests to protect
        yield None
        return
    calls: list[str] = []
    monkeypatch.setattr(main_window, "start_process", lambda command: calls.append("main_window.start_process"))
    monkeypatch.setattr(mods_tab, "open_url", lambda url: calls.append(f"mods_tab.open_url {url!r}"))
    monkeypatch.setattr(mods_tab, "move_to_trash", lambda folder: calls.append(f"mods_tab.move_to_trash {folder}"))
    monkeypatch.setattr(settings_tab, "open_url", lambda url: calls.append(f"settings_tab.open_url {url!r}"))
    monkeypatch.setattr(settings_tab, "run_in_thread", lambda job: job())
    yield calls
    assert not calls, f"a test reached an unpatched outside-world hook: {calls}"


class OfflineNexusClient:
    """Stands in for NexusClient in UI tests that don't pass their own client: empty results, no network."""

    def __init__(self, *args, **kwargs) -> None:
        self.calls: list[tuple] = []

    def search_mods(self, search="", sort=None, offset=0, count=20) -> ModPage:
        self.calls.append(("search_mods", search, sort, offset, count))
        return ModPage(mods=(), total=0, offset=offset)

    def fetch_image(self, url: str) -> bytes:
        self.calls.append(("fetch_image", url))
        raise NexusError("offline")


@pytest.fixture(autouse=True)
def offline_explore_tab(monkeypatch):
    """The Explore tab's defaults in tests: offline client, jobs run inline, the browser is never opened.

    Tests that need something else pass ``client=`` / ``run_in_background=`` or patch these again.
    """
    try:
        from ds3modmanager.ui import explore_tab
    except ImportError:  # PySide6 missing: there are no UI tests to protect
        yield None
        return
    opened: list[str] = []
    monkeypatch.setattr(explore_tab, "NexusClient", OfflineNexusClient)
    monkeypatch.setattr(explore_tab, "run_in_thread", lambda job: job())
    monkeypatch.setattr(explore_tab, "open_url", opened.append)
    yield explore_tab
    assert not opened, f"a test opened a browser without patching open_url: {opened}"


@pytest.fixture
def appdata(tmp_path: Path) -> Path:
    """A fake %APPDATA% root."""
    root = tmp_path / "AppData"
    root.mkdir()
    return root


@pytest.fixture
def paths(appdata: Path) -> AppPaths:
    return AppPaths(appdata=appdata)


# ----- shared by the download UI tests (PySide6 is imported only when one of these is used) -----


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class DialogLog:
    """What the UI asked or told the user; ``answer`` is what every confirm() returns."""

    def __init__(self) -> None:
        self.answer = True
        self.confirms: list[str] = []
        self.errors: list[tuple[str, str]] = []
        self.infos: list[tuple[str, str]] = []

    @property
    def all_text(self) -> str:
        return "\n".join([*self.confirms, *(" ".join(pair) for pair in self.errors + self.infos)])

    @property
    def shown(self) -> int:
        return len(self.confirms) + len(self.errors) + len(self.infos)


@pytest.fixture
def dialog_log(monkeypatch) -> DialogLog:
    """Replace every modal dialog with a recorder."""
    from ds3modmanager.ui import dialogs

    log = DialogLog()

    def confirm(_parent, _title, text) -> bool:
        log.confirms.append(text)
        return log.answer

    monkeypatch.setattr(dialogs, "confirm", confirm)
    monkeypatch.setattr(dialogs, "show_error", lambda _p, title, text: log.errors.append((title, text)))
    monkeypatch.setattr(dialogs, "show_info", lambda _p, title, text: log.infos.append((title, text)))
    return log


@pytest.fixture
def ui_ctx(qapp, dialog_log, paths: AppPaths):
    """A real AppContext over a temp %APPDATA%, with dialogs recorded."""
    from ds3modmanager.context import load_context

    return load_context(paths, steam_roots=[])


def s1mm_handler_tree(exe: str = r"D:\S1MM\S1ModManager.exe", command_args: str = '"%1"'):
    """An nxm registration shaped like another mod manager's."""
    from ds3modmanager.core.nxm import REG_SZ, RegKey, RegValue

    return RegKey(
        name="nxm",
        values=(RegValue("", REG_SZ, "URL:NXM Protocol"), RegValue("URL Protocol", REG_SZ, "")),
        subkeys=(RegKey(name="shell", subkeys=(RegKey(name="open", subkeys=(
            RegKey(name="command", values=(RegValue("", REG_SZ, f'"{exe}" {command_args}'),)),
        )),)),),
    )


@pytest.fixture
def other_app_tree():
    """Factory for another app's nxm registration (see :func:`s1mm_handler_tree`)."""
    return s1mm_handler_tree
