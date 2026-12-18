"""Identify and safely extract downloaded mod archives into an empty staging folder.

Pure Python (no Qt). The format is decided by magic bytes, never by the file name. ZIP files are
read with :mod:`zipfile` and written by our own copy loop after every member has been checked; 7z and
RAR go through Windows' own ``tar.exe`` (bsdtar/libarchive, called by absolute path, never through a
shell): the listing is checked first, extraction is watched for disk use, and afterwards the result
is walked and refused if it holds any link, junction or other reparse point. One bad member rejects
the whole archive. Executables and unknown files are never run or unpacked.
"""
from __future__ import annotations

import locale
import ntpath
import os
import re
import shutil
import stat
import subprocess
import threading
import zipfile
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ._fs import is_link_like, remove_tree_no_follow, windows_component_problem

MAX_TOTAL_BYTES = 64 * 1024**3
MAX_FILES = 500_000
BOMB_RATIO = 1000
BOMB_MIN_BYTES = 100 * 1024**2
DISK_MARGIN_BYTES = 256 * 1024**2
_COPY_CHUNK = 1024 * 1024
_LIST_TIMEOUT_SECONDS = 600.0
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class ArchiveFormat(str, Enum):
    ZIP = "zip"
    SEVEN_ZIP = "7z"
    RAR = "rar"
    EXE = "exe"
    UNKNOWN = "unknown"


class ArchiveError(Exception):
    """An archive could not be extracted or was refused; the staging folder was removed."""


class NotAnArchiveError(ArchiveError):
    """The file is an executable or an unknown format: it is not unpacked (and never run)."""


class ArchiveCancelled(ArchiveError):
    """Extraction was cancelled; the staging folder was removed."""


@dataclass(frozen=True)
class ExtractResult:
    format: ArchiveFormat
    files: int
    dirs: int
    total_bytes: int


@dataclass(frozen=True)
class RunResult:
    """What a :data:`Runner` reports: exit code, captured output, and whether it was stopped early."""

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""
    aborted: bool = False


# runner(argv, should_abort) runs argv without a shell, polling should_abort() and killing the
# process when it returns True. Tests inject fakes.
Runner = Callable[[Sequence[str], Callable[[], bool]], RunResult]
DiskFree = Callable[[Path], int]


def default_tar_path() -> Path:
    """``%SystemRoot%\\System32\\tar.exe`` by absolute path (``C:\\Windows`` if SystemRoot is unusable)."""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    if not ntpath.isabs(root) or not ntpath.splitdrive(root)[0]:
        root = r"C:\Windows"
    return Path(root) / "System32" / "tar.exe"


def subprocess_runner(argv: Sequence[str], should_abort: Callable[[], bool], *, poll_seconds: float = 0.5,
                      timeout: float | None = None) -> RunResult:
    """Run ``argv`` with no shell and no console window, killing it when ``should_abort()`` turns True."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            shell=False, creationflags=flags)
    waited = 0.0
    while True:
        try:
            out, err = proc.communicate(timeout=poll_seconds)
            return RunResult(proc.returncode, out or b"", err or b"")
        except subprocess.TimeoutExpired:
            waited += poll_seconds
            if should_abort() or (timeout is not None and waited >= timeout):
                proc.kill()
                out, err = proc.communicate()
                return RunResult(proc.returncode if proc.returncode is not None else -1, out or b"", err or b"", aborted=True)


def _default_runner(argv: Sequence[str], should_abort: Callable[[], bool]) -> RunResult:
    return subprocess_runner(argv, should_abort)


def disk_free_bytes(path: Path) -> int:
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


# ----- format detection -----


def detect_format(path: Path) -> ArchiveFormat:
    """ZIP, 7z, RAR (v4/v5), EXE (``MZ``) or UNKNOWN, from the first bytes of the file."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
    except OSError as exc:
        raise ArchiveError(f"Could not read the downloaded file: {exc.strerror or exc}") from None
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return ArchiveFormat.ZIP
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return ArchiveFormat.SEVEN_ZIP
    if head[:7] == b"Rar!\x1a\x07\x00" or head[:8] == b"Rar!\x1a\x07\x01\x00":
        return ArchiveFormat.RAR
    if head[:2] == b"MZ":
        return ArchiveFormat.EXE
    return ArchiveFormat.UNKNOWN


# ----- member name rules (shared by the zip and tar paths) -----


