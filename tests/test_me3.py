"""Launching through me3: the generated profile, the command, DLL handling and the start. me3 itself never runs."""
from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

import pytest

from ds3modmanager.core import me3, modengine
from ds3modmanager.core.config import AppPaths, Settings
from ds3modmanager.core.modengine import ModEngineError, log_tail, prepare_launch, start
from ds3modmanager.core.profiles import LOADER_ME2, LOADER_ME3, Profile


def put(root: Path, *files: str, text: str = "x") -> Path:
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def exe(tmp_path: Path) -> Path:
    put(tmp_path / "me3" / "bin", "me3.exe", "me3-launcher.exe", "me3_mod_host.dll")
    return tmp_path / "me3" / "bin" / "me3.exe"


@pytest.fixture
def settings(exe: Path) -> Settings:
    return Settings(me3_path=str(exe))


def modded(*folders: Path, **fields) -> Profile:
    return Profile(**{"name": "p", "mod_folders": [str(f) for f in folders], "save_slot": "modded", **fields})


def written(plan) -> dict:
    return tomllib.loads(plan.config_path.read_text(encoding="utf-8"))


def paths_of(config: dict, kind: str) -> list[str]:
    return [item["path"] for item in config.get(kind, [])]


# ----- the plan -----


def test_me3_is_the_default_loader() -> None:
    assert Profile(name="p").loader == LOADER_ME3


def test_the_command_starts_me3_with_the_generated_profile(paths: AppPaths, settings: Settings, exe: Path, tmp_path: Path) -> None:
    plan = prepare_launch(modded(put(tmp_path / "m", "parts/a.dcx")), settings, paths)
    assert plan.config_path == paths.generated_dir / "darksouls3.me3"
    assert plan.command == [str(exe), "launch", "--auto-detect", "--profile", str(plan.config_path)]
    assert plan.cwd == exe.parent and plan.loader_name == "me3" and plan.warnings == []


def test_the_game_folder_from_settings_is_passed_on(paths: AppPaths, settings: Settings, tmp_path: Path) -> None:
    settings.game_path = str(put(tmp_path / "Game", "DarkSoulsIII.exe"))
    plan = prepare_launch(Profile(name="p"), settings, paths)
    assert plan.command[-2:] == ["--exe", str(tmp_path / "Game" / "DarkSoulsIII.exe")]


def test_the_top_mod_wins_so_me3_gets_the_order_reversed(paths: AppPaths, settings: Settings, tmp_path: Path) -> None:
    top, middle, bottom = (put(tmp_path / n, "parts/a.dcx") for n in ("top", "middle", "bottom"))
    config = written(prepare_launch(modded(top, middle, bottom), settings, paths))
    assert paths_of(config, "packages") == [str(bottom), str(middle), str(top)]
    assert len({p["id"] for p in config["packages"]}) == 3


def test_offline_blocks_the_servers_and_online_warns(paths: AppPaths, settings: Settings, tmp_path: Path) -> None:
    mod = put(tmp_path / "m", "parts/a.dcx")
    config = written(prepare_launch(modded(mod), settings, paths))
    assert config["start_online"] is False and config["profileVersion"] == "v1"
    assert config["supports"] == [{"game": "darksouls3"}]
    plan = prepare_launch(modded(mod, offline=False), settings, paths)
    assert written(plan)["start_online"] is True and "soft-ban" in plan.warnings[0]


def test_a_mods_own_profile_cannot_pick_the_save_file_or_go_online(paths: AppPaths, settings: Settings, tmp_path: Path) -> None:
    mod = put(tmp_path / "m", "Main/parts/a.dcx")
    (mod / "x.me3").write_text('savefile = "DS3BOA.sl2"\nstart_online = true\nmem_patch = false\n[[packages]]\npath = "Main"\n')
    config = written(prepare_launch(modded(mod), settings, paths))
    assert "savefile" not in config and config["start_online"] is False and config["mem_patch"] is False


