"""core.archive: format detection, ZIP extraction attacks (built in-test), the tar.exe path with a fake runner,
post-extraction link/junction rejection, and one real tar.exe 7z round trip."""
from __future__ import annotations

import io
import os
import stat
import struct
import subprocess
import threading
import zipfile
from pathlib import Path

import pytest

from ds3modmanager.core import archive
from ds3modmanager.core.archive import (
    ArchiveCancelled,
    ArchiveError,
    ArchiveFormat,
    NotAnArchiveError,
    RunResult,
    check_member_name,
    default_tar_path,
    detect_format,
    extract_archive,
)

PLENTY = lambda _p: 10**15  # noqa: E731


def make_zip(path: Path, entries: list, compression=zipfile.ZIP_DEFLATED) -> Path:
    """entries: (name, data) or ZipInfo-ready tuples (name, data, external_attr)."""
    with zipfile.ZipFile(path, "w", compression) as zf:
        for entry in entries:
            name, data, *rest = entry
            info = zipfile.ZipInfo(name)
            info.compress_type = compression
            if rest:
                info.external_attr = rest[0]
                info.create_system = 3
            zf.writestr(info, data)
    return path


def patch_central_sizes(path: Path, member: str, *, file_size: int | None = None, compress_size: int | None = None,
                        flag_bits: int | None = None) -> None:
    """Rewrite one member's central-directory sizes/flags (what zipfile trusts), to simulate lying archives."""
    data = bytearray(path.read_bytes())
    pos = 0
    target = member.encode()
    while True:
        pos = data.find(b"PK\x01\x02", pos)
        assert pos >= 0, "member not found"
        name_len = struct.unpack_from("<H", data, pos + 28)[0]
        if bytes(data[pos + 46:pos + 46 + name_len]) == target:
            break
        pos += 4
    if flag_bits is not None:
        struct.pack_into("<H", data, pos + 8, flag_bits)
    if compress_size is not None:
        struct.pack_into("<I", data, pos + 20, compress_size)
    if file_size is not None:
        struct.pack_into("<I", data, pos + 24, file_size)
    path.write_bytes(bytes(data))


def tree(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    return tmp_path / "mods" / ".ds3mm" / "staging" / "job-1"


# ---------- detection ----------


@pytest.mark.parametrize(
    "head,fmt",
    [
        (b"PK\x03\x04rest", ArchiveFormat.ZIP),
        (b"PK\x05\x06" + b"\0" * 18, ArchiveFormat.ZIP),
        (b"7z\xbc\xaf\x27\x1c\x00\x04", ArchiveFormat.SEVEN_ZIP),
        (b"Rar!\x1a\x07\x00rest", ArchiveFormat.RAR),
        (b"Rar!\x1a\x07\x01\x00rest", ArchiveFormat.RAR),
        (b"MZ\x90\x00", ArchiveFormat.EXE),
        (b"\x89PNG\r\n", ArchiveFormat.UNKNOWN),
        (b"", ArchiveFormat.UNKNOWN),
    ],
)
def test_detect_format_by_magic_bytes(tmp_path: Path, head: bytes, fmt: ArchiveFormat) -> None:
    f = tmp_path / "download.zip"  # the name never matters
    f.write_bytes(head)
    assert detect_format(f) is fmt


@pytest.mark.parametrize("head", [b"MZ\x90\x00 installer", b"\x89PNG\r\n"])
def test_exe_and_unknown_are_not_unpacked(tmp_path: Path, staging: Path, head: bytes) -> None:
    f = tmp_path / "x.zip"
    f.write_bytes(head)
    with pytest.raises(NotAnArchiveError):
        extract_archive(f, staging, disk_free=PLENTY, runner=lambda *a: pytest.fail("nothing may run"))
    assert not staging.exists()


# ---------- member names ----------


@pytest.mark.parametrize(
    "name,parts,is_dir",
    [
        ("parts/a.dcx", ("parts", "a.dcx"), False),
        ("parts/", ("parts",), True),
        ("./a//b", ("a", "b"), False),
        ("a\\b.txt", ("a", "b.txt"), False),
        ("Data0.bdt", ("Data0.bdt",), False),
    ],
)
def test_member_names_are_normalized(name, parts, is_dir) -> None:
    assert check_member_name(name) == (parts, is_dir)


@pytest.mark.parametrize(
    "name",
    ["../x", "a/../../x", "a/..", "/abs", "\\abs", "C:/x", "C:x", "c:\\x", "//server/share/x", "\\\\server\\share\\x",
     "CON", "con.txt", "dir/COM1.dll", "lpt9", "NUL.tar.gz", "AUX ", "conin$", "com\u00b9.txt",
     "a.", "a ", "dir./x", "a:b", "a<b", "a>b", "a|b", 'a"b', "a?b", "a*b", "a\x01b", "a\x7fb", "", "x" * 256],
)
def test_bad_member_names_are_rejected(name: str) -> None:
    with pytest.raises(ArchiveError):
        check_member_name(name)


# ---------- ZIP: success ----------


def test_zip_extracts_files_and_folders(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("parts/", b""), ("parts/a.dcx", b"A" * 1000), ("msg/engus/x.msgbnd", b"M"),
                                      ("Data0.bdt", b"D")])
    result = extract_archive(z, staging, disk_free=PLENTY)
    assert result.format is ArchiveFormat.ZIP
    assert (result.files, result.total_bytes) == (3, 1002)
    assert tree(staging) == ["Data0.bdt", "msg", "msg/engus", "msg/engus/x.msgbnd", "parts", "parts/a.dcx"]
    assert (staging / "parts" / "a.dcx").read_bytes() == b"A" * 1000


