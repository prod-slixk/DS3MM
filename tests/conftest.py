"""Shared fixtures. All tests run against temp dirs and fake .sl2 bytes — never real saves."""
from __future__ import annotations

from pathlib import Path

import pytest

from ds3modmanager.core.config import AppPaths


@pytest.fixture
def appdata(tmp_path: Path) -> Path:
    """A fake %APPDATA% root."""
    root = tmp_path / "AppData"
    root.mkdir()
    return root


@pytest.fixture
def paths(appdata: Path) -> AppPaths:
    return AppPaths(appdata=appdata)
