"""Wires the core objects together for the UI (no Qt imports)."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .core.config import AppPaths, Settings, detect_game_path, load_settings, save_settings
from .core.profiles import ProfileStore
from .core.saves import SaveManager, is_ds3_running


@dataclass
class AppContext:
    paths: AppPaths
    settings: Settings
    saves: SaveManager
    profiles: ProfileStore


def load_context(paths: AppPaths | None = None, steam_roots: Iterable[Path] | None = None) -> AppContext:
    """Load settings and build the managers. Auto-detects the game folder until one is set.

    ``steam_roots`` overrides where Steam is looked for (tests); the default is the usual install folders.
    """
    paths = paths or AppPaths.from_environment()
    settings = load_settings(paths)
    if not settings.game_path:
        found = detect_game_path(steam_roots)
        if found is not None:
            settings.game_path = str(found)
            save_settings(paths, settings)
    return AppContext(
        paths=paths,
        settings=settings,
        saves=SaveManager(paths, settings, is_game_running=is_ds3_running),
        profiles=ProfileStore(paths, settings),
    )
