"""App settings, well-known paths, and SteamID64 / game-path auto-detection.

Pure Python (no Qt). All locations hang off :class:`AppPaths`, which takes an
explicit ``%APPDATA%`` root so tests can run against temp directories.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Iterable, Mapping

from ._fs import atomic_write_text

APP_DIR_NAME = "DS3ModManager"
DS3_SAVE_DIR_NAME = "DarkSoulsIII"
DS3_GAME_SUBPATH = Path("steamapps") / "common" / "DARK SOULS III" / "Game"

# DS3 names each account's save folder after the SteamID64 in hexadecimal (16 digits, "01100001" first).
# The usual decimal form (17 digits, "7656119" first) is accepted too. Nothing looser: a folder a player
# made by hand, such as "20261217", must never be mistaken for the live save.
_HEX_ID_RE = re.compile(r"01100001[0-9a-fA-F]{8}")
_DECIMAL_ID_RE = re.compile(r"7656119[0-9]{10}")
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
    def default_mods_dir(self) -> Path:
        """Where downloaded mods are installed unless the user picks another folder."""
        return self.data_dir / "mods"

    @property
    def generated_dir(self) -> Path:
        return self.data_dir / "generated"

    @property
    def ds3_save_root(self) -> Path:
        """``%APPDATA%\\DarkSoulsIII`` — holds one folder per Steam account, named after its SteamID64 in hex."""
        return self.appdata / DS3_SAVE_DIR_NAME


@dataclass
class Settings:
    game_path: str | None = None
    me2_launcher_path: str | None = None
    me3_path: str | None = None  # me3.exe
    backup_dir: str | None = None
    steam_id: str | None = None  # user override; None means auto-detect
    live_slot: str | None = None  # name of the slot currently in the live save file
    active_profile: str | None = None  # profile the Launch button uses
    mods_dir: str | None = None  # mod library override; None means <data_dir>/mods
    nexus_api_key_protected: str | None = None  # DPAPI blob (base64) from core.secrets, never the key itself
    nxm_previous_handler: str | None = None  # JSON from core.nxm.dump_previous_handler; None = not registered

    def effective_backup_dir(self, paths: AppPaths) -> Path:
        return Path(self.backup_dir) if self.backup_dir else paths.default_backups_dir

    def effective_mods_dir(self, paths: AppPaths) -> Path:
        return Path(self.mods_dir) if self.mods_dir else paths.default_mods_dir


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _within(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _absolute_text(value: str | None, what: str) -> str:
    text = (value or "").strip()
    if not text or not (PureWindowsPath(text).is_absolute() or PurePosixPath(text).is_absolute()):
        raise ConfigError(f"The {what} must be an absolute path (got {value!r}).")
    return text


def _check_overlap(candidate: str, what: str, off_limits: Mapping[str, str]) -> None:
    for label, zone in off_limits.items():
        if _within(candidate, zone) or _within(zone, candidate):
            raise ConfigError(f"The {what} may not overlap {label} ({zone}): it is inside, equal to or contains it.")


def game_install_dirs(game_path: str | None) -> list[Path]:
    """The DS3 install folders to keep clear of: ``game_path`` and, if it is a ``Game`` folder, its parent."""
    if not game_path or not game_path.strip():
        return []
    game = Path(game_path.strip())
    dirs = [game]
    if game.name.casefold() == "game" and game.parent != game:
        dirs.append(game.parent)  # the "DARK SOULS III" folder
    return dirs


def validate_backup_dir(paths: AppPaths, value: str, settings: Settings | None = None) -> Path:
    """The backup folder must be absolute and must not overlap the save folder or the app's own data.

    A backup folder that is, contains or sits inside the live save folder or a slot folder would let
    backups be mistaken for saves (and overwritten). The default ``<data_dir>/backups`` and other
    subfolders of the data dir are fine. (The data dir itself and its ancestors are rejected too:
    they contain the slots, profiles and save folders checked below.) It must not overlap the mod
    library either: ``settings``' effective mods dir, or the default one when ``settings`` is None.
    """
    text = _absolute_text(value, "backup folder")
    mods_dir = settings.effective_mods_dir(paths) if settings is not None else paths.default_mods_dir
    _check_overlap(_norm(text), "backup folder", {
        "the Dark Souls III save folder": _norm(paths.ds3_save_root),
        "the save slots folder": _norm(paths.slots_dir),
        "the profiles folder": _norm(paths.profiles_dir),
        "the generated config folder": _norm(paths.generated_dir),
        "the mod library folder": _norm(mods_dir),
    })
    return Path(text)


def validate_mods_dir(paths: AppPaths, settings: Settings, value: str) -> Path:
    """The mod library must be absolute, not a drive root, and clear of saves, app data, backups and the game.

    Downloads are extracted and installed under it, so it must not equal, sit inside or contain the
    Dark Souls III save folder, the slots, profiles or generated folders, the default or effective
    backup folder, or the game install folder (``game_path`` and the ``DARK SOULS III`` folder above it).
    """
    text = _absolute_text(value, "mod library folder")
    candidate = _norm(text)
    if os.path.dirname(candidate) == candidate or PureWindowsPath(text).parent == PureWindowsPath(text):
        raise ConfigError(f"The mod library folder may not be the root of a drive ({text}).")
    off_limits = {
        "the Dark Souls III save folder": _norm(paths.ds3_save_root),
        "the save slots folder": _norm(paths.slots_dir),
        "the profiles folder": _norm(paths.profiles_dir),
        "the generated config folder": _norm(paths.generated_dir),
        "the default backup folder": _norm(paths.default_backups_dir),
        "the backup folder": _norm(settings.effective_backup_dir(paths)),
    }
    for game_dir in game_install_dirs(settings.game_path):
        off_limits[f"the game folder {game_dir}"] = _norm(game_dir)
    _check_overlap(candidate, "mod library folder", off_limits)
    return Path(text)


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
    # An unsafe value from a hand-edited file falls back to the default. The backup folder is checked
    # against the default mod library first; the mod library is then checked against that backup folder.
    mods_dir = clean.pop("mods_dir", None)
    if clean.get("backup_dir") is not None:
        try:
            validate_backup_dir(paths, clean["backup_dir"])
        except ConfigError:
            clean["backup_dir"] = None
    settings = Settings(**clean)
    if mods_dir is not None:
        try:
            validate_mods_dir(paths, settings, mods_dir)
            settings.mods_dir = mods_dir
        except ConfigError:
            pass
    return settings


def read_live_slot(paths: AppPaths) -> str | None:
    """The live slot as recorded on disk, with no side effects (never moves files aside).

    A missing, unreadable or malformed record means "unknown", i.e. None.
    """
    try:
        raw = json.loads(paths.settings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = raw.get("live_slot") if isinstance(raw, dict) else None
    return value if isinstance(value, str) else None


def save_settings(paths: AppPaths, settings: Settings) -> None:
    atomic_write_text(paths.settings_file, json.dumps(asdict(settings), indent=2) + "\n")


def _is_steam_id(text: str) -> bool:
    return bool(_HEX_ID_RE.fullmatch(text) or _DECIMAL_ID_RE.fullmatch(text))


def _other_form(steam_id: str) -> str:
    """The same SteamID64 in the other notation (decimal <-> the hexadecimal DS3 uses for its folders)."""
    return f"{int(steam_id):016x}" if _DECIMAL_ID_RE.fullmatch(steam_id) else str(int(steam_id, 16))


def detect_steam_id(paths: AppPaths, override: str | None = None) -> str | None:
    """Return the name of the account folder that holds the live DS3 save.

    ``override`` (from settings) wins. It must be a SteamID64, in decimal or in hexadecimal, and finds
    the account's folder in either form; it is returned as typed if there is no such folder.
    Otherwise the account folder under ``%APPDATA%\\DarkSoulsIII`` that contains a ``.sl2`` and was
    modified most recently is chosen; ``None`` if there is no such folder.
    """
    root = paths.ds3_save_root
    if override:
        if not _is_steam_id(override):
            raise ConfigError(
                f"Invalid SteamID64 override: {override!r}. Use the 17-digit SteamID64 (it starts with 7656119) "
                "or the name of the account's save folder (it starts with 01100001)."
            )
        return next((n for n in (override, _other_form(override)) if (root / n).is_dir()), override)
    if not root.is_dir():
        return None
    scored: list[tuple[bool, float, str]] = []
    for child in root.iterdir():
        if not (child.is_dir() and _is_steam_id(child.name)):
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
