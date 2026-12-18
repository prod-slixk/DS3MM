"""Save backup, restore, named slots and the vanilla <-> modded swap.

This is the data-loss-critical module. The rules it enforces:

* A timestamped backup of the live save is taken *first*, every time.
* The live file is only ever replaced by ``os.replace`` of a temp file that has
  already been fsynced and verified (size + sha256) against its source.
* Any failure before that replace leaves the live file untouched and removes
  the temp file.
* A slot copy that is about to be overwritten is archived into the backup
  folder first (if its content differs), and nothing is ever deleted: the app
  has no delete or prune operation, so there is never a way to reach zero
  copies of a save through it.
"""
from __future__ import annotations

import os
import re
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from . import _fs
from .config import AppPaths, ConfigError, Settings, detect_steam_id, save_settings

RESERVED_SLOTS = ("vanilla", "modded")
GAME_PROCESS = "DarkSoulsIII.exe"
PREFERRED_SAVE_NAME = "DS30000.sl2"

_SLOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,47}$")
_WINDOWS_DEVICE_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_BACKUP_RE = re.compile(r"^(\d{8}-\d{6}-\d{6})(?:-(\d+))?__([a-z0-9-]+)__(.+)$")
_TS_FORMAT = "%Y%m%d-%H%M%S-%f"


class SaveError(Exception):
    """A save operation failed or was refused. The live save is left as it was."""


class GameRunningError(SaveError):
    """Dark Souls III is running; swapping or restoring now could be overwritten by the game."""


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    created: datetime
    reason: str
    size: int


@dataclass(frozen=True)
class SwapResult:
    target: str
    previous_slot: str | None
    backup: BackupInfo | None
    noop: bool = False


