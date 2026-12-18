"""Tests for the data-loss-critical save logic. Only temp dirs and fake .sl2 bytes."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ds3modmanager.core import _fs, saves
from ds3modmanager.core.config import AppPaths, Settings, load_settings
from ds3modmanager.core.saves import GameRunningError, SaveError, SaveManager

STEAM = "76561198000000001"
V0 = b"VANILLA-CHARACTER-LV10|" * 400
V1 = b"VANILLA-CHARACTER-LV35|" * 410  # vanilla after some play
M0 = b"MODDED-CHARACTER-LV80|" * 390


class FakeClock:
    """Strictly increasing timestamps so backup names are unique and ordered."""

    def __init__(self) -> None:
        self.t = datetime(2026, 12, 17, 19, 0, 0)

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=1)
        return self.t


@dataclass
class Env:
    paths: AppPaths
    settings: Settings
    mgr: SaveManager
    live_dir: Path

    @property
    def live(self) -> Path:
        return self.live_dir / "DS30000.sl2"

    @property
    def backups(self) -> Path:
        return self.settings.effective_backup_dir(self.paths)

    def slot_file(self, name: str) -> Path:
        return self.paths.slots_dir / name / "DS30000.sl2"

    def set_live(self, data: bytes) -> None:
        self.live.write_bytes(data)

    def all_contents(self) -> list[bytes]:
        out: list[bytes] = []
        for root in (self.live_dir, self.paths.slots_dir, self.backups):
            if root.is_dir():
                out.extend(p.read_bytes() for p in root.rglob("*") if p.is_file())
        return out

    def temp_litter(self) -> list[Path]:
        roots = (self.live_dir, self.paths.slots_dir, self.backups)
        return [p for r in roots if r.is_dir() for p in r.rglob("*.tmp")]


@pytest.fixture
def env(paths: AppPaths) -> Env:
    live_dir = paths.ds3_save_root / STEAM
    live_dir.mkdir(parents=True)
    (live_dir / "DS30000.sl2").write_bytes(V0)
    settings = Settings()
    return Env(paths, settings, SaveManager(paths, settings, now=FakeClock()), live_dir)


@pytest.fixture
def seeded(env: Env) -> Env:
    """Seeded vanilla+modded slots; modded slot holds M0, live holds V1 (played on vanilla)."""
    env.mgr.seed_slots()
    env.slot_file("modded").write_bytes(M0)
    env.set_live(V1)
    return env


def assert_slots_intact(env: Env) -> None:
    for name in env.mgr.list_slots():
        files = list((env.paths.slots_dir / name).glob("*.sl2"))
        assert len(files) == 1 and files[0].stat().st_size > 0, f"slot {name} lost its save"


# ---------- locating the live save ----------

def test_live_dir_raises_when_no_steam_folder(paths: AppPaths) -> None:
    mgr = SaveManager(paths, Settings())
    with pytest.raises(SaveError, match="save folder"):
        mgr.live_dir()


def test_find_live_save_returns_only_sl2_and_ignores_bak(env: Env) -> None:
    (env.live_dir / "DS30000.sl2.bak").write_bytes(b"bak")
    assert env.mgr.find_live_save() == env.live


def test_find_live_save_none_when_absent(env: Env) -> None:
    env.live.unlink()
    assert env.mgr.find_live_save() is None


def test_find_live_save_uses_whatever_sl2_exists(env: Env) -> None:
    env.live.rename(env.live_dir / "DS30001.sl2")
    assert env.mgr.find_live_save() == env.live_dir / "DS30001.sl2"


def test_find_live_save_ambiguous_raises(env: Env) -> None:
    (env.live_dir / "OTHER.sl2").write_bytes(b"x")
    env.live.rename(env.live_dir / "DS30002.sl2")
    with pytest.raises(SaveError, match="more than one"):
        env.mgr.find_live_save()


def test_find_live_save_prefers_ds30000_when_several(env: Env) -> None:
    (env.live_dir / "OTHER.sl2").write_bytes(b"x")
    assert env.mgr.find_live_save() == env.live


# ---------- slot names ----------

@pytest.mark.parametrize("name", ["", " ", "../x", "a/b", "a\\b", "CON", "nul", "com1", ".hidden", "x" * 80, "trail.", "bad:name", "-lead", "vanilla\n", "ok\r\n"])
def test_invalid_slot_names_rejected(env: Env, name: str) -> None:
    with pytest.raises(SaveError, match="slot name"):
        env.mgr.create_slot(name)
    assert not env.paths.slots_dir.exists() or list(env.paths.slots_dir.iterdir()) == []


@pytest.mark.parametrize("name", ["vanilla", "Pvp build", "modded-2", "run_3.1"])
def test_valid_slot_names_accepted(env: Env, name: str) -> None:
    env.mgr.create_slot(name)
    assert name in env.mgr.list_slots()


# ---------- seeding and slots ----------

def test_seed_slots_creates_vanilla_and_modded_from_live_and_sets_live_slot(env: Env) -> None:
    created = env.mgr.seed_slots()
    assert sorted(created) == ["modded", "vanilla"]
    assert env.slot_file("vanilla").read_bytes() == V0
    assert env.slot_file("modded").read_bytes() == V0
    assert env.settings.live_slot == "vanilla"
    assert load_settings(env.paths).live_slot == "vanilla"
    assert env.live.read_bytes() == V0


def test_seed_slots_takes_a_backup_first(env: Env) -> None:
    env.mgr.seed_slots()
    backups = env.mgr.list_backups()
    assert [b.reason for b in backups] == ["seed"]
    assert backups[0].path.read_bytes() == V0


def test_seed_slots_is_idempotent_and_never_overwrites(env: Env) -> None:
    env.mgr.seed_slots()
    env.slot_file("modded").write_bytes(M0)
    assert env.mgr.seed_slots() == []
    assert env.slot_file("modded").read_bytes() == M0
    assert len(env.mgr.list_backups()) == 1


def test_seed_slots_requires_a_live_save(env: Env) -> None:
    env.live.unlink()
    with pytest.raises(SaveError, match="no live save"):
        env.mgr.seed_slots()


def test_create_slot_copies_live_and_refuses_duplicates_case_insensitively(env: Env) -> None:
    env.mgr.create_slot("Pvp")
    assert env.slot_file("Pvp").read_bytes() == V0
    with pytest.raises(SaveError, match="already exists"):
        env.mgr.create_slot("pvp")


def test_list_slots_puts_reserved_first(env: Env) -> None:
    env.mgr.create_slot("zeta")
    env.mgr.create_slot("alpha")
    env.mgr.seed_slots()
    assert env.mgr.list_slots() == ["vanilla", "modded", "alpha", "zeta"]


# ---------- backups ----------

def test_backup_live_copies_exact_bytes_and_is_listed(env: Env) -> None:
    info = env.mgr.backup_live("manual")
    assert info.path.read_bytes() == V0
    assert info.reason == "manual"
    assert info.path.parent == env.backups
    assert [b.path for b in env.mgr.list_backups()] == [info.path]


def test_backups_never_collide_and_list_newest_first(env: Env) -> None:
    a = env.mgr.backup_live("manual")
    b = env.mgr.backup_live("manual")
    assert a.path != b.path
    assert [x.path for x in env.mgr.list_backups()] == [b.path, a.path]


def test_backup_reason_is_sanitised_so_it_cannot_escape_the_backup_dir(env: Env) -> None:
    info = env.mgr.backup_live("../../evil name")
    assert info.path.parent == env.backups


def test_backup_without_live_save_raises(env: Env) -> None:
    env.live.unlink()
    with pytest.raises(SaveError, match="no live save"):
        env.mgr.backup_live("manual")


# ---------- swap_to basics ----------

def test_swap_to_installs_target_and_records_slot(seeded: Env) -> None:
    result = seeded.mgr.swap_to("modded")
    assert seeded.live.read_bytes() == M0
    assert seeded.settings.live_slot == "modded"
    assert load_settings(seeded.paths).live_slot == "modded"
    assert result.previous_slot == "vanilla" and not result.noop
    assert seeded.temp_litter() == []


def test_swap_to_current_slot_is_a_noop(seeded: Env) -> None:
    before = sorted(seeded.backups.iterdir())
    result = seeded.mgr.swap_to("vanilla")
    assert result.noop
    assert seeded.live.read_bytes() == V1
    assert sorted(seeded.backups.iterdir()) == before


def test_swap_to_unknown_slot_raises_and_changes_nothing(seeded: Env) -> None:
    with pytest.raises(SaveError, match="does not exist"):
        seeded.mgr.swap_to("nope")
    assert seeded.live.read_bytes() == V1
    assert seeded.settings.live_slot == "vanilla"


def test_swap_to_saves_in_progress_play_back_into_previous_slot(seeded: Env) -> None:
    seeded.mgr.swap_to("modded")
    assert seeded.slot_file("vanilla").read_bytes() == V1


def test_swap_takes_a_verified_backup_before_the_live_file_is_replaced(seeded: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.replace
    seen: dict[str, bool] = {}

    def watching(src, dst, *a, **k):
        if Path(dst) == seeded.live:
            seen["backup_existed"] = any(p.read_bytes() == V1 for p in seeded.backups.iterdir())
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", watching)
    seeded.mgr.swap_to("modded")
    assert seen == {"backup_existed": True}
    assert any(b.reason == "pre-swap" and b.path.read_bytes() == V1 for b in seeded.mgr.list_backups())


def test_swap_archives_the_previous_slot_copy_it_overwrites(seeded: Env) -> None:
    seeded.mgr.swap_to("modded")
    archived = [b for b in seeded.mgr.list_backups() if b.reason == "slot-vanilla"]
    assert len(archived) == 1 and archived[0].path.read_bytes() == V0


def test_swap_does_not_archive_when_slot_copy_is_unchanged(env: Env) -> None:
    env.mgr.seed_slots()  # live == slot contents
    env.slot_file("modded").write_bytes(M0)
    env.mgr.swap_to("modded")
    assert [b for b in env.mgr.list_backups() if b.reason.startswith("slot-")] == []


def test_round_trip_vanilla_modded_vanilla_is_byte_identical(seeded: Env) -> None:
    seeded.mgr.swap_to("modded")
    assert seeded.live.read_bytes() == M0
    played_modded = b"MODDED-CHARACTER-LV99|" * 500
    seeded.set_live(played_modded)
    seeded.mgr.swap_to("vanilla")
    assert seeded.live.read_bytes() == V1  # exactly what vanilla looked like when we left it
    seeded.mgr.swap_to("modded")
    assert seeded.live.read_bytes() == played_modded
    seeded.mgr.swap_to("vanilla")
    assert seeded.live.read_bytes() == V1
    assert_slots_intact(seeded)


def test_swap_with_unknown_live_slot_keeps_the_live_save_in_a_backup(env: Env) -> None:
    env.mgr.create_slot("modded")
    env.slot_file("modded").write_bytes(M0)
    env.set_live(V1)
    assert env.settings.live_slot is None
    env.mgr.swap_to("modded")
    assert env.live.read_bytes() == M0
    assert any(b.path.read_bytes() == V1 for b in env.mgr.list_backups())


def test_swap_when_live_save_missing_just_installs_target(seeded: Env) -> None:
    seeded.live.unlink()
    seeded.mgr.swap_to("modded")
    assert seeded.live.read_bytes() == M0
    assert seeded.settings.live_slot == "modded"


def test_game_running_blocks_swap_and_touches_nothing(seeded: Env) -> None:
    mgr = SaveManager(seeded.paths, seeded.settings, now=FakeClock(), is_game_running=lambda: True)
    before = sorted(seeded.backups.iterdir())
    with pytest.raises(GameRunningError):
        mgr.swap_to("modded")
    assert seeded.live.read_bytes() == V1
    assert sorted(seeded.backups.iterdir()) == before


# ---------- failure injection: the live file must survive, nothing may be lost ----------

def _fail_copy_into(mp: pytest.MonkeyPatch, directory: Path) -> None:
    real = shutil.copyfileobj

    def fake(fsrc, fdst, *a, **k):
        if Path(fdst.name).parent == directory:
            raise OSError("injected copy failure")
        return real(fsrc, fdst, *a, **k)

    mp.setattr(_fs.shutil, "copyfileobj", fake)


def _corrupt_copy_into(mp: pytest.MonkeyPatch, directory: Path) -> None:
    real = shutil.copyfileobj

    def fake(fsrc, fdst, *a, **k):
        if Path(fdst.name).parent == directory:
            fdst.write(fsrc.read(7))  # silently truncated copy
            return None
        return real(fsrc, fdst, *a, **k)

    mp.setattr(_fs.shutil, "copyfileobj", fake)


def _fail_replace_into(mp: pytest.MonkeyPatch, directory: Path) -> None:
    real = os.replace

    def fake(src, dst, *a, **k):
        if Path(dst).parent == directory:
            raise PermissionError("injected: file in use")
        return real(src, dst, *a, **k)

    mp.setattr(os, "replace", fake)


STAGES = [
    pytest.param(_fail_copy_into, "backups", id="backup-copy-fails"),
    pytest.param(_fail_replace_into, "backups", id="backup-replace-fails"),
    pytest.param(_fail_copy_into, "slot", id="slot-copy-back-fails"),
    pytest.param(_fail_replace_into, "slot", id="slot-replace-fails"),
    pytest.param(_fail_copy_into, "live", id="live-stage-copy-fails"),
    pytest.param(_corrupt_copy_into, "live", id="live-stage-corrupt-copy"),
    pytest.param(_fail_replace_into, "live", id="live-os-replace-fails"),
]


@pytest.mark.parametrize("inject, where", STAGES)
def test_failure_anywhere_in_swap_leaves_live_intact_and_loses_nothing(
    seeded: Env, monkeypatch: pytest.MonkeyPatch, inject, where: str
) -> None:
    originals = {V0, V1, M0}
    directory = {"backups": seeded.backups, "slot": seeded.paths.slots_dir / "vanilla", "live": seeded.live_dir}[where]
    seeded.backups.mkdir(parents=True, exist_ok=True)
    inject(monkeypatch, directory)

    with pytest.raises(SaveError):
        seeded.mgr.swap_to("modded")

    monkeypatch.undo()
    assert seeded.live.read_bytes() == V1, "live save must be untouched"
    assert seeded.settings.live_slot == "vanilla"
    assert load_settings(seeded.paths).live_slot == "vanilla"
    assert originals <= set(seeded.all_contents()), "a copy of some save was lost"
    assert seeded.temp_litter() == []
    assert_slots_intact(seeded)


def test_failure_recording_the_new_slot_still_loses_nothing(seeded: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise OSError("settings disk error")

    monkeypatch.setattr(saves, "save_settings", boom)
    with pytest.raises(SaveError, match="could not be recorded"):
        seeded.mgr.swap_to("modded")
    monkeypatch.undo()
    assert seeded.live.read_bytes() == M0
    assert {V0, V1, M0} <= set(seeded.all_contents())
    assert_slots_intact(seeded)


# ---------- restore from backup ----------

def test_restore_backup_snapshots_current_save_first_then_restores(seeded: Env) -> None:
    old = seeded.mgr.backup_live("manual")
    seeded.set_live(b"SOMETHING-ELSE" * 50)
    seeded.mgr.restore_backup(old)
    assert seeded.live.read_bytes() == V1
    assert any(b.reason == "pre-restore" and b.path.read_bytes() == b"SOMETHING-ELSE" * 50 for b in seeded.mgr.list_backups())
    assert old.path.read_bytes() == V1  # the backup itself is never consumed


def test_restore_backup_rejects_files_outside_the_backup_dir(seeded: Env, tmp_path: Path) -> None:
    rogue = tmp_path / "rogue.sl2"
    rogue.write_bytes(b"not a backup")
    with pytest.raises(SaveError, match="not in the backup folder"):
        seeded.mgr.restore_backup(rogue)
    assert seeded.live.read_bytes() == V1


def test_restore_backup_blocked_while_game_running(seeded: Env) -> None:
    info = seeded.mgr.backup_live("manual")
    mgr = SaveManager(seeded.paths, seeded.settings, now=FakeClock(), is_game_running=lambda: True)
    with pytest.raises(GameRunningError):
        mgr.restore_backup(info)


def test_restore_backup_failure_leaves_live_intact(seeded: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    info = seeded.mgr.backup_live("manual")
    seeded.set_live(b"NEWER" * 100)
    _fail_replace_into(monkeypatch, seeded.live_dir)
    with pytest.raises(SaveError):
        seeded.mgr.restore_backup(info)
    monkeypatch.undo()
    assert seeded.live.read_bytes() == b"NEWER" * 100
    assert seeded.temp_litter() == []


# ---------- game-running detection ----------

class _Run:
    def __init__(self, out: str) -> None:
        self.stdout = out
        self.returncode = 0


def test_is_ds3_running_parses_tasklist_output() -> None:
    running = _Run("DarkSoulsIII.exe                1234 Console                    1    900,000 K\n")
    idle = _Run("INFO: No tasks are running which match the specified criteria.\n")
    assert saves.is_ds3_running(lambda *a, **k: running, platform="nt") is True
    assert saves.is_ds3_running(lambda *a, **k: idle, platform="nt") is False


def test_is_ds3_running_is_false_off_windows_or_when_tasklist_fails() -> None:
    assert saves.is_ds3_running(lambda *a, **k: _Run(""), platform="posix") is False

    def broken(*a, **k):
        raise FileNotFoundError("tasklist")

    assert saves.is_ds3_running(broken, platform="nt") is False


def test_backup_names_do_not_collide_even_with_identical_timestamps(paths: AppPaths) -> None:
    live_dir = paths.ds3_save_root / STEAM
    live_dir.mkdir(parents=True)
    (live_dir / "DS30000.sl2").write_bytes(V0)
    frozen = datetime(2026, 12, 17, 19, 0, 0)
    mgr = SaveManager(paths, Settings(), now=lambda: frozen)
    first = mgr.backup_live("manual")
    (live_dir / "DS30000.sl2").write_bytes(V1)
    second = mgr.backup_live("manual")
    assert first.path != second.path
    assert first.path.read_bytes() == V0 and second.path.read_bytes() == V1
    assert len(mgr.list_backups()) == 2
