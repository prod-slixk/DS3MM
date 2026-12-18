"""What a mod folder gives the game: asset folders ("packages") and DLLs ("natives").

Pure Python, read-only except :func:`copy_dll`. Three shapes are understood:

* a folder with a ``.me3`` profile written by the mod's author: the profile names the packages and DLLs;
* a game-file mod (``parts/``, ``msg/``, ``Data0.bdt`` ...), plus any DLLs in its ``natives`` folder;
* a DLL mod. If it ships one build per loader, the me3 build is used.

An author's ``.me3`` file is data, not trusted configuration: only files inside the mod folder are ever
used, and its ``savefile``, ``start_online`` and debug settings are ignored, because the profile's save
slot and offline setting decide those.
"""
from __future__ import annotations

import os
import shutil
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ._fs import is_link_like, windows_component_problem

ME3_SUFFIX = ".me3"
NATIVES_DIR = "natives"
DS3_GAME_IDS = frozenset({"darksouls3", "ds3"})
MAX_PROFILE_BYTES = 256 * 1024
MAX_DEPTH = 4

DS3_ASSET_DIRS = frozenset({
    "action", "chr", "cutscene", "event", "facegen", "font", "map", "menu", "movie", "msg", "mtd", "obj",
    "other", "param", "parts", "remo", "script", "sfx", "shader", "sound",
})
DS3_ROOT_FILES = frozenset({"data0.bdt"})
LOADER_FILES = frozenset({"dinput8.dll", "modengine.ini"})  # Mod Engine 1 loader files, not mod content
_LOADER_DLLS = LOADER_FILES | {"modengine2.dll", "me3_mod_host.dll"}  # never a mod, even if a mod ships them
_IGNORED_DIRS = frozenset({"__macosx"})
_ME3_DIR_NAMES = frozenset({"me3", "modengine3", "mod engine 3", "modengine 3"})
_ME2_DIR_NAMES = frozenset({"me2", "modengine2", "mod engine 2", "modengine 2", "modengine", "mod engine"})


class ModContentError(Exception):
    """A mod folder can't be used as it is; the text says why."""


@dataclass(frozen=True)
class NativeDll:
    """One DLL to load, with the load settings its author gave it."""

    path: Path
    optional: bool = False
    load_early: bool = False
    initializer: Mapping[str, Any] | None = None
    finalizer: str | None = None
    declared: bool = False  # named by the author's .me3 profile

    @property
    def name(self) -> str:
        return self.path.name


@dataclass(frozen=True)
class ModContents:
    folder: Path
    packages: tuple[Path, ...] = ()  # in me3 order: a later one wins
    natives: tuple[NativeDll, ...] = ()
    missing: tuple[NativeDll, ...] = ()  # DLLs the mod expects that aren't in the folder
    disable_arxan: bool | None = None
    mem_patch: bool | None = None
    heap_size: int | None = None
    profile: Path | None = None
    notes: tuple[str, ...] = field(default=())

    @property
    def needs_me3(self) -> bool:
        return bool(self.natives or self.missing)


# ----- looking through a folder -----


def _entries(folder: Path) -> list[os.DirEntry]:
    with os.scandir(folder) as it:
        return sorted(it, key=lambda e: e.name.casefold())


def _real_dir(entry: os.DirEntry) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False) and not is_link_like(entry.stat(follow_symlinks=False))
    except OSError:
        return False


def is_loose_root(folder: Path) -> bool:
    """True if ``folder`` directly holds a DS3 asset folder or ``Data0.bdt``."""
    for entry in _entries(folder):
        lower = entry.name.casefold()
        if lower in DS3_ASSET_DIRS and _real_dir(entry):
            return True
        if lower in DS3_ROOT_FILES and entry.is_file(follow_symlinks=False):
            return True
    return False


def find_loose_roots(folder: Path) -> list[Path]:
    """Mod roots inside ``folder``, searched breadth-first to depth 4; nothing below a root is searched."""
    roots: list[Path] = []
    level = [Path(folder)]
    for _depth in range(MAX_DEPTH + 1):
        following: list[Path] = []
        for current in level:
            if is_loose_root(current):
                roots.append(current)
                continue
            following.extend(Path(e.path) for e in _entries(current)
                             if _real_dir(e) and e.name.casefold() not in _IGNORED_DIRS)
        level = following
        if not level:
            break
    return roots


def _walk_files(folder: Path, suffix: str, max_depth: int | None = None, skip: Iterable[Path] = ()) -> list[Path]:
    """Files ending in ``suffix``, shallowest first, never through a link and never inside ``skip``."""
    found: list[Path] = []
    skipped = {os.path.normcase(str(p)) for p in skip}
    level, depth = [Path(folder)], 0
    while level and (max_depth is None or depth <= max_depth):
        following: list[Path] = []
        for current in level:
            for entry in _entries(current):
                if _real_dir(entry):
                    if entry.name.casefold() not in _IGNORED_DIRS and os.path.normcase(entry.path) not in skipped:
                        following.append(Path(entry.path))
                elif entry.name.casefold().endswith(suffix) and entry.is_file(follow_symlinks=False):
                    found.append(Path(entry.path))
        level, depth = following, depth + 1
    return found


