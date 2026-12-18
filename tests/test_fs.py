from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from ds3modmanager.core import _fs
from ds3modmanager.core._fs import IntegrityError, copy_atomic, sha256_of, stage_copy


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_sha256_of_matches_hashlib(tmp_path: Path) -> None:
    data = os.urandom(300_000)
    f = _write(tmp_path / "a.bin", data)
    assert sha256_of(f) == hashlib.sha256(data).hexdigest()


def test_stage_copy_returns_verified_temp_in_destination_dir(tmp_path: Path) -> None:
    src = _write(tmp_path / "src" / "DS30000.sl2", b"hello save")
    dest_dir = tmp_path / "dest"
    tmp = stage_copy(src, dest_dir, "DS30000.sl2")
    assert tmp.parent == dest_dir
    assert tmp.name != "DS30000.sl2"
    assert tmp.read_bytes() == b"hello save"
    assert src.read_bytes() == b"hello save"


def test_stage_copy_detects_corrupted_copy_and_removes_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _write(tmp_path / "src.sl2", b"A" * 5000)
    dest_dir = tmp_path / "dest"
    real = shutil.copyfileobj

    def truncating(fsrc, fdst, *a, **k):  # writes only part of the data
        fdst.write(fsrc.read(10))

    monkeypatch.setattr(_fs.shutil, "copyfileobj", truncating)
    with pytest.raises(IntegrityError):
        stage_copy(src, dest_dir, "x.sl2")
    monkeypatch.setattr(_fs.shutil, "copyfileobj", real)
    assert list(dest_dir.iterdir()) == []


def test_stage_copy_failure_midway_removes_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _write(tmp_path / "src.sl2", b"data")
    dest_dir = tmp_path / "dest"

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(_fs.shutil, "copyfileobj", boom)
    with pytest.raises(OSError, match="disk full"):
        stage_copy(src, dest_dir, "x.sl2")
    assert list(dest_dir.iterdir()) == []


def test_copy_atomic_replaces_existing_file_and_returns_hash(tmp_path: Path) -> None:
    src = _write(tmp_path / "src.sl2", b"new")
    dst = _write(tmp_path / "dst.sl2", b"old")
    digest = copy_atomic(src, dst)
    assert dst.read_bytes() == b"new"
    assert digest == hashlib.sha256(b"new").hexdigest()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dst.sl2", "src.sl2"]


def test_copy_atomic_failed_replace_leaves_destination_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _write(tmp_path / "src.sl2", b"new")
    dst = _write(tmp_path / "dst.sl2", b"old")

    def locked(*a, **k):
        raise PermissionError("file is in use")

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(PermissionError):
        copy_atomic(src, dst)
    monkeypatch.undo()
    assert dst.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dst.sl2", "src.sl2"]
