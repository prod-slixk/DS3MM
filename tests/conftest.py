"""Shared fixtures. All tests run against temp dirs and fake .sl2 bytes — never real saves.

No test may use the network: :func:`no_network` makes every real connection attempt fail, and
:func:`offline_explore_tab` keeps the Explore Nexus tab's defaults (real client, worker thread,
browser) out of tests that don't bring their own fakes.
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
