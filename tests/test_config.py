from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ds3modmanager.core.config import (
    AppPaths,
    ConfigError,
    Settings,
    detect_game_path,
    detect_steam_id,
    load_settings,
    save_settings,
)


# ---------- AppPaths ----------

def test_app_paths_derive_from_appdata(tmp_path: Path) -> None:
    p = AppPaths(appdata=tmp_path)
    assert p.data_dir == tmp_path / "DS3ModManager"
    assert p.settings_file == tmp_path / "DS3ModManager" / "settings.json"
    assert p.profiles_dir == tmp_path / "DS3ModManager" / "profiles"
    assert p.slots_dir == tmp_path / "DS3ModManager" / "saves"
    assert p.default_backups_dir == tmp_path / "DS3ModManager" / "backups"
    assert p.ds3_save_root == tmp_path / "DarkSoulsIII"


def test_app_paths_from_environment_reads_appdata(tmp_path: Path) -> None:
    p = AppPaths.from_environment({"APPDATA": str(tmp_path)})
    assert p.appdata == tmp_path


def test_app_paths_from_environment_without_appdata_raises() -> None:
    with pytest.raises(ConfigError, match="APPDATA"):
        AppPaths.from_environment({})


# ---------- Settings persistence ----------

def test_load_settings_missing_file_returns_defaults(paths: AppPaths) -> None:
    s = load_settings(paths)
    assert s == Settings()
    assert s.live_slot is None
    assert s.game_path is None


def test_settings_round_trip(paths: AppPaths) -> None:
    original = Settings(
        game_path="C:/Games/DS3/Game",
        me2_launcher_path="C:/ME2/modengine2_launcher.exe",
        backup_dir="D:/backups",
        steam_id="76561198000000001",
        live_slot="vanilla",
        active_profile="Convergence",
    )
    save_settings(paths, original)
    assert load_settings(paths) == original


def test_save_settings_creates_data_dir_and_leaves_no_temp_files(paths: AppPaths) -> None:
    save_settings(paths, Settings(live_slot="modded"))
    assert paths.settings_file.is_file()
    assert [p.name for p in paths.data_dir.iterdir()] == ["settings.json"]


def test_load_settings_ignores_unknown_keys(paths: AppPaths) -> None:
    paths.data_dir.mkdir(parents=True)
    paths.settings_file.write_text(json.dumps({"live_slot": "vanilla", "from_the_future": 1}))
    assert load_settings(paths).live_slot == "vanilla"


def test_load_settings_corrupt_file_is_set_aside_not_deleted(paths: AppPaths) -> None:
    paths.data_dir.mkdir(parents=True)
    paths.settings_file.write_text("{ not json")
    s = load_settings(paths)
    assert s == Settings()
    preserved = paths.data_dir / "settings.json.corrupt"
    assert preserved.read_text() == "{ not json"


def test_effective_backup_dir_prefers_override(paths: AppPaths) -> None:
    assert Settings().effective_backup_dir(paths) == paths.default_backups_dir
    assert Settings(backup_dir="D:/b").effective_backup_dir(paths) == Path("D:/b")


# ---------- SteamID64 detection ----------

def _mk_steam_dir(paths: AppPaths, steam_id: str, *, with_save: bool = True, mtime: float | None = None) -> Path:
    d = paths.ds3_save_root / steam_id
    d.mkdir(parents=True)
    if with_save:
        f = d / "DS30000.sl2"
        f.write_bytes(b"x")
        if mtime is not None:
            os.utime(f, (mtime, mtime))
    return d


def test_detect_steam_id_none_when_root_missing(paths: AppPaths) -> None:
    assert detect_steam_id(paths) is None


def test_detect_steam_id_single_numeric_dir(paths: AppPaths) -> None:
    _mk_steam_dir(paths, "76561198000000001")
    assert detect_steam_id(paths) == "76561198000000001"


def test_detect_steam_id_ignores_non_numeric_dirs(paths: AppPaths) -> None:
    _mk_steam_dir(paths, "76561198000000001")
    (paths.ds3_save_root / "not-a-steam-id").mkdir()
    assert detect_steam_id(paths) == "76561198000000001"


def test_detect_steam_id_picks_newest_save_when_several(paths: AppPaths) -> None:
    _mk_steam_dir(paths, "76561198000000001", mtime=1_000)
    _mk_steam_dir(paths, "76561198000000002", mtime=2_000)
    assert detect_steam_id(paths) == "76561198000000002"


def test_detect_steam_id_prefers_dir_that_holds_a_save(paths: AppPaths) -> None:
    _mk_steam_dir(paths, "76561198000000001", mtime=1_000)
    _mk_steam_dir(paths, "76561198000000009", with_save=False)
    assert detect_steam_id(paths) == "76561198000000001"


def test_detect_steam_id_override_wins(paths: AppPaths) -> None:
    _mk_steam_dir(paths, "76561198000000001")
    assert detect_steam_id(paths, override="76561198000000042") == "76561198000000042"


def test_detect_steam_id_rejects_non_numeric_override(paths: AppPaths) -> None:
    with pytest.raises(ConfigError, match="SteamID64"):
        detect_steam_id(paths, override="../evil")


DECIMAL_ID = "76561198000000001"
HEX_ID = "01100001025e4c01"  # the same made-up account, the way DS3 names its save folder


