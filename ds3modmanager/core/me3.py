"""me3 integration: turn a profile into a ``.me3`` file and the command that launches it.

Facts (me3 0.13, read from its source): ``me3.exe launch --auto-detect --profile <file.me3> [--exe <game>]``
starts the game named in the profile and keeps running until the game exits. Where two packages hold the
same file, the LAST one listed wins, so this app's "top mod wins" order is written in reverse. A DLL is
identified by its file name, so each name may appear only once. ``start_online = false`` makes me3 block
the game's official servers.

The generated file goes to the app's own data folder. It never sets ``savefile``: the app's save slots
decide which save is used.
"""
from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import modfiles
from ._toml import toml_string
from .modfiles import ModContents, NativeDll

ME3_EXE_NAME = "me3.exe"
ME3_COMPANIONS = ("me3-launcher.exe", "me3_mod_host.dll")  # me3 looks for these beside me3.exe
PROFILE_FILENAME = "darksouls3.me3"
LOG_FILENAME = "me3-launch.log"
GAME_ID = "darksouls3"


def detect_me3_path(env: Mapping[str, str] | None = None, drives: Iterable[Path] | None = None,
                    which: Callable[[str], str | None] = shutil.which) -> Path | None:
    """``me3.exe`` where its installer puts it, on PATH, or in an ``me3`` folder at the top of a drive."""
    env = os.environ if env is None else env
    candidates: list[Path] = []
    local = env.get("LOCALAPPDATA")
    if local:
        programs = Path(local) / "Programs"
        candidates += [programs / "garyttierney" / "me3" / "bin" / ME3_EXE_NAME, programs / "me3" / "bin" / ME3_EXE_NAME]
    on_path = which("me3")
    if on_path:
        candidates.append(Path(on_path))
    for drive in _drives() if drives is None else drives:
        candidates += [Path(drive) / "me3" / "bin" / ME3_EXE_NAME, Path(drive) / "me3" / ME3_EXE_NAME]
    for candidate in candidates:
        try:
            if candidate.is_file() and not missing_companions(candidate):
                return candidate
        except OSError:
            continue
    return None


def _drives() -> list[Path]:
    listdrives = getattr(os, "listdrives", None)  # Windows, Python 3.12+
    if listdrives is None:
        return []
    try:
        return [Path(d) for d in listdrives()]
    except OSError:
        return []


def missing_companions(exe: Path) -> list[str]:
    return [name for name in ME3_COMPANIONS if not (Path(exe).parent / name).is_file()]


# ----- what a profile loads -----


@dataclass(frozen=True)
class DllCopy:
    """A DLL to copy from one mod into the folder of another that expects it there, before the start."""

    source: Path
    target: Path
    folder: Path


@dataclass(frozen=True)
class LoadSet:
    """Everything one launch loads, in me3's own order (a later package wins)."""

    packages: tuple[Path, ...] = ()
    natives: tuple[NativeDll, ...] = ()
    copies: tuple[DllCopy, ...] = ()
    disable_arxan: bool | None = None
    mem_patch: bool | None = None
    heap_size: int | None = None
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def build_load_set(mods: list[ModContents], dll_library: Iterable[Path] = ()) -> LoadSet:
    """Combine ``mods`` (top of the profile first) into one launch.

    A DLL a mod expects but doesn't hold is taken from another mod of the profile, or from the DLL mods in
    ``dll_library``, by copying it next to the settings file its author made for it. If one DLL is offered
    more than once, the copy that belongs to a game-file mod is used before a stand-alone one, then the
    mod nearer the top.
    """
    warnings: list[str] = []
    notes: list[str] = []
    copies: list[DllCopy] = []
    offers: dict[str, list[tuple[bool, int, int, NativeDll, ModContents]]] = {}
    supplied_from: set[Path] = set()
    search = [m.folder for m in mods if not m.packages] + [m.folder for m in mods if m.packages] + list(dll_library)

    for index, mod in enumerate(mods):
        natives = list(mod.natives)
        sources = modfiles.dll_sources(mod, search)
        for dll in mod.missing:
            source = sources.get(dll.name)
            if source is not None:
                copies.append(DllCopy(source, dll.path, mod.folder))
                supplied_from.add(source)
                natives.append(dll)
                notes.append(f"{dll.name} is copied into {mod.folder.name}, which needs it. Nothing is overwritten.")
            else:
                warnings.append(
                    f"{mod.folder.name} expects {dll.name}, which isn't installed. The mod may crash or misbehave "
                    "until you download it (see the mod's Nexus page)."
                )
        for position, dll in enumerate(natives):
            offers.setdefault(dll.name.casefold(), []).append((not mod.packages, index, position, dll, mod))

    chosen = []
    for group in offers.values():
        group.sort(key=lambda offer: offer[:3])
        chosen.append(group[0])
        for _alone, _index, _position, dll, mod in group[1:]:
            if dll.path not in supplied_from:
                notes.append(f"{dll.name} is in more than one mod. The one in {group[0][4].folder.name} is used, "
                             f"not the one in {mod.folder.name}.")
    chosen.sort(key=lambda offer: offer[1:3])

    def first(name: str) -> Any:
        return next((value for mod in mods if (value := getattr(mod, name)) is not None), None)

    return LoadSet(
        packages=tuple(package for mod in reversed(mods) for package in mod.packages),
        natives=tuple(offer[3] for offer in chosen),
        copies=tuple(copies),
        disable_arxan=first("disable_arxan"),
        mem_patch=first("mem_patch"),
        heap_size=first("heap_size"),
        warnings=tuple(warnings),
        notes=tuple(notes),
    )


# ----- the generated profile -----


def _bool(value: bool) -> str:
    return "true" if value else "false"


def render_me3_profile(title: str, loads: LoadSet, *, offline: bool) -> str:
    shown = "".join(c if c.isprintable() else " " for c in title)
    lines = [
        f"# Generated by DS3 Mod Manager for profile: {shown}",
        "# Rewritten on every launch - edit the profile in the app instead.",
        "",
        'profileVersion = "v1"',
        f"start_online = {_bool(not offline)}",
    ]
    if loads.disable_arxan is not None:
        lines.append(f"disable_arxan = {_bool(loads.disable_arxan)}")
    if loads.mem_patch is not None:
        lines.append(f"mem_patch = {_bool(loads.mem_patch)}")
    if loads.heap_size is not None:
        lines.append(f"mem_patch_heap_size = {loads.heap_size}")
    lines += ["", "[[supports]]", f"game = {toml_string(GAME_ID)}"]
    for number, package in enumerate(loads.packages, start=1):
        lines += ["", "[[packages]]", f"id = {toml_string(f'mod-{number}')}", f"path = {toml_string(str(package))}"]
    for dll in loads.natives:
        lines += ["", "[[natives]]", f"path = {toml_string(str(dll.path))}"]
        if dll.optional:
            lines.append("optional = true")
        if dll.load_early:
            lines.append("load_early = true")
        if dll.initializer:
            if "function" in dll.initializer:
                lines.append(f"initializer = {{ function = {toml_string(dll.initializer['function'])} }}")
            else:
                lines.append(f"initializer = {{ delay = {{ ms = {int(dll.initializer['delay']['ms'])} }} }}")
        if dll.finalizer:
            lines.append(f"finalizer = {toml_string(dll.finalizer)}")
    return "\n".join(lines) + "\n"


def build_me3_command(me3: Path, profile: Path, game_exe: Path | None = None) -> list[str]:
    command = [str(me3), "launch", "--auto-detect", "--profile", str(profile)]
    if game_exe is not None:
        command += ["--exe", str(game_exe)]
    return command
