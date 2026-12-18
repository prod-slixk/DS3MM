"""Small filesystem helpers shared by the core modules (stdlib only)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path


_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,47}")
_WINDOWS_DEVICE_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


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
