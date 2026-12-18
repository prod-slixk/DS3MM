"""core.modfiles: what a mod folder gives the game, on folders shaped like real Nexus mods."""
from __future__ import annotations

from pathlib import Path

import pytest

from ds3modmanager.core import modfiles
from ds3modmanager.core.modfiles import ModContentError, copy_dll, dll_sources, has_side_dlls, pick_dlls, read_mod


def put(root: Path, *files: str, text: str = "x") -> Path:
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def names(dlls) -> list[str]:
    return [d.name for d in dlls]


# ----- game files -----


def test_a_plain_game_file_mod_is_one_package(tmp_path: Path) -> None:
    mod = read_mod(put(tmp_path / "m", "parts/a.dcx", "msg/b.dcx"))
    assert mod.packages == (tmp_path / "m",) and not mod.natives and not mod.missing and not mod.needs_me3


def test_a_mod_kept_in_a_wrapper_folder_uses_the_inner_root(tmp_path: Path) -> None:
    mod = read_mod(put(tmp_path / "m", "readme.txt", "Cool Mod/parts/a.dcx"))
    assert mod.packages == (tmp_path / "m" / "Cool Mod",)


def test_an_unrecognised_folder_is_still_passed_on_whole(tmp_path: Path) -> None:
    assert read_mod(put(tmp_path / "m", "something.bin")).packages == (tmp_path / "m",)


def test_several_versions_side_by_side_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ModContentError, match="several mod folders"):
        read_mod(put(tmp_path / "m", "Easy/parts/a.dcx", "Hard/parts/a.dcx"))


def test_dlls_in_the_natives_folder_belong_to_the_mod(tmp_path: Path) -> None:
    mod = read_mod(put(tmp_path / "m", "parts/a.dcx", "natives/Helper.dll", "natives/Helper.ini"))
    assert names(mod.natives) == ["Helper.dll"] and mod.needs_me3 and not mod.missing


def test_dlls_beside_the_game_files_belong_to_the_mod_but_loader_files_do_not(tmp_path: Path) -> None:
    mod = read_mod(put(tmp_path / "m", "Mod/parts/a.dcx", "extra/Helper.dll", "dinput8.dll", "modengine2/bin/lua.dll",
                       "modengine2.dll", "me3/bin/me3_mod_host.dll"))
    assert names(mod.natives) == ["Helper.dll"]


def test_a_settings_file_without_its_dll_means_the_dll_is_expected(tmp_path: Path) -> None:
    """The Blades of Ashina ships HoodiePatcher.ini and tells you to fetch the DLL yourself."""
    folder = put(tmp_path / "ashina", "param/a.dcx", "natives/HoodiePatcher.ini")
    mod = read_mod(folder)
    assert [d.path for d in mod.missing] == [folder / "natives" / "HoodiePatcher.dll"]
    assert mod.missing[0].optional and mod.needs_me3


# ----- DLL mods -----


def test_the_me3_build_of_a_dll_is_used(tmp_path: Path) -> None:
    """DS3 Havok Crash Helper ships one build per loader."""
    folder = put(tmp_path / "m", "H/dist/me3/Helper.dll", "H/dist/ModEngine2/Helper.dll", "H/src/README.txt")
    assert [d.path for d in read_mod(folder).natives] == [folder / "H/dist/me3/Helper.dll"]


def test_a_build_not_made_for_mod_engine_2_is_preferred(tmp_path: Path) -> None:
    folder = put(tmp_path / "m", "ModEngine2/Helper.dll", "Helper.dll")
    assert pick_dlls(folder) == [folder / "Helper.dll"]


def test_two_builds_nothing_tells_apart_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ModContentError, match="several versions of Helper.dll"):
        read_mod(put(tmp_path / "m", "v1/Helper.dll", "v2/Helper.dll"))


# ----- the author's .me3 profile -----

PROFILE = """
profileVersion = "v1"
savefile = "DS3BOA.sl2"
start_online = true
disable_arxan = true
mem_patch_heap_size = 1024

[[supports]]
game = "{game}"

[[packages]]
id = "main"
path = "Main"

[[natives]]
path = 'Main\\natives\\First.dll'
load_after = [{{ id = "Second.dll", optional = false }}]
initializer = {{ function = "go" }}

[[natives]]
path = "Main/natives/Second.dll"
load_early = true
initializer = {{ delay = {{ ms = 500 }} }}

[[natives]]
path = "Main/natives/Off.dll"
enabled = false
"""


def profiled(root: Path, game: str = "darksouls3", text: str | None = None) -> Path:
    put(root, "Main/parts/a.dcx", "Main/natives/First.dll", "Main/natives/Off.dll", "Main/natives/Second.ini")
    (root / "mod.me3").write_text(text if text is not None else PROFILE.format(game=game), encoding="utf-8")
    return root


def test_the_authors_profile_names_packages_dlls_order_and_settings(tmp_path: Path) -> None:
    folder = profiled(tmp_path / "m")
    (folder / "Main/natives/Second.dll").write_text("x")
    mod = read_mod(folder)
    assert mod.packages == (folder / "Main",)
    assert names(mod.natives) == ["Second.dll", "First.dll"]  # load_after
    second, first = mod.natives
    assert second.load_early and second.initializer == {"delay": {"ms": 500}}
    assert first.initializer == {"function": "go"} and not first.optional
    assert mod.disable_arxan is True and mod.heap_size == 1024 and mod.mem_patch is None