def pick_dlls(folder: Path, skip: Iterable[Path] = (), *, required: bool = True) -> list[Path]:
    """The DLLs of ``folder`` that me3 should load, shallowest first.

    Mod Engine 1's own loader is never one of them. A mod may ship one build per loader in folders such
    as ``me3`` and ``ModEngine2``: the me3 build is used. With ``required`` false (DLLs found next to
    game files), builds made for Mod Engine 2, and a bundled copy of it, are left out altogether.
    Raises :class:`ModContentError` if several builds of one DLL remain and nothing tells them apart.
    """
    root = Path(folder)
    groups: dict[str, list[tuple[Path, frozenset[str]]]] = {}
    for path in _walk_files(root, ".dll", skip=skip):
        name = path.name.casefold()
        if name in _LOADER_DLLS:
            continue
        tags = frozenset(part.casefold() for part in path.relative_to(root).parts[:-1])
        groups.setdefault(name, []).append((path, tags))
    picked: list[Path] = []
    for builds in groups.values():
        for_me3 = [b for b in builds if b[1] & _ME3_DIR_NAMES]
        neutral = [b for b in builds if not b[1] & _ME2_DIR_NAMES]
        choice = for_me3 or neutral or (builds if required else [])
        if not choice:
            continue
        if len(choice) > 1:
            places = ", ".join(str(b[0].parent.relative_to(root)) for b in choice)
            raise ModContentError(
                f"This mod holds several versions of {choice[0][0].name} ({places}). "
                "Keep the one you want in the mod's folder and remove the others."
            )
        picked.append(choice[0][0])
    return picked


# ----- the author's .me3 profile -----


def _tables(data: Mapping[str, Any], *names: str) -> list[Mapping[str, Any]]:
    for name in names:
        value = data.get(name)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, Mapping)]
        if isinstance(value, Mapping):
            return [value]
    return []


def load_me3_profile(path: Path) -> dict[str, Any]:
    """The parsed ``.me3`` file. Raises :class:`ModContentError` if it can't be read."""
    try:
        if os.lstat(path).st_size > MAX_PROFILE_BYTES:
            raise ModContentError(f"{path.name} is too large to be a me3 profile.")
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:  # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        raise ModContentError(f"{path.name} can't be read as a me3 profile: {exc}") from None


def _for_ds3(data: Mapping[str, Any]) -> bool:
    games = [str(t.get("game", "")).casefold() for t in _tables(data, "supports")]
    return not games or any(game in DS3_GAME_IDS for game in games)


def find_me3_profiles(folder: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Readable ``.me3`` profiles for Dark Souls III that list a package or a DLL, shallowest first."""
    found: list[tuple[Path, dict[str, Any]]] = []
    for path in _walk_files(Path(folder), ME3_SUFFIX, max_depth=MAX_DEPTH):
        try:
            data = load_me3_profile(path)
        except ModContentError:
            continue
        if _for_ds3(data) and (_tables(data, "packages", "package") or _tables(data, "natives", "native")):
            found.append((path, data))
    return found


def _safe_parts(raw: object) -> tuple[str, ...] | None:
    """Path components of a profile's ``path``, without drive, ``.`` or ``..``; None if it isn't usable."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = [p for p in raw.strip().replace("\\", "/").split("/") if p not in ("", ".")]
    if parts and len(parts[0]) == 2 and parts[0][1] == ":":
        parts = parts[1:]
    if not parts or any(p == ".." or windows_component_problem(p) for p in parts):
        return None
    return tuple(parts)


def _locate(parts: tuple[str, ...], base: Path, root: Path, want_dir: bool) -> Path | None:
    """``parts`` under the profile's folder, or the longest tail of it that exists in the mod folder.

    Authors write paths for where they expect the files to be copied, for example
    ``profiles/MyMod/natives``; matching the tail finds the same files where this app keeps them.
    """
    root_real = os.path.normcase(os.path.realpath(root))
    for start in range(len(parts)):
        for anchor in (base, root):
            candidate = anchor.joinpath(*parts[start:])
            try:
                if not (candidate.is_dir() if want_dir else candidate.is_file()):
                    continue
            except OSError:
                continue
            real = os.path.normcase(os.path.realpath(candidate))
            if real == root_real or real.startswith(root_real.rstrip(os.sep) + os.sep):
                return candidate
    return None


def _initializer(value: object) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    function = value.get("function")
    if isinstance(function, str) and function:
        return {"function": function}
    delay = value.get("delay")
    ms = delay.get("ms") if isinstance(delay, Mapping) else None
    if isinstance(ms, int) and not isinstance(ms, bool) and ms >= 0:
        return {"delay": {"ms": ms}}
    return None


def _names(value: object) -> list[tuple[str, bool]]:
    found = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, Mapping) and isinstance(item.get("id"), str):
            found.append((item["id"].casefold(), item.get("optional") is True))
    return found