def check_member_name(raw: str) -> tuple[tuple[str, ...], bool]:
    """Normalized path parts of an archive member and whether it is a directory.

    Raises :class:`ArchiveError` for absolute, drive or UNC paths, ``..``, reserved device names,
    names ending in a dot or space, and ``:<>|"?*`` or control characters. ``.`` and empty parts
    are dropped, so ``./a//b`` is ``("a", "b")``.
    """
    if not isinstance(raw, str) or not raw:
        raise ArchiveError("The archive contains an entry with an empty name.")
    name = raw.replace("\\", "/")
    shown = raw if len(raw) <= 120 else raw[:117] + "..."
    if name.startswith("/"):
        raise ArchiveError(f"The archive contains an absolute path ({shown!r}), so it was refused.")
    if _DRIVE_RE.match(name):
        raise ArchiveError(f"The archive contains a drive path ({shown!r}), so it was refused.")
    is_dir = name.endswith("/")
    parts = tuple(p for p in name.split("/") if p not in ("", "."))
    for part in parts:
        if part == "..":
            raise ArchiveError(f"The archive contains a path that leads outside its folder ({shown!r}), so it was refused.")
        problem = windows_component_problem(part)
        if problem is not None:
            raise ArchiveError(f"The archive contains a name Windows cannot use safely ({shown!r}: {problem}), so it was refused.")
    return parts, is_dir


class _NameRegistry:
    """Rejects duplicate files, names differing only in case, and file/folder clashes; counts entries."""

    def __init__(self, max_files: int) -> None:
        self.max_files = max_files
        self.files: set[str] = set()
        self.dirs: set[str] = set()
        self.entries = 0

    def add(self, parts: tuple[str, ...], is_dir: bool) -> None:
        self.entries += 1
        if self.entries > self.max_files:
            raise ArchiveError(f"The archive holds more than {self.max_files:,} entries, so it was refused.")
        key = "/".join(parts).casefold()
        ancestors = ["/".join(parts[:i]).casefold() for i in range(1, len(parts))]
        shown = "/".join(parts)
        if any(a in self.files for a in ancestors):
            raise ArchiveError(f"The archive uses {shown!r} both as a file and as a folder, so it was refused.")
        if is_dir:
            if key in self.files:
                raise ArchiveError(f"The archive uses {shown!r} both as a file and as a folder, so it was refused.")
            self.dirs.add(key)
        else:
            if key in self.files:
                raise ArchiveError(
                    f"The archive contains {shown!r} more than once (names differing only in case count), so it was refused."
                )
            if key in self.dirs:
                raise ArchiveError(f"The archive uses {shown!r} both as a file and as a folder, so it was refused.")
            self.files.add(key)
        self.dirs.update(ancestors)


# ----- extraction entry point -----


def extract_archive(
    path: Path,
    staging_dir: Path,
    *,
    max_total_bytes: int = MAX_TOTAL_BYTES,
    max_files: int = MAX_FILES,
    runner: Runner | None = None,
    tar_path: Path | None = None,
    disk_free: DiskFree | None = None,
    cancel_event: threading.Event | None = None,
) -> ExtractResult:
    """Extract ``path`` into ``staging_dir``, which must not exist yet (or be empty); it is created here.

    On any failure or cancel the staging folder is removed again (without following links) and
    :class:`ArchiveError` (or a subclass) is raised. EXE and unknown files raise
    :class:`NotAnArchiveError` and are never run.
    """
    fmt = detect_format(path)
    if fmt is ArchiveFormat.EXE:
        raise NotAnArchiveError("This file is a program (.exe), not an archive. It was not unpacked or run.")
    if fmt is ArchiveFormat.UNKNOWN:
        raise NotAnArchiveError("This file is not a ZIP, 7z or RAR archive, so it was not unpacked.")
    staging = Path(staging_dir)
    _make_empty_staging(staging)
    free_fn = disk_free or disk_free_bytes
    try:
        if fmt is ArchiveFormat.ZIP:
            return _extract_zip(path, staging, max_total_bytes, max_files, free_fn, cancel_event)
        return _extract_with_tar(path, staging, fmt, max_total_bytes, max_files, runner or _default_runner,
                                 tar_path or default_tar_path(), free_fn, cancel_event)
    except BaseException:
        try:
            remove_tree_no_follow(staging)
        except OSError:
            pass
        raise


def _make_empty_staging(staging: Path) -> None:
    try:
        st = os.lstat(staging)
    except FileNotFoundError:
        try:
            staging.mkdir(parents=True)
        except OSError as exc:
            raise ArchiveError(f"Could not create the staging folder {staging}: {exc.strerror or exc}") from None
        return
    if is_link_like(st) or not stat.S_ISDIR(st.st_mode) or any(staging.iterdir()):
        raise ArchiveError(f"The staging folder {staging} is not an empty folder, so nothing was extracted there.")


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ArchiveCancelled("Extraction was cancelled.")


