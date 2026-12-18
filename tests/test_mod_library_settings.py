"""Settings for downloads: mod library folder validation, load-time fallback, backup/mod-library overlap,
and the save rule (a profile with mods must use a non-vanilla save slot)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ds3modmanager.core.config import (
    AppPaths,
    ConfigError,
    Settings,
    game_install_dirs,
    load_settings,
    save_settings,
    validate_backup_dir,
    validate_mods_dir,
)
from ds3modmanager.core.modengine import SAVE_RULE_MESSAGE, ModEngineError, prepare_launch, save_rule_problem
from ds3modmanager.core.profiles import Profile
from ds3modmanager.core.saves import MODDED_SLOT, RESERVED_SLOTS, VANILLA_SLOT

# ---------- defaults ----------


def test_default_mods_dir_and_new_fields(paths: AppPaths) -> None:
    assert paths.default_mods_dir == paths.data_dir / "mods"
    s = Settings()
    assert s.mods_dir is None and s.nexus_api_key_protected is None and s.nxm_previous_handler is None
    assert s.effective_mods_dir(paths) == paths.default_mods_dir
    assert Settings(mods_dir=r"D:\Mods").effective_mods_dir(paths) == Path(r"D:\Mods")


def test_new_fields_round_trip_through_settings_json(paths: AppPaths, tmp_path: Path) -> None:
    s = Settings(mods_dir=str(tmp_path / "Library"), nexus_api_key_protected="AQAAANCMnd8BFdER", nxm_previous_handler='{"format": 1, "previous": null}')
    save_settings(paths, s)
    assert load_settings(paths) == s


# ---------- validate_mods_dir ----------


@pytest.fixture
def game(tmp_path: Path) -> Path:
    g = tmp_path / "Steam" / "steamapps" / "common" / "DARK SOULS III" / "Game"
    g.mkdir(parents=True)
    return g


def test_good_mods_dirs(paths: AppPaths, tmp_path: Path) -> None:
    s = Settings()
    for good in (tmp_path / "Mods", paths.default_mods_dir, paths.data_dir / "elsewhere"):
        assert validate_mods_dir(paths, s, str(good)) == good


@pytest.mark.parametrize("value", ["", "   ", "mods", r"relative\mods", None])
def test_mods_dir_must_be_absolute(paths: AppPaths, value) -> None:
    with pytest.raises(ConfigError, match="absolute"):
        validate_mods_dir(paths, Settings(), value)


@pytest.mark.parametrize("root", ["C:\\", "D:\\", "C:/"])
def test_mods_dir_may_not_be_a_drive_root(paths: AppPaths, root: str) -> None:
    with pytest.raises(ConfigError):
        validate_mods_dir(paths, Settings(), root)


def test_mods_dir_may_not_overlap_saves_app_data_or_backups(paths: AppPaths, tmp_path: Path) -> None:
    custom_backups = tmp_path / "MyBackups"
    s = Settings(backup_dir=str(custom_backups))
    bad = [
        paths.ds3_save_root, paths.ds3_save_root / "0110000100000000" / "mods", paths.appdata,
        paths.slots_dir, paths.slots_dir / "modded", paths.profiles_dir, paths.generated_dir,
        paths.default_backups_dir, paths.default_backups_dir / "mods", paths.data_dir,
        custom_backups, custom_backups / "mods", tmp_path,
    ]
    for value in bad:
        with pytest.raises(ConfigError, match="may not overlap"):
            validate_mods_dir(paths, s, str(value))


def test_mods_dir_may_not_overlap_the_game_install(paths: AppPaths, game: Path) -> None:
    s = Settings(game_path=str(game))
    assert game_install_dirs(str(game)) == [game, game.parent]
    for value in (game, game / "mods", game.parent, game.parent / "mods", game.parent.parent):
        with pytest.raises(ConfigError, match="game folder"):
            validate_mods_dir(paths, s, str(value))
    assert validate_mods_dir(paths, s, str(game.parent.parent / "Mods for DS3")) == game.parent.parent / "Mods for DS3"


def test_game_install_dirs_without_a_game_folder_name(tmp_path: Path) -> None:
    assert game_install_dirs(None) == [] and game_install_dirs("  ") == []
    assert game_install_dirs(str(tmp_path / "DS3")) == [tmp_path / "DS3"]


def test_mods_dir_comparison_ignores_case(paths: AppPaths) -> None:
    with pytest.raises(ConfigError):
        validate_mods_dir(paths, Settings(), str(paths.slots_dir).upper())


# ---------- backup dir vs mod library ----------


def test_backup_dir_may_not_overlap_the_default_mod_library(paths: AppPaths) -> None:
    for value in (paths.default_mods_dir, paths.default_mods_dir / "backups"):
        with pytest.raises(ConfigError, match="mod library"):
            validate_backup_dir(paths, str(value))


def test_backup_dir_is_checked_against_the_configured_mod_library(paths: AppPaths, tmp_path: Path) -> None:
    library = tmp_path / "D" / "Library"
    s = Settings(mods_dir=str(library))
    with pytest.raises(ConfigError, match="mod library"):
        validate_backup_dir(paths, str(library / "backups"), s)
    with pytest.raises(ConfigError, match="mod library"):
        validate_backup_dir(paths, str(tmp_path / "D"), s)  # contains the library
    # with a custom library, the default library location is free for backups
    assert validate_backup_dir(paths, str(paths.default_mods_dir), s) == paths.default_mods_dir


# ---------- load-time fallback ----------


def write_settings(paths: AppPaths, data: dict) -> None:
    paths.settings_file.parent.mkdir(parents=True, exist_ok=True)
    paths.settings_file.write_text(json.dumps(data), encoding="utf-8")


def test_unsafe_mods_dir_in_the_file_falls_back_to_the_default(paths: AppPaths) -> None:
    write_settings(paths, {"mods_dir": str(paths.ds3_save_root / "mods"), "game_path": None})
    s = load_settings(paths)
    assert s.mods_dir is None
    assert s.effective_mods_dir(paths) == paths.default_mods_dir


@pytest.mark.parametrize("value", ["relative", 5, ["x"], "C:\\"])
def test_odd_mods_dir_values_fall_back(paths: AppPaths, value) -> None:
    write_settings(paths, {"mods_dir": value})
    assert load_settings(paths).mods_dir is None


def test_mods_dir_inside_the_game_falls_back(paths: AppPaths, game: Path) -> None:
    write_settings(paths, {"mods_dir": str(game / "mods"), "game_path": str(game)})
    s = load_settings(paths)
    assert s.mods_dir is None and s.game_path == str(game)


def test_good_mods_dir_is_kept(paths: AppPaths, tmp_path: Path) -> None:
    write_settings(paths, {"mods_dir": str(tmp_path / "Library")})
    assert load_settings(paths).mods_dir == str(tmp_path / "Library")


def test_backup_dir_inside_the_default_mod_library_falls_back(paths: AppPaths) -> None:
    write_settings(paths, {"backup_dir": str(paths.default_mods_dir / "bk")})
    assert load_settings(paths).backup_dir is None


def test_mods_dir_clashing_with_a_valid_backup_dir_loses(paths: AppPaths, tmp_path: Path) -> None:
    write_settings(paths, {"backup_dir": str(tmp_path / "Both"), "mods_dir": str(tmp_path / "Both" / "mods")})
    s = load_settings(paths)
    assert s.backup_dir == str(tmp_path / "Both") and s.mods_dir is None


def test_saved_protected_key_and_handler_survive_loading(paths: AppPaths) -> None:
    write_settings(paths, {"nexus_api_key_protected": "QUJD", "nxm_previous_handler": "{}"})
    s = load_settings(paths)
    assert (s.nexus_api_key_protected, s.nxm_previous_handler) == ("QUJD", "{}")


# ---------- save rule ----------


def test_reserved_slot_names() -> None:
    assert (VANILLA_SLOT, MODDED_SLOT) == ("vanilla", "modded")
    assert RESERVED_SLOTS == ("vanilla", "modded")


@pytest.mark.parametrize("slot", [None, "", "   ", "vanilla", "Vanilla", " VANILLA "])
def test_modded_profile_needs_a_non_vanilla_slot(slot) -> None:
    profile = Profile(name="Cinders run", mod_folders=[r"D:\Mods\Cinders"], save_slot=slot)
    assert save_rule_problem(profile) == SAVE_RULE_MESSAGE
    assert SAVE_RULE_MESSAGE == "Modded profiles must use a modded save slot. Pick a slot other than 'vanilla' in the profile."


@pytest.mark.parametrize("slot", ["modded", "Cinders", "vanilla-copy"])
def test_modded_profile_with_a_modded_slot_is_fine(slot) -> None:
    assert save_rule_problem(Profile(name="p", mod_folders=[r"D:\Mods\Cinders"], save_slot=slot)) is None


@pytest.mark.parametrize("slot", [None, "vanilla", "modded"])
def test_profile_without_mods_is_unaffected(slot) -> None:
    assert save_rule_problem(Profile(name="p", mod_folders=[], save_slot=slot)) is None


@pytest.fixture
def me2(tmp_path: Path) -> Path:
    exe = tmp_path / "ME2" / "modengine2_launcher.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    return exe


@pytest.mark.parametrize("slot", [None, "vanilla", "VANILLA"])
def test_prepare_launch_refuses_and_writes_nothing(paths: AppPaths, me2: Path, tmp_path: Path, slot) -> None:
    mod = tmp_path / "Cinders"
    mod.mkdir()
    with pytest.raises(ModEngineError) as info:
        prepare_launch(Profile(name="p", mod_folders=[str(mod)], save_slot=slot, loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert str(info.value) == SAVE_RULE_MESSAGE
    assert not paths.generated_dir.exists()


def test_prepare_launch_without_mods_works_on_the_vanilla_slot(paths: AppPaths, me2: Path) -> None:
    plan = prepare_launch(Profile(name="p", mod_folders=[], save_slot="vanilla", loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert plan.config_path.is_file()


def test_prepare_launch_with_mods_and_a_modded_slot_works(paths: AppPaths, me2: Path, tmp_path: Path) -> None:
    mod = tmp_path / "Cinders"
    mod.mkdir()
    plan = prepare_launch(Profile(name="p", mod_folders=[str(mod)], save_slot="Cinders", loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert plan.config_path.is_file()