def is_ds3_running(run: Callable = subprocess.run, platform: str = os.name) -> bool:
    """True if ``DarkSoulsIII.exe`` is running (Windows ``tasklist``). False if it cannot tell."""
    if platform != "nt":
        return False
    try:
        out = run(
            ["tasklist", "/FI", f"IMAGENAME eq {GAME_PROCESS}", "/NH"],
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return GAME_PROCESS.lower() in (out or "").lower()


def validate_slot_name(name: str) -> str:
    bad = (
        not isinstance(name, str)
        or not _SLOT_RE.match(name)
        or name.endswith((".", " "))
        or name.split(".")[0].strip().lower() in _WINDOWS_DEVICE_NAMES
    )
    if bad:
        raise SaveError(
            f"Invalid slot name {name!r}: use 1-48 letters, digits, spaces, '-', '_' or '.', "
            "starting with a letter or digit."
        )
    return name


class SaveManager:
    def __init__(
        self,
        paths: AppPaths,
        settings: Settings,
        *,
        now: Callable[[], datetime] = datetime.now,
        is_game_running: Callable[[], bool] | None = None,
    ) -> None:
        self.paths = paths
        self.settings = settings
        self._now = now
        self._is_game_running = is_game_running

    # ----- locations -----

    @property
    def backups_dir(self) -> Path:
        return self.settings.effective_backup_dir(self.paths)

    @property
    def current_slot(self) -> str | None:
        return self.settings.live_slot

    def live_dir(self) -> Path:
        try:
            steam_id = detect_steam_id(self.paths, self.settings.steam_id)
        except ConfigError as exc:
            raise SaveError(str(exc)) from exc
        folder = self.paths.ds3_save_root / steam_id if steam_id else None
        if folder is None or not folder.is_dir():
            raise SaveError(f"Could not find the Dark Souls III save folder under {self.paths.ds3_save_root}.")
        return folder

    def find_live_save(self) -> Path | None:
        """The ``.sl2`` in the SteamID folder (whatever its name), or None if there is none."""
        folder = self.live_dir()
        found = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".sl2")
        if len(found) <= 1:
            return found[0] if found else None
        preferred = [p for p in found if p.name.lower() == PREFERRED_SAVE_NAME.lower()]
        if preferred:
            return preferred[0]
        raise SaveError(f"Found more than one .sl2 file in {folder}; cannot tell which is the live save.")

    def _require_live(self) -> Path:
        live = self.find_live_save()
        if live is None:
            raise SaveError(f"There is no live save file in {self.live_dir()}.")
        return live

    # ----- guards -----

    def _check_game(self) -> None:
        if self._is_game_running is not None and self._is_game_running():
            raise GameRunningError("Dark Souls III is running. Close the game first, then try again.")

    @contextmanager
    def _io(self, what: str) -> Iterator[None]:
        try:
            yield
        except OSError as exc:
            raise SaveError(f"Failed while {what}: {exc}. The live save was not changed.") from exc

    def _persist(self, what: str) -> None:
        try:
            save_settings(self.paths, self.settings)
        except OSError as exc:
            raise SaveError(
                f"{what}, but the active slot could not be recorded in settings ({exc}). No save data was lost."
            ) from exc

    # ----- slots -----

    def _resolve_slot(self, name: str) -> str | None:
        """Existing slot directory name matching ``name`` case-insensitively (as NTFS would)."""
        validate_slot_name(name)
        root = self.paths.slots_dir
        if root.is_dir():
            for d in root.iterdir():
                if d.is_dir() and d.name.casefold() == name.casefold():
                    return d.name
        return None

    def slot_file(self, name: str) -> Path | None:
        resolved = self._resolve_slot(name)
        if resolved is None:
            return None
        files = sorted((self.paths.slots_dir / resolved).glob("*.sl2"))
        return files[0] if files else None

    def list_slots(self) -> list[str]:
        root = self.paths.slots_dir
        if not root.is_dir():
            return []
        names = [d.name for d in root.iterdir() if d.is_dir() and any(d.glob("*.sl2"))]
        reserved = [n for n in RESERVED_SLOTS if n in names]
        others = sorted((n for n in names if n not in RESERVED_SLOTS), key=str.casefold)
        return reserved + others

    def create_slot(self, name: str) -> Path:
        """New slot holding a copy of the live save. Never overwrites an existing slot."""
        validate_slot_name(name)
        if self._resolve_slot(name) is not None:
            raise SaveError(f"A slot named {name!r} already exists.")
        live = self._require_live()
        dest = self.paths.slots_dir / name / live.name
        with self._io(f"creating slot {name!r}"):
            _fs.copy_atomic(live, dest)
        return dest

    def seed_slots(self) -> list[str]:
        """First-run setup: create missing ``vanilla``/``modded`` slots from the live save."""
        live = self._require_live()
        missing = [n for n in RESERVED_SLOTS if self.slot_file(n) is None]
        if not missing:
            return []
        self._archive(live, "seed")
        for name in missing:
            with self._io(f"seeding slot {name!r}"):
                _fs.copy_atomic(live, self.paths.slots_dir / name / live.name)
        if self.settings.live_slot is None:
            self.settings.live_slot = "vanilla"
            self._persist("Slots were seeded")
        return missing

    def _store_live_in_slot(self, live: Path, slot: str) -> None:
        """Copy the live save back into ``slot``, archiving the slot's old copy if it differs."""
        existing = self.slot_file(slot)
        if existing is not None and _fs.sha256_of(existing) == _fs.sha256_of(live):
            return
        if existing is not None:
            self._archive(existing, f"slot-{slot}")
        resolved = self._resolve_slot(slot) or slot
        dest = existing or (self.paths.slots_dir / resolved / live.name)
        with self._io(f"saving your in-progress play into slot {slot!r}"):
            _fs.copy_atomic(live, dest)

    # ----- backups -----

    def _backup_path(self, reason: str, filename: str) -> Path:
        slug = re.sub(r"[^a-z0-9]+", "-", reason.lower()).strip("-") or "backup"
        stamp = self._now().strftime(_TS_FORMAT)
        path = self.backups_dir / f"{stamp}__{slug}__{filename}"
        counter = 1
        while path.exists():  # a backup must never overwrite another backup
            path = self.backups_dir / f"{stamp}-{counter}__{slug}__{filename}"
            counter += 1
        return path

    def _info(self, path: Path) -> BackupInfo | None:
        m = _BACKUP_RE.match(path.name)
        if not m or not path.is_file():
            return None
        return BackupInfo(path=path, created=datetime.strptime(m.group(1), _TS_FORMAT), reason=m.group(3), size=path.stat().st_size)

    def _archive(self, src: Path, reason: str) -> BackupInfo:
        dest = self._backup_path(reason, src.name)
        with self._io("creating a backup"):
            _fs.copy_atomic(src, dest)
        info = self._info(dest)
        assert info is not None
        return info

    def backup_live(self, reason: str = "manual") -> BackupInfo:
        return self._archive(self._require_live(), reason)

    def list_backups(self) -> list[BackupInfo]:
        root = self.backups_dir
        if not root.is_dir():
            return []
        infos = [i for p in root.iterdir() if (i := self._info(p)) is not None]
        return sorted(infos, key=lambda i: (i.created, i.path.name), reverse=True)

    def restore_backup(self, backup: BackupInfo | Path) -> None:
        """Replace the live save with a backup. The current live save is backed up first."""
        self._check_game()
        path = backup.path if isinstance(backup, BackupInfo) else Path(backup)
        try:
            inside = path.resolve().parent == self.backups_dir.resolve() and path.is_file()
        except OSError:
            inside = False
        if not inside:
            raise SaveError(f"{path} is not in the backup folder; refusing to restore it.")
        m = _BACKUP_RE.match(path.name)
        if not m:
            raise SaveError(f"{path.name} is not a backup created by this app.")
        live = self.find_live_save()
        if live is not None:
            self._archive(live, "pre-restore")
        dest = live or (self.live_dir() / m.group(4))
        with self._io("restoring the backup"):
            _fs.commit_staged(_fs.stage_copy(path, dest.parent, dest.name), dest)

    # ----- the swap -----

    def swap_to(self, target: str) -> SwapResult:
        """Make ``target`` the live save.

        Order of operations: (1) backup the live save, (2) copy it back into its
        own slot, (3) stage + verify the target copy beside the live file,
        (4) ``os.replace`` it in, (5) record the new live slot.
        """
        self._check_game()
        resolved = self._resolve_slot(target)
        source = self.slot_file(resolved) if resolved else None
        if resolved is None or source is None:
            raise SaveError(f"Save slot {target!r} does not exist.")
        live = self.find_live_save()
        previous = self.settings.live_slot
        if live is not None and previous is not None and previous.casefold() == resolved.casefold():
            return SwapResult(target=resolved, previous_slot=previous, backup=None, noop=True)

        backup = self._archive(live, "pre-swap") if live is not None else None  # 1
        if live is not None and previous is not None:
            self._store_live_in_slot(live, previous)  # 2
        dest = live or (self.live_dir() / source.name)
        with self._io("installing the target save"):
            tmp = _fs.stage_copy(source, dest.parent, dest.name)  # 3
            _fs.commit_staged(tmp, dest)  # 4
        self.settings.live_slot = resolved
        self._persist("The save was switched")  # 5
        return SwapResult(target=resolved, previous_slot=previous, backup=backup)
