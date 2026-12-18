from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from ds3modmanager.core.config import AppPaths, Settings
from ds3modmanager.core.modengine import (
    CONFIG_FILENAME,
    GAME_EXE_NAME,
    GAME_TYPE,
    ModEngineError,
    build_launch_command,
    prepare_launch,
    render_config,
    start,
    toml_string,
)
from ds3modmanager.core.profiles import Profile


def parse(profile: Profile) -> dict:
    return tomllib.loads(render_config(profile))


# ---------- TOML rendering ----------

def test_constants_match_what_the_plan_expects() -> None:
    assert GAME_TYPE == "ds3"
    assert CONFIG_FILENAME == "config_darksouls3.toml"
    assert GAME_EXE_NAME == "DarkSoulsIII.exe"


def test_config_lists_profile_mod_folders_in_order_under_the_mod_loader() -> None:
    folders = [r"C:\Mods\Convergence", r"D:\Games\Mods\Randomizer", "E:/Mods/Third"]
    cfg = parse(Profile(name="p", mod_folders=folders))
    loader = cfg["extension"]["mod_loader"]
    assert loader["enabled"] is True
    assert [m["path"] for m in loader["mods"]] == folders
    assert [m["name"] for m in loader["mods"]] == ["Convergence", "Randomizer", "Third"]
    assert all(m["enabled"] is True for m in loader["mods"])


def test_config_has_the_modengine_section_with_no_external_dlls() -> None:
    cfg = parse(Profile(name="p", mod_folders=["C:/m"]))
    assert cfg["modengine"] == {"debug": False, "external_dlls": []}
    assert cfg["extension"]["mod_loader"]["loose_params"] is False


def test_config_for_empty_profile_has_empty_mod_list() -> None:
    assert parse(Profile(name="p"))["extension"]["mod_loader"]["mods"] == []


def test_config_does_not_enable_any_anti_cheat_tooling() -> None:
    text = render_config(Profile(name="p", mod_folders=["C:/m"]))
    assert set(tomllib.loads(text)["extension"]) == {"mod_loader"}
    assert "scylla" not in text.lower()


def test_awkward_paths_survive_a_toml_round_trip() -> None:
    folders = ['C:\\Mods\\ünï "quoted" mod', "C:\\ends\\with\\backslash\\", "C:\\tab\there"]
    cfg = parse(Profile(name="p", mod_folders=folders))
    assert [m["path"] for m in cfg["extension"]["mod_loader"]["mods"]] == folders


def test_duplicate_folder_names_get_unique_labels() -> None:
    cfg = parse(Profile(name="p", mod_folders=["C:/a/Mod", "C:/b/Mod", "C:/c/Mod"]))
    assert [m["name"] for m in cfg["extension"]["mod_loader"]["mods"]] == ["Mod", "Mod (2)", "Mod (3)"]


def test_profile_name_in_header_comment_cannot_inject_toml() -> None:
    cfg = parse(Profile(name='x\n[evil]\nkey = 1', mod_folders=[]))
    assert "evil" not in cfg


@pytest.mark.parametrize("raw", ["plain", "a\\b", 'q"uote', "line\nbreak", "tab\t", "nul\x00", "del\x7f", "é✓", ""])
def test_toml_string_round_trips(raw: str) -> None:
    assert tomllib.loads(f"x = {toml_string(raw)}")["x"] == raw


# ---------- launch command ----------

def test_launch_command_is_an_argument_list_with_game_type_and_config() -> None:
    launcher = Path("C:/ME 2/modengine2_launcher.exe")
    config = Path("C:/Users/J D/AppData/config_darksouls3.toml")
    assert build_launch_command(launcher, config) == [str(launcher), "-t", "ds3", "-c", str(config)]


def test_launch_command_adds_game_path_when_given() -> None:
    launcher, config, exe = Path("L.exe"), Path("c.toml"), Path("G/DarkSoulsIII.exe")
    assert build_launch_command(launcher, config, exe)[-2:] == ["--game-path", str(exe)]


# ---------- prepare_launch ----------

@pytest.fixture
def me2(tmp_path: Path) -> Path:
    d = tmp_path / "ME2"
    d.mkdir()
    (d / "modengine2_launcher.exe").write_bytes(b"MZ")
    return d / "modengine2_launcher.exe"


@pytest.fixture
def mod_dir(tmp_path: Path) -> Path:
    d = tmp_path / "mods" / "Convergence"
    d.mkdir(parents=True)
    return d