def test_zip_stored_entries_work(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("a.txt", b"hello")], compression=zipfile.ZIP_STORED)
    extract_archive(z, staging, disk_free=PLENTY)
    assert (staging / "a.txt").read_bytes() == b"hello"


def test_existing_empty_staging_is_accepted(tmp_path: Path, staging: Path) -> None:
    staging.mkdir(parents=True)
    extract_archive(make_zip(tmp_path / "m.zip", [("a.txt", b"x")]), staging, disk_free=PLENTY)
    assert tree(staging) == ["a.txt"]


def test_non_empty_staging_is_refused_and_left_alone(tmp_path: Path, staging: Path) -> None:
    staging.mkdir(parents=True)
    (staging / "keep.txt").write_text("mine")
    with pytest.raises(ArchiveError, match="not an empty folder"):
        extract_archive(make_zip(tmp_path / "m.zip", [("a.txt", b"x")]), staging, disk_free=PLENTY)
    assert (staging / "keep.txt").read_text() == "mine"


# ---------- ZIP: attacks (each one rejects the whole archive and leaves nothing behind) ----------


def _assert_rejected(z: Path, staging: Path, match: str | None = None, **kwargs) -> None:
    with pytest.raises(ArchiveError, match=match):
        extract_archive(z, staging, disk_free=kwargs.pop("disk_free", PLENTY), **kwargs)
    assert not staging.exists()
    assert not (staging.parent.parent.parent / "x").exists()


@pytest.mark.parametrize(
    "evil",
    ["../x", "parts/../../x", "../../../../Windows/x", "/x", "\\x", "C:/x", "C:\\x", "\\\\srv\\share\\x", "//srv/share/x",
     "CON", "parts/nul.dcx", "COM1.txt", "parts/LPT1", "a.", "a ", "a:stream", "a<b", 'a"b', "a|b", "a?b", "a*b"],
)
def test_zip_with_a_bad_name_is_rejected_entirely(tmp_path: Path, staging: Path, evil: str) -> None:
    z = make_zip(tmp_path / "m.zip", [("parts/good.dcx", b"ok"), (evil, b"pwned")])
    _assert_rejected(z, staging)


def test_zip_symlink_entry_is_rejected(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("parts/a.dcx", b"ok"), ("link", b"C:/Windows", (stat.S_IFLNK | 0o777) << 16)])
    _assert_rejected(z, staging, "symbolic link")


@pytest.mark.parametrize("kind", [stat.S_IFCHR, stat.S_IFIFO, stat.S_IFBLK, stat.S_IFSOCK])
def test_zip_special_file_entries_are_rejected(tmp_path: Path, staging: Path, kind: int) -> None:
    z = make_zip(tmp_path / "m.zip", [("dev", b"", (kind | 0o666) << 16)])
    _assert_rejected(z, staging, "special file")


