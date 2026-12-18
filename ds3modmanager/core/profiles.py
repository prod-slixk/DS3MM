"""Mod profiles: one JSON file each under ``%APPDATA%\\DS3ModManager\\profiles``.

A profile *references* existing mod folders (it never copies or moves them), so
deleting a profile only ever deletes its small JSON file.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath

from ._fs import atomic_write_text, is_safe_name
from .config import AppPaths, Settings, save_settings


LOADER_ME3 = "me3"
LOADER_ME2 = "me2"  # Mod Engine 2
LOADERS = (LOADER_ME3, LOADER_ME2)


class ProfileError(Exception):
    """A profile operation was refused or a profile file is unusable."""


@dataclass
class Profile:
    name: str
    mod_folders: list[str] = field(default_factory=list)  # ordered: the top one wins where mods overlap
    offline: bool = True
    save_slot: str | None = None
    notes: str = ""
    loader: str = LOADER_ME3

    def missing_folders(self) -> list[str]:
        return [f for f in self.mod_folders if not Path(f).is_dir()]


def _is_absolute(path: str) -> bool:
    return PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute()


def _validate(profile: Profile) -> None:
    if not is_safe_name(profile.name):
        raise ProfileError(
            f"Invalid profile name {profile.name!r}: use 1-48 letters, digits, spaces, '-', '_' or '.', "
            "starting with a letter or digit."
        )
    for folder in profile.mod_folders:
        if not isinstance(folder, str) or not folder.strip() or not _is_absolute(folder):
            raise ProfileError(f"Mod folder {folder!r} must be an absolute path.")
    if profile.save_slot is not None and not is_safe_name(profile.save_slot):
        raise ProfileError(f"Invalid slot name {profile.save_slot!r} for profile {profile.name!r}.")
    if not isinstance(profile.offline, bool) or not isinstance(profile.notes, str):
        raise ProfileError("Profile fields have the wrong type.")
    if profile.loader not in LOADERS:
        raise ProfileError(f"Unknown mod loader {profile.loader!r} for profile {profile.name!r}.")


class ProfileStore:
    def __init__(self, paths: AppPaths, settings: Settings) -> None:
        self.paths = paths
        self.settings = settings
        self.broken: list[Path] = []  # unreadable profile files seen by the last list_profiles()

    # ----- helpers -----

    def _file(self, name: str) -> Path:
        return self.paths.profiles_dir / f"{name}.json"

    def _existing_name(self, name: str) -> str | None:
        """Stored profile name matching ``name`` case-insensitively (as NTFS would)."""
        if not is_safe_name(name):
            raise ProfileError(f"Invalid profile name {name!r}.")
        root = self.paths.profiles_dir
        if root.is_dir():
            for f in root.glob("*.json"):
                if f.stem.casefold() == name.casefold():
                    return f.stem
        return None

    def _load_file(self, path: Path) -> Profile:
        def bad(why: object) -> ProfileError:
            return ProfileError(f"Profile file {path.name} is unreadable: {why}")

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise bad(exc) from exc
        if not isinstance(raw, dict):
            raise bad("not a JSON object")
        folders = raw.get("mod_folders", [])
        if not isinstance(folders, list) or not all(isinstance(f, str) for f in folders):
            raise bad("mod_folders must be a list of strings")
        slot = raw.get("save_slot")
        if slot is not None and not isinstance(slot, str):
            raise bad("save_slot must be a string or null")
        profile = Profile(
            name=path.stem,  # the file name is the identity, never the contents
            mod_folders=list(folders),
            offline=raw.get("offline", True),
            save_slot=slot,
            notes=raw.get("notes", ""),
            loader=raw.get("loader", LOADER_ME3),  # files from before 1.4 name none
        )
        try:
            _validate(profile)
        except ProfileError as exc:
            raise bad(exc) from exc
        return profile

    def _write(self, profile: Profile, file_name: str | None = None) -> None:
        payload = {
            "name": profile.name,
            "mod_folders": list(profile.mod_folders),
            "offline": profile.offline,
            "save_slot": profile.save_slot,
            "notes": profile.notes,
            "loader": profile.loader,
        }
        try:
            atomic_write_text(self._file(file_name or profile.name), json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        except OSError as exc:
            raise ProfileError(f"Could not write profile {profile.name!r}: {exc}") from exc

    def _persist_settings(self) -> None:
        try:
            save_settings(self.paths, self.settings)
        except OSError as exc:
            raise ProfileError(f"Could not save settings: {exc}") from exc

    # ----- queries -----

    def list_profiles(self) -> list[Profile]:
        self.broken = []
        root = self.paths.profiles_dir
        if not root.is_dir():
            return []
        found: list[Profile] = []
        for f in sorted(root.glob("*.json")):
            try:
                found.append(self._load_file(f))
            except ProfileError:
                self.broken.append(f)
        return sorted(found, key=lambda p: p.name.casefold())

    def get(self, name: str) -> Profile:
        existing = self._existing_name(name)
        if existing is None:
            raise ProfileError(f"Profile {name!r} does not exist.")
        return self._load_file(self._file(existing))

    # ----- commands -----

    def create(self, profile: Profile) -> None:
        _validate(profile)
        if self._existing_name(profile.name) is not None:
            raise ProfileError(f"A profile named {profile.name!r} already exists.")
        self._write(profile)

    def update(self, profile: Profile, original_name: str | None = None) -> None:
        """Save changes to an existing profile; pass ``original_name`` to rename it.

        A rename writes the new file first and removes the old one only afterwards,
        so a failed write never loses the profile.
        """
        _validate(profile)
        original = self._existing_name(original_name or profile.name)
        if original is None:
            raise ProfileError(f"Profile {original_name or profile.name!r} does not exist.")
        if original.casefold() == profile.name.casefold():
            self._write(profile, file_name=original)
            return
        if self._existing_name(profile.name) is not None:
            raise ProfileError(f"A profile named {profile.name!r} already exists.")
        self._write(profile)
        try:
            self._file(original).unlink()
        except OSError as exc:
            raise ProfileError(f"Renamed to {profile.name!r} but could not remove the old file: {exc}") from exc
        if (self.settings.active_profile or "").casefold() == original.casefold():
            self.settings.active_profile = profile.name
            self._persist_settings()

    def duplicate(self, name: str, new_name: str | None = None) -> Profile:
        source = self.get(name)
        if new_name is None:
            new_name = f"{source.name} copy"
            n = 2
            while self._existing_name(new_name) is not None:
                new_name = f"{source.name} copy {n}"
                n += 1
        copy = replace(source, name=new_name, mod_folders=list(source.mod_folders))
        self.create(copy)
        return copy

    def delete(self, name: str) -> None:
        existing = self._existing_name(name)
        if existing is None:
            raise ProfileError(f"Profile {name!r} does not exist.")
        try:
            self._file(existing).unlink()
        except OSError as exc:
            raise ProfileError(f"Could not delete profile {existing!r}: {exc}") from exc
        if (self.settings.active_profile or "").casefold() == existing.casefold():
            self.settings.active_profile = None
            self._persist_settings()

    def set_active(self, name: str) -> None:
        existing = self._existing_name(name)
        if existing is None:
            raise ProfileError(f"Profile {name!r} does not exist.")
        self.settings.active_profile = existing
        self._persist_settings()