def test_dll_settings_survive_into_the_generated_profile(paths: AppPaths, settings: Settings, tmp_path: Path) -> None:
    mod = put(tmp_path / "odd 'name' ünï", "A.dll", "B.dll")
    (mod / "x.me3").write_text(
        '[[natives]]\npath="A.dll"\nload_early=true\noptional=true\ninitializer={function="go"}\nfinalizer="end"\n'
        '[[natives]]\npath="B.dll"\ninitializer={delay={ms=250}}\n')
    assert written(prepare_launch(modded(mod), settings, paths))["natives"] == [
        {"path": str(mod / "A.dll"), "optional": True, "load_early": True, "initializer": {"function": "go"}, "finalizer": "end"},
        {"path": str(mod / "B.dll"), "initializer": {"delay": {"ms": 250}}},
    ]


def test_the_same_rules_as_before_apply(paths: AppPaths, settings: Settings, tmp_path: Path) -> None:
    mod = put(tmp_path / "m", "parts/a.dcx")
    with pytest.raises(ModEngineError, match="modded save slot"):
        prepare_launch(modded(mod, save_slot="vanilla"), settings, paths)
    with pytest.raises(ModEngineError, match="do not exist"):
        prepare_launch(modded(tmp_path / "gone"), settings, paths)
    assert not paths.generated_dir.exists()


def test_me3_must_be_set_complete_and_really_me3(paths: AppPaths, exe: Path, tmp_path: Path) -> None:
    other = str(exe.with_name("me3-launcher.exe"))
    for value, why in ((None, "not set"), (str(tmp_path / "no.exe"), "not found"), (other, "must point")):
        with pytest.raises(ModEngineError, match=why):
            prepare_launch(Profile(name="p"), Settings(me3_path=value), paths)
    (exe.parent / "me3_mod_host.dll").unlink()
    with pytest.raises(ModEngineError, match="not complete: me3_mod_host.dll"):
        prepare_launch(Profile(name="p"), Settings(me3_path=str(exe)), paths)


# ----- DLLs shared between mods -----


@pytest.fixture
def ashina(tmp_path: Path) -> Path:
    return put(tmp_path / "Ashina", "param/a.dcx", "natives/HoodiePatcher.ini", text="ashina")


@pytest.fixture
def hoodie(tmp_path: Path) -> Path:
    return put(tmp_path / "Hoodie", "HoodiePatcher.dll", "HoodiePatcher.ini", text="hoodie")


def quiet_popen(*_args, **_kwargs):
    return None


def test_a_dll_from_another_mod_is_copied_in_at_the_start_and_keeps_the_mods_own_settings(
        paths: AppPaths, settings: Settings, ashina: Path, hoodie: Path) -> None:
    plan = prepare_launch(modded(hoodie, ashina), settings, paths)
    target = ashina / "natives" / "HoodiePatcher.dll"
    assert paths_of(written(plan), "natives") == [str(target)]  # once, from Ashina, although Hoodie is on top
    assert not target.exists() and "copied into Ashina" in plan.notes[0] and plan.warnings == []
    start(plan, popen=quiet_popen)
    assert target.read_text() == "hoodie" and (ashina / "natives/HoodiePatcher.ini").read_text() == "ashina"
    again = prepare_launch(modded(hoodie, ashina), settings, paths)
    assert again.copies == () and paths_of(written(again), "natives") == [str(target)]


def test_the_dll_is_also_found_in_the_mod_library(paths: AppPaths, settings: Settings, ashina: Path) -> None:
    folder = put(paths.default_mods_dir / "Hoodie (1933-7003)", "HoodiePatcher.dll")
    (folder / "ds3mm-mod.json").write_text(json.dumps({
        "format": 1, "mod_id": 1933, "file_id": 7003, "name": "Hoodie", "version": "1", "file_name": "x", "kind": "dll",
        "installed_at": "2026-01-01T00:00:00+00:00", "root": ".", "source_url": "", "needs_review": True, "notes": []}))
    plan = prepare_launch(modded(ashina), settings, paths)
    assert [c.source for c in plan.copies] == [folder / "HoodiePatcher.dll"]


def test_a_dll_nobody_has_is_a_warning_not_a_refusal(paths: AppPaths, settings: Settings, ashina: Path) -> None:
    plan = prepare_launch(modded(ashina), settings, paths)
    assert "expects HoodiePatcher.dll" in plan.warnings[0] and "natives" not in written(plan)


def test_a_copy_that_fails_stops_the_start(paths: AppPaths, settings: Settings, ashina: Path, hoodie: Path) -> None:
    plan = prepare_launch(modded(ashina, hoodie), settings, paths)
    (hoodie / "HoodiePatcher.dll").unlink()
    started: list = []
    with pytest.raises(ModEngineError, match="Could not copy HoodiePatcher.dll"):
        start(plan, popen=lambda *a, **k: started.append(a))
    assert started == []