def test_zip_regular_unix_mode_is_fine(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("a.txt", b"x", (stat.S_IFREG | 0o644) << 16)])
    extract_archive(z, staging, disk_free=PLENTY)
    assert (staging / "a.txt").read_bytes() == b"x"


def test_zip_names_differing_only_in_case_are_rejected(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("Parts/a.dcx", b"1"), ("parts/A.DCX", b"2")])
    _assert_rejected(z, staging, "more than once")


def test_zip_exact_duplicate_is_rejected(tmp_path: Path, staging: Path) -> None:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns about the duplicate name we create on purpose
        z = make_zip(tmp_path / "m.zip", [("a.txt", b"1"), ("a.txt", b"2")])
    _assert_rejected(z, staging, "more than once")


@pytest.mark.parametrize("entries", [[("a", b"1"), ("a/b", b"2")], [("a/b", b"2"), ("a", b"1")], [("a", b"1"), ("A/", b"")]])
def test_zip_file_and_folder_with_the_same_name_are_rejected(tmp_path: Path, staging: Path, entries) -> None:
    _assert_rejected(make_zip(tmp_path / "m.zip", entries), staging, "both as a file and as a folder")


def test_zip_folders_differing_only_in_case_merge_harmlessly(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("Parts/a.dcx", b"1"), ("parts/b.dcx", b"2")])
    extract_archive(z, staging, disk_free=PLENTY)
    assert sorted(p.name for p in staging.rglob("*.dcx")) == ["a.dcx", "b.dcx"]


def test_zip_bomb_ratio_is_rejected_before_writing(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("parts/ok.dcx", b"ok"), ("bomb.bin", b"\0" * 1000)])
    patch_central_sizes(z, "bomb.bin", file_size=200 * 1024**2)
    _assert_rejected(z, staging, "zip bomb")


def test_zip_member_larger_than_it_claims_is_stopped(tmp_path: Path, staging: Path) -> None:
    # zipfile itself stops at the declared size and then fails the CRC; our own byte count is a second layer.
    z = make_zip(tmp_path / "m.zip", [("big.bin", b"\0" * (3 * 1024 * 1024))])
    patch_central_sizes(z, "big.bin", file_size=1000)
    _assert_rejected(z, staging, "larger than it claims|damaged")


def test_copy_member_counts_bytes_itself(tmp_path: Path) -> None:
    class Lying:
        filename = "x.bin"
        file_size = 10

    class Src(io.BytesIO):
        def __enter__(self):
            return self

    class Zf:
        def open(self, _info):
            return Src(b"y" * 100)

    root = os.path.normcase(os.path.realpath(tmp_path))
    with pytest.raises(ArchiveError, match="larger than it claims"):
        archive._copy_member(Zf(), Lying(), tmp_path / "x.bin", root, None)


def test_zip_entry_count_cap(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [(f"f{i}.txt", b"x") for i in range(6)])
    _assert_rejected(z, staging, "more than 5", max_files=5)


def test_zip_total_size_cap(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("a.bin", b"x" * 600), ("b.bin", b"x" * 600)])
    _assert_rejected(z, staging, "more than allowed", max_total_bytes=1000)


def test_zip_needs_free_space_beyond_the_margin(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("a.bin", b"x" * 600)])
    _assert_rejected(z, staging, "disk space", disk_free=lambda _p: archive.DISK_MARGIN_BYTES + 100)


def test_zip_password_protected_is_rejected(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("a.bin", b"x")])
    patch_central_sizes(z, "a.bin", flag_bits=0x1)
    _assert_rejected(z, staging, "password")


def test_damaged_zip_is_rejected(tmp_path: Path, staging: Path) -> None:
    z = tmp_path / "m.zip"
    z.write_bytes(b"PK\x03\x04" + os.urandom(200))
    _assert_rejected(z, staging, "damaged")