def test_the_authors_save_file_is_not_used_and_that_is_said(tmp_path: Path) -> None:
    assert any("save file" in note for note in read_mod(profiled(tmp_path / "m")).notes)


def test_a_dll_the_author_lists_but_does_not_ship_is_missing(tmp_path: Path) -> None:
    folder = profiled(tmp_path / "m")
    (missing,) = read_mod(folder).missing
    assert missing.path == folder / "Main" / "natives" / "Second.dll" and missing.load_early and not missing.optional


def test_a_profile_for_another_game_or_a_broken_one_is_ignored(tmp_path: Path) -> None:
    for name, kwargs in (("a", {"game": "eldenring"}), ("b", {"text": "not = = toml"})):
        mod = read_mod(profiled(tmp_path / name, **kwargs))
        assert mod.profile is None and mod.packages == (tmp_path / name / "Main",)


def test_paths_written_for_another_place_are_found_by_their_tail(tmp_path: Path) -> None:
    folder = put(tmp_path / "m", "Main/parts/a.dcx", "Main/natives/A.dll")
    (folder / "x.me3").write_text(
        '[[packages]]\npath = "profiles/Main"\n[[natives]]\npath = "C:/me3/profiles/Main/natives/A.dll"\n')
    mod = read_mod(folder)
    assert mod.packages == (folder / "Main",) and [d.path for d in mod.natives] == [folder / "Main/natives/A.dll"]


def test_a_profile_cannot_reach_outside_the_mod_folder(tmp_path: Path) -> None:
    put(tmp_path, "evil.dll", "secret/parts/a.dcx")
    folder = put(tmp_path / "m", "parts/a.dcx")
    outside = (tmp_path / "evil.dll").as_posix()
    (folder / "x.me3").write_text(
        '[[packages]]\npath = "../secret"\n[[packages]]\npath = "."\n[[natives]]\npath = "../evil.dll"\n'
        f'[[natives]]\npath = "{outside}"\n')
    mod = read_mod(folder)
    assert mod.packages == (folder,) and not mod.natives
    assert all(str(d.path).startswith(str(folder)) for d in mod.missing)


def test_a_circular_load_order_is_refused(tmp_path: Path) -> None:
    folder = put(tmp_path / "m", "A.dll", "B.dll")
    (folder / "x.me3").write_text(
        '[[natives]]\npath="A.dll"\nload_after=[{id="B.dll"}]\n[[natives]]\npath="B.dll"\nload_after=[{id="A.dll"}]\n')
    with pytest.raises(ModContentError, match="circles"):
        read_mod(folder)


def test_which_of_several_profiles_is_used_is_said(tmp_path: Path) -> None:
    folder = put(tmp_path / "m", "Main/parts/a.dcx")
    for name in ("b.me3", "a.me3"):
        (folder / name).write_text('[[packages]]\npath = "Main"\n')
    assert any("a.me3 is used, not b.me3" in note for note in read_mod(folder).notes)


# ----- filling in a DLL from another mod -----


def test_a_missing_dll_is_found_in_a_dll_mod(tmp_path: Path) -> None:
    ashina = read_mod(put(tmp_path / "ashina", "param/a.dcx", "natives/HoodiePatcher.ini"))
    hoodie = put(tmp_path / "hoodie", "HoodiePatcher.dll", "HoodiePatcher.ini")
    other = put(tmp_path / "other", "Other.dll")
    assert dll_sources(ashina, [ashina.folder, other, hoodie]) == {"HoodiePatcher.dll": hoodie / "HoodiePatcher.dll"}


def test_copy_dll_never_overwrites_and_stays_inside_the_mod(tmp_path: Path) -> None:
    source = put(tmp_path / "src", "A.dll", text="new") / "A.dll"
    folder = put(tmp_path / "m", "natives/A.ini", text="mine")
    assert copy_dll(source, folder / "natives" / "A.dll", folder)
    assert (folder / "natives/A.dll").read_text() == "new" and (folder / "natives/A.ini").read_text() == "mine"
    (folder / "natives/A.dll").write_text("edited")
    assert not copy_dll(source, folder / "natives" / "A.dll", folder)
    assert (folder / "natives/A.dll").read_text() == "edited"
    with pytest.raises(ModContentError, match="outside"):
        copy_dll(source, folder / ".." / "B.dll", folder)
    assert not (tmp_path / "B.dll").exists()


def test_a_failed_copy_leaves_nothing_that_looks_like_the_dll(tmp_path: Path, monkeypatch) -> None:
    source = put(tmp_path / "src", "A.dll") / "A.dll"
    folder = put(tmp_path / "m", "parts/a.dcx")

    def half(_src, dst):
        Path(dst).write_text("half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(modfiles.shutil, "copyfile", half)
    with pytest.raises(ModContentError, match="No space"):
        copy_dll(source, folder / "natives" / "A.dll", folder)
    assert list((folder / "natives").iterdir()) == []


def test_side_dlls_are_only_those_outside_the_root(tmp_path: Path) -> None:
    folder = put(tmp_path / "m", "Mod/parts/a.dcx", "Mod/natives/A.dll")
    assert not has_side_dlls(folder, folder / "Mod")
    put(folder, "B.dll")
    assert has_side_dlls(folder, folder / "Mod") and not has_side_dlls(folder, folder)