def test_prepare_launch_writes_generated_config_and_builds_command(paths: AppPaths, me2: Path, mod_dir: Path) -> None:
    plan = prepare_launch(Profile(name="p", mod_folders=[str(mod_dir)], save_slot="modded", loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert plan.config_path == paths.data_dir / "generated" / CONFIG_FILENAME
    assert tomllib.loads(plan.config_path.read_text(encoding="utf-8"))["extension"]["mod_loader"]["mods"][0]["path"] == str(mod_dir)
    assert plan.command == [str(me2), "-t", "ds3", "-c", str(plan.config_path)]
    assert plan.cwd == me2.parent
    assert len(plan.warnings) == 1 and "can't block online play" in plan.warnings[0]


def test_prepare_launch_never_touches_the_users_own_me2_config(paths: AppPaths, me2: Path, mod_dir: Path) -> None:
    theirs = me2.parent / CONFIG_FILENAME
    theirs.write_text("# my seamless coop setup\nexternal_dlls = ['x']\n")
    prepare_launch(Profile(name="p", mod_folders=[str(mod_dir)], save_slot="modded", loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert theirs.read_text() == "# my seamless coop setup\nexternal_dlls = ['x']\n"


def test_prepare_launch_requires_a_configured_launcher(paths: AppPaths) -> None:
    with pytest.raises(ModEngineError, match="launcher"):
        prepare_launch(Profile(name="p", loader="me2"), Settings(), paths)


def test_prepare_launch_requires_the_launcher_file_to_exist(paths: AppPaths, tmp_path: Path) -> None:
    with pytest.raises(ModEngineError, match="not found"):
        prepare_launch(Profile(name="p", loader="me2"), Settings(me2_launcher_path=str(tmp_path / "nope.exe")), paths)


def test_prepare_launch_refuses_when_a_mod_folder_is_missing_and_writes_nothing(paths: AppPaths, me2: Path, tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    with pytest.raises(ModEngineError, match="gone"):
        prepare_launch(Profile(name="p", mod_folders=[str(gone)], loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert not (paths.data_dir / "generated").exists()


def test_prepare_launch_passes_game_path_exe_when_game_folder_configured(paths: AppPaths, me2: Path, tmp_path: Path) -> None:
    game = tmp_path / "Game"
    game.mkdir()
    (game / GAME_EXE_NAME).write_bytes(b"MZ")
    plan = prepare_launch(Profile(name="p", loader="me2"), Settings(me2_launcher_path=str(me2), game_path=str(game)), paths)
    assert plan.command[-2:] == ["--game-path", str(game / GAME_EXE_NAME)]


def test_prepare_launch_rejects_a_game_folder_without_the_exe(paths: AppPaths, me2: Path, tmp_path: Path) -> None:
    game = tmp_path / "Game"
    game.mkdir()
    with pytest.raises(ModEngineError, match=GAME_EXE_NAME):
        prepare_launch(Profile(name="p", loader="me2"), Settings(me2_launcher_path=str(me2), game_path=str(game)), paths)


def test_online_profile_with_mods_gets_a_soft_ban_warning(paths: AppPaths, me2: Path, mod_dir: Path) -> None:
    plan = prepare_launch(Profile(name="p", mod_folders=[str(mod_dir)], offline=False, save_slot="modded", loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert len(plan.warnings) == 1 and "soft-ban" in plan.warnings[0]


def test_online_profile_without_mods_has_no_warning(paths: AppPaths, me2: Path) -> None:
    plan = prepare_launch(Profile(name="p", offline=False, loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    assert plan.warnings == []


# ---------- start ----------

def test_start_runs_the_command_in_the_launcher_directory(paths: AppPaths, me2: Path) -> None:
    plan = prepare_launch(Profile(name="p", loader="me2"), Settings(me2_launcher_path=str(me2)), paths)
    calls = []
    start(plan, popen=lambda cmd, **kw: calls.append((cmd, kw)) or object())
    assert calls == [(plan.command, {"cwd": str(plan.cwd), "env": dict(os.environ), "close_fds": True})]


def test_start_wraps_os_errors(paths: AppPaths, me2: Path) -> None:
    plan = prepare_launch(Profile(name="p", loader="me2"), Settings(me2_launcher_path=str(me2)), paths)

    def boom(*a, **k):
        raise OSError("blocked by antivirus")

    with pytest.raises(ModEngineError, match="blocked by antivirus"):
        start(plan, popen=boom)
