"""Small filesystem helpers shared by the core modules (stdlib only)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
import unicodedata
from pathlib import Path


_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,47}")
_WINDOWS_DEVICE_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
# Also reserved by Windows: the superscript-digit COM/LPT ports and the console pseudo-files.
_EXTRA_DEVICE_NAMES = {"com\u00b9", "com\u00b2", "com\u00b3", "lpt\u00b9", "lpt\u00b2", "lpt\u00b3", "conin$", "conout$"}
WINDOWS_INVALID_CHARS = frozenset('<>:"/\\|?*')


def is_reserved_device_name(component: str) -> bool:
    """True for ``CON``, ``nul.txt``, ``COM1.tar.gz``, ``lpt\u00b9`` ... (any extension, any case)."""
    stem = component.split(".")[0].rstrip(" ").casefold()
    return stem in _WINDOWS_DEVICE_NAMES or stem in _EXTRA_DEVICE_NAMES


def windows_component_problem(component: str) -> str | None:
    """Why ``component`` is not a safe single Windows path component, or None if it is.

    Refuses empty names, ``.``/``..``, control characters, ``<>:"/\\|?*``, trailing dots or spaces,
    reserved device names and components longer than 255 characters.
    """
    if component in ("", ".", ".."):
        return "an empty or relative path component"
    if len(component) > 255:
        return "a name longer than 255 characters"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in component):
        return "a control character"
    bad = sorted(set(component) & WINDOWS_INVALID_CHARS)
    if bad:
        return f"the character {bad[0]!r}"
    if component.endswith((".", " ")):
        return "a name ending in a dot or space"
    if is_reserved_device_name(component):
        return f"the reserved Windows name {component.split('.')[0]!r}"
    return None


def sanitize_component(text: str, *, fallback: str = "file", max_length: int = 100) -> str:
    """Turn arbitrary text (e.g. a name from Nexus) into one safe Windows file or folder name.

    Whitespace runs (tabs and line breaks included) become one space, other invalid and control
    characters become ``_``, leading/trailing dots and spaces are stripped, reserved device names
    get a ``_`` prefix and the result is cut to ``max_length``. Never returns an empty string.
    """
    text = unicodedata.normalize("NFC", text if isinstance(text, str) else "")
    text = " ".join(text.split())  # tabs and line breaks read as spaces in a display name
    cleaned = "".join("_" if (ch in WINDOWS_INVALID_CHARS or ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in text)
    cleaned = cleaned[:max_length].strip(" .")
    if not cleaned:
        cleaned = fallback
    if is_reserved_device_name(cleaned):
        cleaned = ("_" + cleaned)[:max_length].rstrip(" .")
    return cleaned


def is_link_like(st: os.stat_result) -> bool:
    """True for a symlink or any Windows reparse point (junctions included): never follow or recurse into it."""
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_dir_attr(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & stat.FILE_ATTRIBUTE_DIRECTORY) if attrs else stat.S_ISDIR(st.st_mode)


def _remove_entry(path: str, st: os.stat_result) -> None:
    """Remove one non-directory entry or link. A read-only file is made writable first (Windows)."""
    if is_link_like(st) and _is_dir_attr(st):
        os.rmdir(path)  # a junction or directory symlink: removes the link, never the target
        return
    try:
        os.unlink(path)
    except PermissionError:
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)


def remove_tree_no_follow(path: Path) -> None:
    """Delete ``path`` and everything below it without ever following a symlink or junction.

    Links (and any other reparse point) are removed themselves; their targets are never touched.
    Iterative, so deep trees cannot exhaust the recursion limit. A missing ``path`` is not an error.
    """
    try:
        top = os.lstat(path)
    except FileNotFoundError:
        return
    if is_link_like(top) or not stat.S_ISDIR(top.st_mode):
        _remove_entry(str(path), top)
        return
    stack: list[tuple[str, bool]] = [(str(path), False)]
    while stack:
        current, expanded = stack.pop()
        if expanded:
            os.rmdir(current)
            continue
        stack.append((current, True))
        with os.scandir(current) as entries:
            children = [entry.path for entry in entries]
        for child in children:
            st = os.lstat(child)
            if is_link_like(st) or not stat.S_ISDIR(st.st_mode):
                _remove_entry(child, st)
            else:
                stack.append((child, False))


def is_safe_name(name: object) -> bool:
    """True if ``name`` is safe to use as a file/folder name on Windows and POSIX.

    1-48 chars of letters, digits, space, ``_ . -``; must start with a letter or digit,
    must not end in a dot or space, and must not be a reserved Windows device name.
    Uses ``fullmatch`` because ``$`` would also accept a trailing newline.
    """
    return (
        isinstance(name, str)
        and _NAME_RE.fullmatch(name) is not None
        and not name.endswith((".", " "))
        and name.split(".")[0].strip().lower() not in _WINDOWS_DEVICE_NAMES
    )


class IntegrityError(OSError):
    """A copied file did not match its source (size or sha256)."""


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def stage_copy(src: Path, dest_dir: Path, name: str) -> Path:
    """Copy ``src`` to a temp file inside ``dest_dir``, fsync it and verify it.

    Verification compares size and sha256 with the source. The returned temp
    path is *not* yet visible under its final name: nothing existing has been
    touched. On any failure the temp file is removed and the error re-raised.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest_dir, prefix="." + name + ".", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout)
            fout.flush()
            os.fsync(fout.fileno())
        if tmp.stat().st_size != src.stat().st_size or sha256_of(tmp) != sha256_of(src):
            raise IntegrityError(f"Copy of {src.name} did not match its source (size/sha256 differ).")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def commit_staged(tmp: Path, dst: Path) -> None:
    """Atomically move a verified temp file over ``dst``; remove the temp on failure."""
    try:
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def copy_atomic(src: Path, dst: Path) -> str:
    """Verified copy of ``src`` to ``dst`` via temp + ``os.replace``. Returns the sha256."""
    commit_staged(stage_copy(src, dst.parent, dst.name), dst)
    return sha256_of(dst)


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so a crash never leaves a half-written file.

    The data goes to a temp file in the same directory, is fsynced, then moved
    over the target with ``os.replace`` (atomic on the same volume).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