def test_zip_crc_failure_is_rejected(tmp_path: Path, staging: Path) -> None:
    z = make_zip(tmp_path / "m.zip", [("a.bin", b"hello world" * 100)], compression=zipfile.ZIP_STORED)
    raw = bytearray(z.read_bytes())
    idx = raw.find(b"hello world")
    raw[idx] ^= 0xFF
    z.write_bytes(bytes(raw))
    _assert_rejected(z, staging, "damaged")


def test_zip_cancel_removes_staging(tmp_path: Path, staging: Path) -> None:
    ev = threading.Event()
    ev.set()
    z = make_zip(tmp_path / "m.zip", [("a.bin", b"x")])
    with pytest.raises(ArchiveCancelled):
        extract_archive(z, staging, disk_free=PLENTY, cancel_event=ev)
    assert not staging.exists()


# ---------- tar.exe path with a fake runner ----------


class FakeTar:
    """Stands in for tar.exe: answers -tf with ``listing`` and runs ``on_extract(staging)`` for -x."""

    def __init__(self, listing: list[str], on_extract=None, *, list_code: int = 0, extract_code: int = 0,
                 encoding: str = "mbcs" if os.name == "nt" else "utf-8") -> None:
        self.listing = listing
        self.on_extract = on_extract
        self.list_code = list_code
        self.extract_code = extract_code
        self.encoding = encoding
        self.calls: list[list[str]] = []

    def __call__(self, argv, should_abort):
        argv = list(argv)
        self.calls.append(argv)
        if "-tf" in argv:
            return RunResult(self.list_code, ("\r\n".join(self.listing) + "\r\n").encode(self.encoding))
        staging = Path(argv[argv.index("-C") + 1])
        if self.on_extract is not None:
            result = self.on_extract(staging, should_abort)
            if isinstance(result, RunResult):
                return result
        return RunResult(self.extract_code)


@pytest.fixture
def seven(tmp_path: Path) -> Path:
    f = tmp_path / "mod.7z"
    f.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\0" * 32)
    return f


@pytest.fixture
def rar(tmp_path: Path) -> Path:
    f = tmp_path / "mod.rar"
    f.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"\0" * 32)
    return f


@pytest.fixture
def tar_exe(tmp_path: Path) -> Path:
    f = tmp_path / "System32" / "tar.exe"
    f.parent.mkdir()
    f.write_bytes(b"MZ")  # never executed: the fake runner is used
    return f


def write_files(files: dict[str, bytes]):
    def run(staging: Path, _abort):
        for rel, data in files.items():
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return run


def test_tar_path_lists_then_extracts_with_absolute_tar_and_no_shell(seven: Path, staging: Path, tar_exe: Path) -> None:
    fake = FakeTar(["parts/", "parts/a.dcx", "Data0.bdt"], write_files({"parts/a.dcx": b"A", "Data0.bdt": b"DD"}))
    result = extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert (result.format, result.files, result.dirs, result.total_bytes) == (ArchiveFormat.SEVEN_ZIP, 2, 1, 3)
    assert fake.calls[0] == [str(tar_exe), "-tf", str(seven)]
    assert fake.calls[1] == [str(tar_exe), "-x", "-k", "-f", str(seven), "-C", str(staging)]


@pytest.mark.parametrize("evil", ["../evil.dll", "parts/../../x", "/abs", "C:/x", "CON", "parts/aux.dcx", "a:b", "x."])
def test_tar_listing_with_bad_names_is_rejected_before_extracting(seven: Path, staging: Path, tar_exe: Path, evil: str) -> None:
    fake = FakeTar(["parts/a.dcx", evil], lambda *_: pytest.fail("must not extract"))
    with pytest.raises(ArchiveError):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert len(fake.calls) == 1
    assert not staging.exists()


