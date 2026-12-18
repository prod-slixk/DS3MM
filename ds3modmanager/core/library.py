"""The mod library: where extracted downloads are recognised and installed as mod folders.

Pure Python (no Qt). A game-file mod folder mirrors the game's data root (``parts/``, ``msg/``,
``Data0.bdt`` ...). :func:`analyze` finds that root inside an extracted archive; :func:`install`
moves the chosen root's contents, or the complete archive if the mod needs more than its root, into
``<mods_dir>/<name> <version> (<mod>-<file>)`` with a
``ds3mm-mod.json`` manifest, using renames on the same volume and one final atomic folder rename.
The app's own work folders live in ``<mods_dir>/.ds3mm``; :func:`cleanup_stale` removes only
leftovers there (staging folders and ``.part`` downloads), never an installed mod.
"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from . import modfiles
from ._fs import atomic_write_text, is_link_like, remove_tree_no_follow, sanitize_component
from .config import AppPaths, ConfigError, Settings, validate_mods_dir
from .nexus import mod_page_url

MANIFEST_NAME = "ds3mm-mod.json"
WORK_DIR_NAME = ".ds3mm"
MANIFEST_FORMAT = 1
MAX_FOLDER_NAME = 100
MAX_MANIFEST_BYTES = 64 * 1024
ROOT_SELF = "."

LayoutKind = Literal["loose", "dll", "unknown"]
LOADER_FILES = modfiles.LOADER_FILES
DLL_MOD_NOTE = "This is a DLL mod: the game loads it as a program file. Only profiles that use me3 can load it."
SAVE_FILE_NOTE = (
    "This download is a save file (.sl2), not a mod, so it can't be added to a profile. It replaces a character save; "
    "this app never puts it in your save folder."
)
# Notes written by versions before 1.4 that are no longer true.
_OUTDATED_NOTES = {
    "No game asset folders were found; this looks like a DLL mod. Its files are installed as they are, "
    "and it may need extra setup (for example Mod Engine 2's external_dlls) that this app does not do.": DLL_MOD_NOTE,
}


class LibraryError(Exception):
    """Installing or reading the mod library failed or was refused."""


@dataclass(frozen=True)
class Layout:
    """What an extracted archive looks like. ``roots`` are ``/``-separated paths relative to staging
    (``"."`` for staging itself); several roots mean the user must pick one."""

    kind: LayoutKind
    roots: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    whole: bool = False  # keep everything in the archive, not only the chosen root


@dataclass(frozen=True)
class ModMeta:
    """Where a download came from, as shown in the folder name and the manifest."""

    mod_id: int
    file_id: int
    name: str
    version: str = ""
    file_name: str = ""
    category: str = ""


@dataclass(frozen=True)
class InstalledMod:
    path: Path
    mod_id: int
    file_id: int
    name: str
    version: str
    file_name: str
    kind: LayoutKind
    installed_at: str
    root: str
    source_url: str
    needs_review: bool = False
    notes: tuple[str, ...] = field(default=())


# ----- work folders -----


def work_dir(mods_dir: Path) -> Path:
    return Path(mods_dir) / WORK_DIR_NAME


def staging_root(mods_dir: Path) -> Path:
    return work_dir(mods_dir) / "staging"


def downloads_dir(mods_dir: Path) -> Path:
    return work_dir(mods_dir) / "downloads"


def installers_dir(mods_dir: Path) -> Path:
    return work_dir(mods_dir) / "installers"


# ----- analysis -----


def _entries(folder: Path) -> list[os.DirEntry]:
    with os.scandir(folder) as it:
        return list(it)


def _rel(staging: Path, folder: Path) -> str:
    rel = folder.relative_to(staging)
    return ROOT_SELF if rel == Path(".") else PurePosixPath(*rel.parts).as_posix()


def analyze(staging_dir: Path) -> Layout:
    """Find the mod root(s) in an extracted archive.

    A loose root is a folder (searched breadth-first down to depth 4) that directly holds a known DS3
    asset folder (``parts``, ``msg`` ... case-insensitive) or ``Data0.bdt``. Folders below a root are
    not searched, so nested roots do not count; independent roots (e.g. one per version) are all
    returned as candidates. Without a loose root the kind is ``"dll"`` if any ``.dll`` exists, else
    ``"unknown"``. If the mod needs files outside its root (its author's ``.me3`` profile, or DLLs
    beside the root), ``whole`` is set and :func:`install` keeps the archive complete.
    """
    staging = Path(staging_dir)
    profiled = bool(modfiles.find_me3_profiles(staging))
    if profiled:
        contents = _read_profiled(staging)
        if contents is not None and contents.packages:
            return Layout(kind="loose", roots=(ROOT_SELF,), notes=contents.notes, whole=True)
        if contents is not None and contents.needs_me3:
            return Layout(kind="dll", notes=(DLL_MOD_NOTE, *contents.notes), whole=True)
    roots = modfiles.find_loose_roots(staging)
    if roots:
        rels = tuple(sorted((_rel(staging, r) for r in roots), key=str.casefold))
        whole = profiled or any(modfiles.has_side_dlls(staging, r) for r in roots)
        return Layout(kind="loose", roots=rels, notes=_loose_notes(staging, roots), whole=whole)
    if modfiles.has_dll(staging):
        return Layout(kind="dll", notes=(DLL_MOD_NOTE,), whole=True)
    if modfiles.has_save_file(staging):
        return Layout(kind="unknown", notes=(SAVE_FILE_NOTE,), whole=True)
    return Layout(kind="unknown", notes=(
        "No game asset folders or DLLs were found. The files are installed as they are; check the folder before using it.",
    ), whole=True)


def _read_profiled(staging: Path) -> modfiles.ModContents | None:
    try:
        contents = modfiles.read_mod(staging)
    except modfiles.ModContentError:
        return None
    return contents if contents.profile is not None else None


def _loose_notes(staging: Path, roots: list[Path]) -> tuple[str, ...]:
    notes: list[str] = []
    if len(roots) > 1:
        notes.append("The archive contains several mod folders (for example one per version); choose one to install.")
    scanned: set[Path] = set()
    for root in roots:  # each root and the folders between it and the top of the archive
        folder = root
        while True:
            scanned.add(folder)
            if folder == staging:
                break
            folder = folder.parent
    found = sorted({
        entry.name for folder in scanned for entry in _entries(folder)
        if entry.name.casefold() in LOADER_FILES and entry.is_file(follow_symlinks=False)
    }, key=str.casefold)
    if found:
        notes.append(
            f"Ignored {', '.join(found)}: these belong to the old Mod Engine 1 loader. "
            "The app's own mod loader does their job."
        )
    return tuple(notes)


# ----- install -----


def folder_name_for(meta: ModMeta) -> str:
    """``"<name> <version> (<mod_id>-<file_id>)"``, Windows-safe and at most 100 characters."""
    suffix = f" ({meta.mod_id}-{meta.file_id})"
    base = " ".join(part for part in (meta.name.strip(), meta.version.strip()) if part) or f"Mod {meta.mod_id}"
    base = sanitize_component(base, fallback=f"Mod {meta.mod_id}", max_length=MAX_FOLDER_NAME - len(suffix))
    return sanitize_component(base + suffix, fallback=f"Mod{suffix}", max_length=MAX_FOLDER_NAME)


def _check_inside(child: Path, parent: Path, what: str) -> None:
    child_real = os.path.normcase(os.path.realpath(child))
    parent_real = os.path.normcase(os.path.realpath(parent))
    if not child_real.startswith(parent_real.rstrip(os.sep) + os.sep):
        raise LibraryError(f"The {what} {child} is not inside {parent}; nothing was installed.")


def find_installed(mods_dir: Path, mod_id: int, file_id: int) -> InstalledMod | None:
    for mod in list_installed(mods_dir):
        if mod.mod_id == mod_id and mod.file_id == file_id:
            return mod
    return None


def install(
    staging_dir: Path,
    layout: Layout,
    root: str | None,
    mods_dir: Path,
    meta: ModMeta,
    *,
    paths: AppPaths,
    settings: Settings,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> InstalledMod:
    """Move an analysed download from ``staging_dir`` into the library and write its manifest.

    ``root`` must be one of ``layout.roots`` for a loose mod (it may be None when there is exactly
    one); dll/unknown layouts install the whole staging contents and are flagged ``needs_review``.
    A loose layout marked ``whole`` also keeps everything, except the roots that were not chosen.
    ``mods_dir`` is re-validated with :func:`~ds3modmanager.core.config.validate_mods_dir` first, and
    ``staging_dir`` must live under it (same volume). Nothing is overwritten: an existing install of
    the same mod file, or an existing folder with the target name, is refused.
    """
    try:
        validate_mods_dir(paths, settings, str(mods_dir))
    except ConfigError as exc:
        raise LibraryError(f"The mod library folder is not usable: {exc}") from None
    mods_dir = Path(mods_dir)
    staging = Path(staging_dir)
    _check_inside(staging, mods_dir, "staging folder")
    try:
        if os.lstat(staging).st_dev != os.stat(mods_dir).st_dev:
            raise LibraryError("The staging folder is on another drive than the mod library; nothing was installed.")
    except OSError as exc:
        raise LibraryError(f"Could not read the staging folder: {exc.strerror or exc}") from None

    if layout.kind == "loose":
        if root is None and len(layout.roots) == 1:
            root = layout.roots[0]
        if root not in layout.roots:
            raise LibraryError("Choose which of the mod folders in the archive to install.")
    else:
        root = ROOT_SELF
    source = staging if root == ROOT_SELF else staging.joinpath(*PurePosixPath(root).parts)
    if root != ROOT_SELF:
        _check_inside(source, staging, "mod folder")
    if not source.is_dir() or is_link_like(os.lstat(source)):
        raise LibraryError("The chosen mod folder is missing from the unpacked files.")

    unchosen: tuple[str, ...] = ()
    if layout.whole:
        source = staging
        unchosen = tuple(r for r in layout.roots if r != root)

    existing = find_installed(mods_dir, meta.mod_id, meta.file_id)
    if existing is not None:
        raise LibraryError(
            f"This file (mod {meta.mod_id}, file {meta.file_id}) is already installed in {existing.path.name}."
        )
    folder_name = folder_name_for(meta)
    target = mods_dir / folder_name
    if os.path.lexists(target):
        raise LibraryError(f"A folder named {folder_name!r} already exists in the mod library; nothing was overwritten.")

    children = [entry for entry in _entries(source)]
    skip = {e.name for e in children if layout.kind == "loose" and e.name.casefold() in LOADER_FILES and e.is_file(follow_symlinks=False)}
    if any(e.name.casefold() == MANIFEST_NAME for e in children if e.name not in skip):
        raise LibraryError(f"The archive itself contains a {MANIFEST_NAME} file, so it cannot be installed.")
    to_move = [e for e in children if e.name not in skip]
    if not to_move:
        raise LibraryError("The chosen mod folder is empty; nothing was installed.")

    build = staging.parent / f"{staging.name}.install"
    if os.path.lexists(build):
        remove_tree_no_follow(build)
    moved: list[tuple[Path, Path]] = []
    installed_at = now().astimezone(timezone.utc).isoformat(timespec="seconds")
    record = InstalledMod(
        path=target,
        mod_id=meta.mod_id,
        file_id=meta.file_id,
        name=meta.name,
        version=meta.version,
        file_name=meta.file_name,
        kind=layout.kind,
        installed_at=installed_at,
        root=root,
        source_url=mod_page_url(meta.mod_id),
        needs_review=layout.kind != "loose",
        notes=layout.notes,
    )
    try:
        build.mkdir(parents=False)
        for entry in to_move:
            dst = build / entry.name
            os.replace(entry.path, dst)
            moved.append((Path(entry.path), dst))
        for other in unchosen:
            remove_tree_no_follow(build.joinpath(*PurePosixPath(other).parts))
        atomic_write_text(build / MANIFEST_NAME, json.dumps(_manifest(record), indent=2, ensure_ascii=False) + "\n")
        os.rename(build, target)  # one atomic step: the library sees nothing or a complete mod
    except OSError as exc:
        for src, dst in reversed(moved):
            try:
                os.replace(dst, src)
            except OSError:
                pass
        try:
            remove_tree_no_follow(build)
        except OSError:
            pass
        raise LibraryError(f"Could not install the mod into {target}: {exc.strerror or exc}") from None
    return record


def _manifest(mod: InstalledMod) -> dict[str, Any]:
    return {
        "format": MANIFEST_FORMAT,
        "mod_id": mod.mod_id,
        "file_id": mod.file_id,
        "name": mod.name,
        "version": mod.version,
        "file_name": mod.file_name,
        "kind": mod.kind,
        "installed_at": mod.installed_at,
        "root": mod.root,
        "source_url": mod.source_url,
        "needs_review": mod.needs_review,
        "notes": list(mod.notes),
    }


# ----- reading the library -----


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def read_manifest(folder: Path) -> InstalledMod | None:
    """The :class:`InstalledMod` described by ``folder``'s manifest, or None if it is missing or invalid."""
    path = Path(folder) / MANIFEST_NAME
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MANIFEST_BYTES:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("format") != MANIFEST_FORMAT:
        return None
    mod_id, file_id = _positive_int(raw.get("mod_id")), _positive_int(raw.get("file_id"))
    kind = raw.get("kind")
    texts = {k: raw.get(k, "") for k in ("name", "version", "file_name", "installed_at", "root", "source_url")}
    notes = raw.get("notes", [])
    if (
        mod_id is None or file_id is None or kind not in ("loose", "dll", "unknown")
        or not all(isinstance(v, str) for v in texts.values())
        or not isinstance(notes, list) or not all(isinstance(n, str) for n in notes)
    ):
        return None
    return InstalledMod(
        path=Path(folder),
        mod_id=mod_id,
        file_id=file_id,
        kind=kind,
        needs_review=raw.get("needs_review") is True,
        notes=tuple(_OUTDATED_NOTES.get(n, n) for n in notes),
        **texts,
    )


