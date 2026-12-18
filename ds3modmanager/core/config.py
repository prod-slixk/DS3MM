"""App settings, well-known paths, and SteamID64 / game-path auto-detection.

Pure Python (no Qt). All locations hang off :class:`AppPaths`, which takes an
explicit ``%APPDATA%`` root so tests can run against temp directories.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Iterable, Mapping

from ._fs import atomic_write_text

APP_DIR_NAME = "DS3ModManager"
DS3_SAVE_DIR_NAME = "DarkSoulsIII"
DS3_GAME_SUBPATH = Path("steamapps") / "common" / "DARK SOULS III" / "Game"

_STEAM_ID_RE = re.compile(r"[0-9]+")
_VDF_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')


class ConfigError(Exception):
    """A setting or environment value is missing or invalid."""


@dataclass(frozen=True)
class AppPaths:
    """Every on-disk location the app uses, derived from one ``%APPDATA%`` root."""

    appdata: Path

    @classmethod
    def from_environment(cls, env: Mapping[str, str] | None = None) -> "AppPaths":
        env = os.environ if env is None else env
        raw = env.get("APPDATA")
        if not raw:
            raise ConfigError("The APPDATA environment variable is not set.")
        return cls(appdata=Path(raw))

    @property
    def data_dir(self) -> Path:
        return self.appdata / APP_DIR_NAME

    @property
    def settings_file(self) -> Path:
        return self.data_dir / "settings.json"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def slots_dir(self) -> Path:
        return self.data_dir / "saves"

    @property
    def default_backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def ds3_save_root(self) -> Path:
        """``%APPDATA%\\DarkSoulsIII`` — holds one ``<SteamID64>`` folder per account."""
        return self.appdata / DS3_SAVE_DIR_NAME


@dataclass
class Settings:
    game_path: str | None = None
    me2_launcher_path: str | None = None
    backup_dir: str | None = None
    steam_id: str | None = None  # user override; None means auto-detect
    live_slot: str | None = None  # name of the slot currently in the live save file
    active_profile: str | None = None  # profile the Launch button uses

    def effective_backup_dir(self, paths: AppPaths) -> Path:
        return Path(self.backup_dir) if self.backup_dir else paths.default_backups_dir


def load_settings(paths: AppPaths) -> Settings:
    """Load settings, or defaults if absent.

    A corrupt file is moved aside to ``settings.json.corrupt`` (never deleted)
    and defaults are returned, so the app can still start.
    """
    f = paths.settings_file
    if not f.is_file():
        return Settings()
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("settings root must be an object")
    except (OSError, ValueError):
        os.replace(f, f.with_name(f.name + ".corrupt"))
        return Settings()
    known = {fld.name for fld in fields(Settings)}
    clean = {k: v for k, v in raw.items() if k in known and (v is None or isinstance(v, str))}
    return Settings(**clean)


def save_settings(paths: AppPaths, settings: Settings) -> None:
    atomic_write_text(paths.settings_file, json.dumps(asdict(settings), indent=2) + "\n")


def detect_steam_id(paths: AppPaths, override: str | None = None) -> str | None:
    """Return the SteamID64 folder name that holds the live DS3 save.

    ``override`` (from settings) wins but must be numeric. Otherwise the numeric
    folder under ``%APPDATA%\\DarkSoulsIII`` that contains a ``.sl2`` and was
    modified most recently is chosen; ``None`` if there is no such folder.
    """
    if override:
        if not _STEAM_ID_RE.fullmatch(override):
            raise ConfigError(f"Invalid SteamID64 override: {override!r} (digits only).")
        return override
    root = paths.ds3_save_root
    if not root.is_dir():
        return None
    scored: list[tuple[bool, float, str]] = []
    for child in root.iterdir():
        if not (child.is_dir() and _STEAM_ID_RE.fullmatch(child.name)):
            continue
        saves = [p for p in child.iterdir() if p.is_file() and p.suffix.lower() == ".sl2"]
        mtime = max((p.stat().st_mtime for p in saves), default=child.stat().st_mtime)
        scored.append((bool(saves), mtime, child.name))
    return max(scored)[2] if scored else None


def _default_steam_roots(env: Mapping[str, str] | None = None) -> list[Path]:
    env = os.environ if env is None else env
    roots = []
    for var in ("ProgramFiles(x86)", "ProgramFiles"):
        if env.get(var):
            roots.append(Path(env[var]) / "Steam")
    return roots


def _library_folders(steam_root: Path) -> list[Path]:
    libs = [steam_root]
    vdf = steam_root / "steamapps" / "libraryfolders.vdf"
    try:
        text = vdf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return libs
    libs.extend(Path(m.replace("\\\\", "\\")) for m in _VDF_PATH_RE.findall(text))
    return libs


def detect_game_path(steam_roots: Iterable[Path] | None = None) -> Path | None:
    """Find ``...\\steamapps\\common\\DARK SOULS III\\Game`` in any Steam library."""
    roots = list(steam_roots) if steam_roots is not None else _default_steam_roots()
    for root in roots:
        for lib in _library_folders(root):
            candidate = lib / DS3_GAME_SUBPATH
            if candidate.is_dir():
                return candidate
    return None