def test_mods_that_replace_the_same_parameters_are_pointed_out(paths: AppPaths, settings: Settings, tmp_path: Path) -> None:
    pouches, other = put(tmp_path / "Pouches", "Data0.bdt"), put(tmp_path / "Other", "Data0.bdt")
    loose = put(tmp_path / "Loose", "param/a.dcx")
    assert "Only the one nearest the top" in prepare_launch(modded(pouches, other), settings, paths).warnings[0]
    assert "may not work together" in prepare_launch(modded(loose, pouches), settings, paths).warnings[0]


# ----- Mod Engine 2 as the backup -----


@pytest.fixture
def me2_settings(tmp_path: Path) -> Settings:
    put(tmp_path / "ME2", "modengine2_launcher.exe")
    return Settings(me2_launcher_path=str(tmp_path / "ME2" / "modengine2_launcher.exe"))


def test_mod_engine_2_refuses_dll_mods(paths: AppPaths, me2_settings: Settings, hoodie: Path) -> None:
    with pytest.raises(ModEngineError, match="can't load DLL mods here: Hoodie"):
        prepare_launch(modded(hoodie, loader=LOADER_ME2), me2_settings, paths)


def test_mod_engine_2_gets_the_game_files_and_says_the_dlls_are_left_out(
        paths: AppPaths, me2_settings: Settings, tmp_path: Path) -> None:
    mod = put(tmp_path / "m", "Inner/parts/a.dcx", "Helper.dll")
    plan = prepare_launch(modded(mod, loader=LOADER_ME2), me2_settings, paths)
    assert [m["path"] for m in written(plan)["extension"]["mod_loader"]["mods"]] == [str(mod / "Inner")]
    assert "not loaded by Mod Engine 2" in plan.warnings[0] and plan.loader_name == "Mod Engine 2"


# ----- starting -----


def test_start_hides_the_console_and_keeps_the_output(paths: AppPaths, settings: Settings) -> None:
    plan = prepare_launch(Profile(name="p"), settings, paths)
    calls: list = []

    def popen(command, **kwargs):
        kwargs["stdout"].write(b"\x1b[31mERROR\x1b[0m no game\r\n\r\nbye\r\n")
        calls.append((command, kwargs))

    start(plan, popen=popen)
    (command, kwargs), = calls
    assert command == plan.command and kwargs["cwd"] == str(plan.cwd) and "shell" not in kwargs
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0) and kwargs["stdin"] == subprocess.DEVNULL
    assert log_tail(plan) == "ERROR no game\nbye"


def test_a_failed_start_names_the_loader(paths: AppPaths, settings: Settings) -> None:
    def popen(*_a, **_k):
        raise OSError("blocked by antivirus")

    with pytest.raises(ModEngineError, match="Could not start me3: blocked by antivirus"):
        start(prepare_launch(Profile(name="p"), settings, paths), popen=popen)


def test_children_do_not_inherit_the_built_apps_environment(paths: AppPaths, settings: Settings, monkeypatch) -> None:
    monkeypatch.setattr(modengine, "external_environment", lambda: {"CLEAN": "1"})
    seen: list = []
    start(prepare_launch(Profile(name="p"), settings, paths), popen=lambda _c, **k: seen.append(k["env"]))
    assert seen == [{"CLEAN": "1"}]


# ----- finding me3 -----


def test_detect_me3_path(tmp_path: Path) -> None:
    installed = tmp_path / "Local" / "Programs" / "garyttierney" / "me3" / "bin"
    drive = tmp_path / "D"

    def find() -> Path | None:
        return me3.detect_me3_path({"LOCALAPPDATA": str(tmp_path / "Local")}, [drive], which=lambda _n: None)

    assert find() is None
    put(drive / "me3" / "bin", "me3.exe")
    assert find() is None  # not complete
    put(drive / "me3" / "bin", "me3-launcher.exe", "me3_mod_host.dll")
    assert find() == drive / "me3" / "bin" / "me3.exe"
    put(installed, "me3.exe", "me3-launcher.exe", "me3_mod_host.dll")
    assert find() == installed / "me3.exe"