def _ordered(items: list[tuple[str, Mapping[str, Any], Any]]) -> list[Any]:
    """``items`` (id, table, value) in file order, adjusted for ``load_after`` / ``load_before``."""
    ids = [item[0] for item in items]
    before: dict[int, set[int]] = {i: set() for i in range(len(items))}  # i comes after these
    for index, (_id, table, _value) in enumerate(items):
        for name, _optional in _names(table.get("load_after")):
            before[index].update(j for j, other in enumerate(ids) if other == name and j != index)
        for name, _optional in _names(table.get("load_before")):
            for j, other in enumerate(ids):
                if other == name and j != index:
                    before[j].add(index)
    done: list[int] = []
    while len(done) < len(items):
        ready = next((i for i in range(len(items)) if i not in done and before[i] <= set(done)), None)
        if ready is None:
            raise ModContentError("The mod's me3 profile has a load order that goes round in circles.")
        done.append(ready)
    return [items[i][2] for i in done]


def _option(data: Mapping[str, Any], *names: str) -> bool | None:
    for name in names:
        if isinstance(data.get(name), bool):
            return data[name]
    return None


def _from_profile(folder: Path, path: Path, data: Mapping[str, Any]) -> ModContents:
    base, notes = path.parent, []
    packages: list[tuple[str, Mapping[str, Any], Path]] = []
    lost_package = False
    for table in _tables(data, "packages", "package"):
        if table.get("enabled") is False:
            continue
        raw = table.get("path", table.get("source"))
        parts = _safe_parts(raw)
        found = _locate(parts, base, folder, want_dir=True) if parts else (base if raw in (".", "./") else None)
        if found is None:
            lost_package = True
            notes.append(f"{path.name} lists the folder {str(raw)[:120]!r}, which isn't in this download.")
            continue
        packages.append((str(table.get("id") or raw).casefold(), table, found))
    if lost_package and not packages:
        roots = find_loose_roots(folder)
        if len(roots) == 1:
            packages.append(("", {}, roots[0]))
            notes.append(f"Using the game files in {roots[0].name!r} instead.")

    natives: list[tuple[str, Mapping[str, Any], NativeDll]] = []
    missing: list[NativeDll] = []
    for table in _tables(data, "natives", "native"):
        if table.get("enabled") is False:
            continue
        parts = _safe_parts(table.get("path"))
        if parts is None or not parts[-1].casefold().endswith(".dll"):
            notes.append(f"Ignored the DLL path {str(table.get('path'))[:120]!r} in {path.name}.")
            continue
        found = _locate(parts, base, folder, want_dir=False)
        finalizer = table.get("finalizer")
        dll = NativeDll(
            path=found or _expected_place(parts, base, folder),
            optional=table.get("optional") is True,
            load_early=table.get("load_early") is True,
            initializer=_initializer(table.get("initializer")),
            finalizer=finalizer if isinstance(finalizer, str) and finalizer else None,
            declared=True,
        )
        if found is not None:
            natives.append((dll.name.casefold(), table, dll))
        else:
            missing.append(dll)
    heap = data.get("mem_patch_heap_size")
    if isinstance(data.get("savefile"), str):
        notes.append("The author's own save file setting isn't used: this app's save slots keep modded saves apart.")
    return ModContents(
        folder=folder,
        packages=tuple(_ordered(packages)),
        natives=tuple(_ordered(natives)),
        missing=tuple(missing),
        disable_arxan=_option(data, "disable_arxan"),
        mem_patch=_option(data, "mem_patch", "patch_mem"),
        heap_size=heap if isinstance(heap, int) and not isinstance(heap, bool) and 0 < heap < 2**32 else None,
        profile=path,
        notes=tuple(notes),
    )


def _expected_place(parts: tuple[str, ...], base: Path, folder: Path) -> Path:
    """Where a DLL that isn't there yet belongs: its named folder if that exists, else ``natives``."""
    parent = _locate(parts[:-1], base, folder, want_dir=True) if len(parts) > 1 else base
    return (parent or base / NATIVES_DIR) / parts[-1]


# ----- the whole mod -----