def test_detect_steam_id_finds_the_hexadecimal_folder_ds3_creates(paths: AppPaths) -> None:
    """The layout of a real install: a hex account folder next to files and folders that are not accounts."""
    _mk_steam_dir(paths, HEX_ID)
    (paths.ds3_save_root / "GraphicsConfig.xml").write_text("<config/>")
    (paths.ds3_save_root / "steam_autocloud.vdf").write_text("")
    (paths.ds3_save_root / "unmodded").mkdir()
    assert detect_steam_id(paths) == HEX_ID


def test_detect_steam_id_accepts_an_uppercase_hex_folder(paths: AppPaths) -> None:
    _mk_steam_dir(paths, HEX_ID.upper())
    assert detect_steam_id(paths) == HEX_ID.upper()


@pytest.mark.parametrize("name", ["20261217", "1", "deadbeefdeadbeef", "01100001025e4c01 - Copy", "01100001025e4c0", "01100001025e4c011"])
def test_detect_steam_id_never_takes_a_players_own_folder_for_an_account(paths: AppPaths, name: str) -> None:
    """A hand-made backup folder can hold a newer .sl2 than the live one; it must never become the live save."""
    _mk_steam_dir(paths, name, mtime=2_000)
    assert detect_steam_id(paths) is None
    _mk_steam_dir(paths, HEX_ID, mtime=1_000)
    assert detect_steam_id(paths) == HEX_ID


@pytest.mark.parametrize("override", [DECIMAL_ID, HEX_ID])
@pytest.mark.parametrize("folder", [DECIMAL_ID, HEX_ID])
def test_detect_steam_id_override_finds_the_folder_in_either_form(paths: AppPaths, override: str, folder: str) -> None:
    _mk_steam_dir(paths, folder)
    assert detect_steam_id(paths, override=override) == folder


# ---------- Game path detection ----------

def _fake_steam_library(root: Path) -> Path:
    game = root / "steamapps" / "common" / "DARK SOULS III" / "Game"
    game.mkdir(parents=True)
    (game / "DarkSoulsIII.exe").write_bytes(b"MZ")
    return game


def test_detect_game_path_finds_default_steam_install(tmp_path: Path) -> None:
    steam = tmp_path / "Steam"
    game = _fake_steam_library(steam)
    assert detect_game_path(steam_roots=[steam]) == game


def test_detect_game_path_follows_libraryfolders_vdf(tmp_path: Path) -> None:
    steam = tmp_path / "Steam"
    (steam / "steamapps").mkdir(parents=True)
    other = tmp_path / "Games" / "SteamLibrary"
    game = _fake_steam_library(other)
    vdf = '"libraryfolders"\n{\n  "0"\n  {\n    "path"\t\t"%s"\n  }\n}\n' % str(other).replace("\\", "\\\\")
    (steam / "steamapps" / "libraryfolders.vdf").write_text(vdf)
    assert detect_game_path(steam_roots=[steam]) == game


def test_detect_game_path_none_when_absent(tmp_path: Path) -> None:
    assert detect_game_path(steam_roots=[tmp_path / "Steam"]) is None


@pytest.mark.parametrize("bad", ["123\n", "\u0661\u0662\u0663", "12 3", ""])
def test_detect_steam_id_rejects_sneaky_overrides(paths: AppPaths, bad: str) -> None:
    if bad == "":
        assert detect_steam_id(paths, override=bad) is None  # empty means "no override"
    else:
        with pytest.raises(ConfigError, match="SteamID64"):
            detect_steam_id(paths, override=bad)


# ---------- backup folder validation (review findings 5 and 6) ----------

from ds3modmanager.core.config import validate_backup_dir  # noqa: E402


def test_backup_dir_must_be_absolute(paths: AppPaths) -> None:
    with pytest.raises(ConfigError, match="absolute"):
        validate_backup_dir(paths, "backups")
    with pytest.raises(ConfigError, match="absolute"):
        validate_backup_dir(paths, "  ")


@pytest.mark.parametrize(
    "where",
    ["save_root", "save_child", "slots", "slot_child", "data_dir", "appdata_root", "profiles", "generated"],
)
def test_backup_dir_may_not_overlap_saves_or_app_data(paths: AppPaths, where: str) -> None:
    bad = {
        "save_root": paths.ds3_save_root,
        "save_child": paths.ds3_save_root / "76561198000000001",
        "slots": paths.slots_dir,
        "slot_child": paths.slots_dir / "vanilla",
        "data_dir": paths.data_dir,
        "appdata_root": paths.appdata,  # contains the save folder and the app's own data
        "profiles": paths.profiles_dir,
        "generated": paths.data_dir / "generated",
    }[where]
    with pytest.raises(ConfigError, match="overlap|inside|contain"):
        validate_backup_dir(paths, str(bad))


def test_backup_dir_accepts_ordinary_locations(paths: AppPaths, tmp_path: Path) -> None:
    assert validate_backup_dir(paths, str(tmp_path / "elsewhere")) == tmp_path / "elsewhere"
    mine = paths.data_dir / "my backups"
    assert validate_backup_dir(paths, str(mine)) == mine
    assert validate_backup_dir(paths, str(paths.default_backups_dir)) == paths.default_backups_dir


def test_load_settings_drops_an_invalid_backup_dir_but_keeps_everything_else(paths: AppPaths) -> None:
    paths.settings_file.parent.mkdir(parents=True, exist_ok=True)
    paths.settings_file.write_text(json.dumps({"backup_dir": "relative/path", "game_path": "/g"}), encoding="utf-8")
    loaded = load_settings(paths)
    assert loaded.backup_dir is None
    assert loaded.game_path == "/g"
    assert loaded.effective_backup_dir(paths) == paths.default_backups_dir