def _check_space(staging: Path, total: int, max_total_bytes: int, disk_free: DiskFree) -> None:
    if total > max_total_bytes:
        raise ArchiveError(f"The archive would unpack to {total / 1024**3:.1f} GB, more than allowed, so it was refused.")
    try:
        free = disk_free(staging)
    except OSError as exc:
        raise ArchiveError(f"Could not check the free disk space: {exc.strerror or exc}") from None
    if total > free - DISK_MARGIN_BYTES:
        raise ArchiveError(
            f"Not enough free disk space to unpack this archive: it needs about {total / 1024**3:.1f} GB "
            f"plus a margin, and {max(free, 0) / 1024**3:.1f} GB is free."
        )


def _inside(root_real: str, path: Path) -> bool:
    real = os.path.normcase(os.path.realpath(path))
    return real == root_real or real.startswith(root_real.rstrip(os.sep) + os.sep)


# ----- ZIP -----


_ALLOWED_ZIP_TYPES = (0, stat.S_IFREG, stat.S_IFDIR)


def _extract_zip(path: Path, staging: Path, max_total_bytes: int, max_files: int, disk_free: DiskFree,
                 cancel_event: threading.Event | None) -> ExtractResult:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError, EOFError):
        raise ArchiveError("The ZIP archive is damaged or unreadable.") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise ArchiveError(f"The archive holds more than {max_files:,} entries, so it was refused.")
        names = _NameRegistry(max_files)
        plan: list[tuple[zipfile.ZipInfo, tuple[str, ...], bool]] = []
        total = 0
        for info in infos:
            parts, is_dir = check_member_name(info.filename)
            kind = (info.external_attr >> 16) & 0o170000
            if kind == stat.S_IFLNK:
                raise ArchiveError(f"The archive contains a symbolic link ({info.filename!r}), so it was refused.")
            if kind not in _ALLOWED_ZIP_TYPES:
                raise ArchiveError(f"The archive contains a special file ({info.filename!r}), so it was refused.")
            if info.flag_bits & 0x1:
                raise ArchiveError("The archive is password-protected. Extract it manually.")
            is_dir = is_dir or kind == stat.S_IFDIR
            if not parts:
                continue
            names.add(parts, is_dir)
            if not is_dir:
                if info.file_size > BOMB_MIN_BYTES and (
                    info.compress_size <= 0 or info.file_size / info.compress_size > BOMB_RATIO
                ):
                    raise ArchiveError(
                        f"The archive member {info.filename!r} expands suspiciously (a possible zip bomb), so it was refused."
                    )
                total += info.file_size
            plan.append((info, parts, is_dir))
        _check_space(staging, total, max_total_bytes, disk_free)

        root_real = os.path.normcase(os.path.realpath(staging))
        files = dirs = written_total = 0
        for info, parts, is_dir in plan:
            _check_cancel(cancel_event)
            target = staging.joinpath(*parts)
            folder = target if is_dir else target.parent
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ArchiveError(f"Could not create a folder while unpacking: {exc.strerror or exc}") from None
            if not _inside(root_real, folder):
                raise ArchiveError(f"The archive member {info.filename!r} would land outside the staging folder.")
            if is_dir:
                dirs += 1
                continue
            written_total += _copy_member(zf, info, target, root_real, cancel_event)
            files += 1
            if written_total > max_total_bytes:
                raise ArchiveError("The archive unpacks to more data than allowed, so it was refused.")
    return ExtractResult(format=ArchiveFormat.ZIP, files=files, dirs=dirs, total_bytes=written_total)