def test_tar_listing_case_duplicates_are_rejected(seven: Path, staging: Path, tar_exe: Path) -> None:
    fake = FakeTar(["Parts/a.dcx", "parts/A.dcx"])
    with pytest.raises(ArchiveError, match="more than once"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert len(fake.calls) == 1


def test_tar_listing_count_cap(seven: Path, staging: Path, tar_exe: Path) -> None:
    fake = FakeTar([f"f{i}" for i in range(11)])
    with pytest.raises(ArchiveError, match="more than 10"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY, max_files=10)
    assert len(fake.calls) == 1


def test_rar_listing_failure_suggests_manual_extraction(rar: Path, staging: Path, tar_exe: Path) -> None:
    fake = FakeTar([], list_code=1)
    with pytest.raises(ArchiveError, match="7-Zip or WinRAR"):
        extract_archive(rar, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert not staging.exists()


def test_rar_extraction_failure_suggests_manual_extraction(rar: Path, staging: Path, tar_exe: Path) -> None:
    fake = FakeTar(["parts/a.dcx"], write_files({"parts/a.dcx": b"A"}), extract_code=1)
    with pytest.raises(ArchiveError, match="Extract it manually"):
        extract_archive(rar, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert not staging.exists()


def test_missing_or_relative_tar_is_refused(seven: Path, staging: Path, tmp_path: Path) -> None:
    for tar in (tmp_path / "nope" / "tar.exe", Path("tar.exe")):
        with pytest.raises(ArchiveError, match="tar.exe"):
            extract_archive(seven, staging, runner=FakeTar([]), tar_path=tar, disk_free=PLENTY)


def test_default_tar_path_is_absolute_system32(monkeypatch) -> None:
    monkeypatch.setenv("SystemRoot", r"D:\Win")
    assert default_tar_path() == Path(r"D:\Win") / "System32" / "tar.exe"
    monkeypatch.setenv("SystemRoot", r"relative\Win")
    assert default_tar_path() == Path(r"C:\Windows") / "System32" / "tar.exe"


def test_post_walk_rejects_a_junction_and_never_follows_it_when_cleaning_up(seven: Path, staging: Path, tar_exe: Path,
                                                                          tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("junctions are Windows-only")
    import _winapi

    victim_dir = tmp_path / "victim"
    victim_dir.mkdir()
    (victim_dir / "precious.txt").write_text("do not delete")

    def make_junction(staging_dir: Path, _abort):
        (staging_dir / "parts").mkdir()
        _winapi.CreateJunction(str(victim_dir), str(staging_dir / "parts" / "escape"))

    fake = FakeTar(["parts/", "parts/escape/"], make_junction)
    with pytest.raises(ArchiveError, match="link or junction"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert not staging.exists()
    assert (victim_dir / "precious.txt").read_text() == "do not delete"


def test_post_walk_rejects_a_symlink(seven: Path, staging: Path, tar_exe: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")

    def make_symlink(staging_dir: Path, _abort):
        try:
            os.symlink(outside, staging_dir / "link.txt")
        except (OSError, NotImplementedError):
            pytest.skip("creating symlinks needs a privilege here")

    fake = FakeTar(["link.txt"], make_symlink)
    with pytest.raises(ArchiveError, match="link or junction"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert outside.read_text() == "secret"


def test_post_walk_rejects_a_hard_link_to_an_outside_file(seven: Path, staging: Path, tar_exe: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")

    def make_hardlink(staging_dir: Path, _abort):
        os.link(outside, staging_dir / "h.txt")

    fake = FakeTar(["h.txt"], make_hardlink)
    with pytest.raises(ArchiveError, match="hard link"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)
    assert outside.read_text() == "keep me"
    assert not staging.exists()


def test_post_walk_rejects_unsafe_names_created_on_disk(seven: Path, staging: Path, tar_exe: Path) -> None:
    fake = FakeTar(["ok.txt"], write_files({"ok.txt": b"x", "sneaky name .txt ": b"y"} if os.name != "nt" else {"ok.txt": b"x"}))
    if os.name == "nt":
        pytest.skip("Windows itself strips trailing spaces, so the name cannot be created here")
    with pytest.raises(ArchiveError):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY)


def test_post_walk_enforces_the_total_size_cap(seven: Path, staging: Path, tar_exe: Path) -> None:
    fake = FakeTar(["a.bin", "b.bin"], write_files({"a.bin": b"x" * 600, "b.bin": b"x" * 600}))
    with pytest.raises(ArchiveError, match="more data than allowed"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=PLENTY, max_total_bytes=1000)
    assert not staging.exists()


def test_disk_watchdog_stops_extraction_when_space_runs_out(seven: Path, staging: Path, tar_exe: Path) -> None:
    free = {"v": 50 * 1024**3}

    def extract(staging_dir: Path, should_abort):
        (staging_dir / "a.bin").write_bytes(b"x")
        free["v"] = archive.DISK_MARGIN_BYTES - 1  # the archive is filling the disk
        return RunResult(-9, aborted=True) if should_abort() else RunResult(0)

    fake = FakeTar(["a.bin"], extract)
    with pytest.raises(ArchiveError, match="disk is almost full"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=lambda _p: free["v"])
    assert not staging.exists()


def test_disk_watchdog_stops_extraction_beyond_the_size_cap(seven: Path, staging: Path, tar_exe: Path) -> None:
    free = {"v": 50 * 1024**3}

    def extract(staging_dir: Path, should_abort):
        free["v"] -= 2000  # 2000 bytes written so far, cap is 1000
        return RunResult(-9, aborted=True) if should_abort() else RunResult(0)

    fake = FakeTar(["a.bin"], extract)
    with pytest.raises(ArchiveError, match="more data than allowed"):
        extract_archive(seven, staging, runner=fake, tar_path=tar_exe, disk_free=lambda _p: free["v"], max_total_bytes=1000)


def test_cancel_during_tar_extraction(seven: Path, staging: Path, tar_exe: Path) -> None:
    ev = threading.Event()

    def extract(staging_dir: Path, should_abort):
        ev.set()
        return RunResult(-9, aborted=True) if should_abort() else RunResult(0)

    with pytest.raises(ArchiveCancelled):
        extract_archive(seven, staging, runner=FakeTar(["a"], extract), tar_path=tar_exe, disk_free=PLENTY, cancel_event=ev)
    assert not staging.exists()


def test_subprocess_runner_kills_on_abort(tmp_path: Path) -> None:
    import sys

    script = tmp_path / "sleepy.py"
    script.write_text("import time\ntime.sleep(30)\n")
    calls = {"n": 0}

    def abort():
        calls["n"] += 1
        return calls["n"] >= 2

    result = archive.subprocess_runner([sys.executable, "-I", str(script)], abort, poll_seconds=0.1)
    assert result.aborted


# ---------- real tar.exe ----------

REAL_TAR = default_tar_path()


@pytest.mark.skipif(not REAL_TAR.is_file(), reason="Windows tar.exe not available")
def test_real_tar_round_trip_of_a_7z(tmp_path: Path, staging: Path) -> None:
    src = tmp_path / "src"
    (src / "parts").mkdir(parents=True)
    (src / "msg" / "engus").mkdir(parents=True)
    (src / "parts" / "am_m_1000.partsbnd.dcx").write_bytes(b"P" * 5000)
    (src / "msg" / "engus" / "item_dlc2.msgbnd.dcx").write_bytes(b"M" * 100)
    (src / "Data0.bdt").write_bytes(b"D" * 10)
    out = tmp_path / "mod.7z"
    subprocess.run([str(REAL_TAR), "--format", "7zip", "-cf", str(out), "parts", "msg", "Data0.bdt"], cwd=src, check=True,
                   capture_output=True, timeout=120)
    assert detect_format(out) is ArchiveFormat.SEVEN_ZIP
    result = extract_archive(out, staging)
    assert result.format is ArchiveFormat.SEVEN_ZIP
    assert result.files == 3 and result.total_bytes == 5110
    assert (staging / "parts" / "am_m_1000.partsbnd.dcx").read_bytes() == b"P" * 5000
    assert (staging / "msg" / "engus" / "item_dlc2.msgbnd.dcx").read_bytes() == b"M" * 100
    assert (staging / "Data0.bdt").read_bytes() == b"D" * 10


@pytest.mark.skipif(not REAL_TAR.is_file(), reason="Windows tar.exe not available")
def test_real_tar_rejects_a_damaged_7z(tmp_path: Path, staging: Path) -> None:
    bad = tmp_path / "bad.7z"
    bad.write_bytes(b"7z\xbc\xaf\x27\x1c" + os.urandom(64))
    with pytest.raises(ArchiveError):
        extract_archive(bad, staging)
    assert not staging.exists()