def list_installed(mods_dir: Path) -> list[InstalledMod]:
    """Installed mods: direct sub-folders of ``mods_dir`` with a valid manifest. Others are ignored."""
    root = Path(mods_dir)
    if not root.is_dir():
        return []
    found: list[InstalledMod] = []
    for entry in _entries(root):
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        mod = read_manifest(Path(entry.path))
        if mod is not None:
            found.append(mod)
    return sorted(found, key=lambda m: m.path.name.casefold())


def _real_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not is_link_like(st)


def cleanup_stale(mods_dir: Path) -> int:
    """Remove leftovers of interrupted jobs: everything in ``.ds3mm/staging`` and ``.ds3mm/downloads/*.part``.

    Only those two places are touched, never through a link or junction. Do not call it while a
    :class:`~ds3modmanager.core.download_manager.DownloadManager` is working. Returns the number of
    entries removed; entries that cannot be removed are skipped.
    """
    work = work_dir(mods_dir)
    if not _real_dir(Path(mods_dir)) or not _real_dir(work):
        return 0
    removed = 0
    staging = staging_root(mods_dir)
    if _real_dir(staging):
        for entry in _entries(staging):
            try:
                remove_tree_no_follow(Path(entry.path))
                removed += 1
            except OSError:
                pass
    downloads = downloads_dir(mods_dir)
    if _real_dir(downloads):
        for entry in _entries(downloads):
            if not entry.name.casefold().endswith(".part"):
                continue
            try:
                st = os.lstat(entry.path)
                if is_link_like(st) or not stat.S_ISREG(st.st_mode):
                    continue
                os.unlink(entry.path)
                removed += 1
            except OSError:
                pass
    return removed