def _copy_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, root_real: str,
                 cancel_event: threading.Event | None) -> int:
    if not _inside(root_real, target):
        raise ArchiveError(f"The archive member {info.filename!r} would land outside the staging folder.")
    written = 0
    try:
        with zf.open(info) as src, open(target, "xb") as dst:
            while True:
                _check_cancel(cancel_event)
                chunk = src.read(_COPY_CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > info.file_size:
                    raise ArchiveError(f"The archive member {info.filename!r} is larger than it claims, so the archive was refused.")
                dst.write(chunk)
    except ArchiveError:
        raise
    except FileExistsError:
        raise ArchiveError(f"The archive contains {info.filename!r} more than once, so it was refused.") from None
    except (zipfile.BadZipFile, zlib.error, EOFError):
        raise ArchiveError("The ZIP archive is damaged (a file failed its integrity check).") from None
    except NotImplementedError:
        raise ArchiveError("The ZIP archive uses a compression method this app cannot unpack. Extract it manually.") from None
    except RuntimeError:
        raise ArchiveError("The archive is password-protected. Extract it manually.") from None
    except OSError as exc:
        raise ArchiveError(f"Could not write the unpacked files: {exc.strerror or exc}") from None
    if written != info.file_size:
        raise ArchiveError(f"The archive member {info.filename!r} is truncated or damaged.")
    return written


# ----- 7z / RAR through Windows' tar.exe -----


def _decode_listing(data: bytes) -> list[str]:
    encoding = "mbcs" if os.name == "nt" else (locale.getpreferredencoding(False) or "utf-8")
    try:
        text = data.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        raise ArchiveError("The archive's file list could not be read (unusual file names).") from None
    return [line for line in text.splitlines() if line]


def _tar_failure(fmt: ArchiveFormat, action: str) -> str:
    if fmt is ArchiveFormat.RAR:
        return (
            f"This .rar archive could not be {action} with Windows' built-in tar (some RAR features are not "
            "supported). Extract it manually with 7-Zip or WinRAR, then add the folder to a profile."
        )
    return f"This .7z archive could not be {action} (it may be damaged or use unsupported features). Extract it manually."


def _extract_with_tar(path: Path, staging: Path, fmt: ArchiveFormat, max_total_bytes: int, max_files: int,
                      runner: Runner, tar: Path, disk_free: DiskFree,
                      cancel_event: threading.Event | None) -> ExtractResult:
    if not tar.is_absolute() or not tar.is_file():
        raise ArchiveError(
            f"Windows' built-in tar.exe was not found ({tar}), so .7z and .rar files cannot be unpacked. Extract it manually."
        )
    cancelled = (lambda: cancel_event.is_set()) if cancel_event is not None else (lambda: False)
    listing = runner([str(tar), "-tf", str(path)], cancelled)
    if listing.aborted:
        _check_cancel(cancel_event)
        raise ArchiveError(_tar_failure(fmt, "read"))
    if listing.returncode != 0:
        raise ArchiveError(_tar_failure(fmt, "read"))
    names = _NameRegistry(max_files)
    for line in _decode_listing(listing.stdout):
        parts, is_dir = check_member_name(line)
        if parts:
            names.add(parts, is_dir)
    _check_cancel(cancel_event)

    try:
        start_free = disk_free(staging)
    except OSError as exc:
        raise ArchiveError(f"Could not check the free disk space: {exc.strerror or exc}") from None
    if start_free < DISK_MARGIN_BYTES:
        raise ArchiveError("Not enough free disk space to unpack this archive.")
    reason: dict[str, str] = {}

    def should_abort() -> bool:
        if cancelled():
            return True
        try:
            free = disk_free(staging)
        except OSError:
            return False
        if free < DISK_MARGIN_BYTES:
            reason["why"] = "Unpacking stopped: the disk is almost full."
            return True
        if start_free - free > max_total_bytes:
            reason["why"] = "Unpacking stopped: the archive unpacks to more data than allowed."
            return True
        return False

    # -k: never overwrite a file that already exists in staging (a second line of defence against clashes).
    result = runner([str(tar), "-x", "-k", "-f", str(path), "-C", str(staging)], should_abort)
    if result.aborted:
        _check_cancel(cancel_event)
        raise ArchiveError(reason.get("why", _tar_failure(fmt, "unpacked")))
    if result.returncode != 0:
        raise ArchiveError(_tar_failure(fmt, "unpacked"))
    files, dirs, total = verify_tree(staging, max_files=max_files, max_total_bytes=max_total_bytes)
    return ExtractResult(format=fmt, files=files, dirs=dirs, total_bytes=total)


def verify_tree(root: Path, *, max_files: int = MAX_FILES, max_total_bytes: int = MAX_TOTAL_BYTES) -> tuple[int, int, int]:
    """Walk ``root`` without following links; refuse links/reparse points, hard links, special files,
    unsafe names and anything resolving outside ``root``. Returns ``(files, dirs, total_bytes)``."""
    root_real = os.path.normcase(os.path.realpath(root))
    files = dirs = total = 0
    stack = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                children = [(entry.name, entry.path) for entry in entries]
        except OSError as exc:
            raise ArchiveError(f"Could not check the unpacked files: {exc.strerror or exc}") from None
        for name, child in children:
            st = os.lstat(child)
            if is_link_like(st):
                raise ArchiveError(f"The archive created a link or junction ({name!r}), so it was refused.")
            problem = windows_component_problem(name)
            if problem is not None:
                raise ArchiveError(f"The archive created a file Windows cannot use safely ({name!r}: {problem}).")
            if not _inside(root_real, Path(child)):
                raise ArchiveError(f"The archive created {name!r} outside the staging folder, so it was refused.")
            if stat.S_ISDIR(st.st_mode):
                dirs += 1
                stack.append(child)
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink > 1:
                    raise ArchiveError(f"The archive created a hard link ({name!r}), so it was refused.")
                files += 1
                total += st.st_size
            else:
                raise ArchiveError(f"The archive created a special file ({name!r}), so it was refused.")
            if files + dirs > max_files:
                raise ArchiveError(f"The archive holds more than {max_files:,} entries, so it was refused.")
            if total > max_total_bytes:
                raise ArchiveError("The archive unpacks to more data than allowed, so it was refused.")
    return files, dirs, total