def read_mod(folder: Path) -> ModContents:
    """What ``folder`` contributes to a launch. Raises :class:`ModContentError` if that can't be decided.

    A folder in which nothing is recognised is passed on as one package, as earlier versions did.
    """
    folder = Path(folder)
    try:
        profiles = find_me3_profiles(folder)
        if profiles:
            contents = _from_profile(folder, *profiles[0])
            if len(profiles) > 1:
                others = ", ".join(path.name for path, _data in profiles[1:6])
                contents = replace(contents, notes=contents.notes + (
                    f"This mod has several me3 profiles. {profiles[0][0].name} is used, not {others}.",))
            if contents.packages or contents.needs_me3:
                return contents
        roots = find_loose_roots(folder)
        if len(roots) > 1 and folder not in roots:
            raise ModContentError(
                f"This folder holds several mod folders ({', '.join(r.name for r in roots[:6])}). "
                "Add the one you want to the profile instead."
            )
        if roots:
            natives = [NativeDll(p) for p in _natives_of(folder, roots[0])]
            return ModContents(folder=folder, packages=(roots[0],), natives=tuple(natives),
                               missing=tuple(_expected_by_settings(folder, roots[0], natives)))
        dlls = pick_dlls(folder)
        if dlls:
            return ModContents(folder=folder, natives=tuple(NativeDll(p) for p in dlls))
    except OSError as exc:
        raise ModContentError(f"The mod folder could not be read: {exc.strerror or exc}") from None
    return ModContents(folder=folder, packages=(folder,))


def _natives_of(folder: Path, root: Path) -> list[Path]:
    """DLLs that belong to a game-file mod: those in its ``natives`` folder and those beside its root."""
    found: list[Path] = []
    for entry in _entries(root):
        if entry.name.casefold() == NATIVES_DIR and _real_dir(entry):
            found += pick_dlls(Path(entry.path))
    if folder != root:
        have = {p.name.casefold() for p in found}
        found += [p for p in pick_dlls(folder, skip=(root,), required=False) if p.name.casefold() not in have]
    return found


def _expected_by_settings(folder: Path, root: Path, natives: list[NativeDll]) -> list[NativeDll]:
    """DLLs a ``natives`` folder has an ``.ini`` for but doesn't hold: the author tells you to add them yourself."""
    have = {dll.name.casefold() for dll in natives}
    expected: list[NativeDll] = []
    for parent in dict.fromkeys((root, folder)):
        for entry in _entries(parent):
            if entry.name.casefold() != NATIVES_DIR or not _real_dir(entry):
                continue
            for item in _entries(Path(entry.path)):
                stem, ext = os.path.splitext(item.name)
                if ext.casefold() == ".ini" and f"{stem}.dll".casefold() not in have:
                    expected.append(NativeDll(Path(entry.path) / f"{stem}.dll", optional=True))
    return expected


def has_dll(folder: Path) -> bool:
    return bool(_walk_files(Path(folder), ".dll"))


def has_save_file(folder: Path) -> bool:
    """True if ``folder`` holds a Dark Souls III save file."""
    return bool(_walk_files(Path(folder), ".sl2"))


def has_side_dlls(folder: Path, root: Path) -> bool:
    """True if ``folder`` holds DLLs outside ``root`` that the mod would lose if only ``root`` were kept."""
    if folder == root:
        return False
    try:
        return bool(pick_dlls(folder, skip=(root,), required=False))
    except ModContentError:
        return True


# ----- filling in DLLs an author asks you to fetch separately -----


def dll_sources(contents: ModContents, others: Iterable[Path]) -> dict[str, Path]:
    """For each missing DLL name, the matching DLL in one of the DLL mod folders ``others``."""
    wanted = {dll.name.casefold(): dll.name for dll in contents.missing}
    found: dict[str, Path] = {}
    for folder in others:
        if not wanted or Path(folder) == contents.folder:
            continue
        try:
            dlls = pick_dlls(Path(folder))
        except (ModContentError, OSError):
            continue
        for path in dlls:
            name = wanted.get(path.name.casefold())
            if name is not None:
                found.setdefault(name, path)
    return found


def copy_dll(source: Path, target: Path, folder: Path) -> bool:
    """Copy ``source`` to ``target`` inside the mod folder ``folder``. Never overwrites; False if it exists.

    Only the DLL is copied, so settings files the author ships for it (such as an ``.ini``) stay as they are.
    """
    root = os.path.normcase(os.path.realpath(folder)).rstrip(os.sep) + os.sep
    if not os.path.normcase(os.path.realpath(target)).startswith(root):
        raise ModContentError(f"{target.name} would be copied outside the mod's folder, so it was not copied.")
    if os.path.lexists(target):
        return False
    partial = target.with_name(target.name + ".ds3mm-part")  # a half-written copy must never look like the DLL
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, partial)
        os.rename(partial, target)
    except OSError as exc:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        raise ModContentError(f"Could not copy {target.name} into {folder.name}: {exc.strerror or exc}") from None
    return True
