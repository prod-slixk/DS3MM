"""core.library: layout analysis on real-world-shaped archives, install, manifest, listing and stale cleanup."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ds3modmanager.core import library
from ds3modmanager.core.config import AppPaths, Settings
from ds3modmanager.core.library import (
    MANIFEST_NAME,
    InstalledMod,
    Layout,
    LibraryError,
    ModMeta,
    analyze,
    cleanup_stale,
    folder_name_for,
    install,
    list_installed,
)

NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)


def build(root: Path, files: list[str]) -> Path:
    for rel in files:
        target = root / rel
        if rel.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(rel.encode())
    return root


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def mods_dir(paths: AppPaths) -> Path:
    d = paths.default_mods_dir
    d.mkdir(parents=True)
    return d


@pytest.fixture
def staging(mods_dir: Path) -> Path:
    d = library.staging_root(mods_dir) / "job-abc"
    d.mkdir(parents=True)
    return d


CINDERS = ["parts/am_m_1000.partsbnd.dcx", "msg/engus/item_dlc2.msgbnd.dcx", "event/m30_00_00_00.emevd.dcx", "Data0.bdt"]
ASHES = ["_ashes/chr/c1000.chrbnd.dcx", "_ashes/menu/01_common.tpf.dcx", "_ashes/msg/engus/menu_dlc2.msgbnd.dcx",
         "_ashes/param/gameparam/gameparam_dlc2.parambnd.dcx", "_ashes/parts/wp_a_0200.partsbnd.dcx",
         "_ashes/sfx/frpg_sfxbnd_commoneffects.ffxbnd.dcx", "dinput8.dll", "modengine.ini", "README.txt"]


def meta(**kw) -> ModMeta:
    base = dict(mod_id=310, file_id=1116, name="Cinders", version="1.73", file_name="Cinders-310-1-73.zip", category="MAIN")
    base.update(kw)
    return ModMeta(**base)


def do_install(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings, root: str | None = None, m: ModMeta | None = None,
               layout: Layout | None = None) -> InstalledMod:
    return install(staging, layout or analyze(staging), root, mods_dir, m or meta(), paths=paths, settings=settings,
                   now=lambda: NOW)


# ---------- analyze ----------


def test_cinders_layout_is_a_loose_mod_at_the_archive_root(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", CINDERS))
    assert layout == Layout(kind="loose", roots=(".",), notes=())


def test_champions_ashes_layout_uses_the_ashes_folder_and_notes_the_me1_loader(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", ASHES))
    assert layout.kind == "loose" and layout.roots == ("_ashes",)
    assert any("dinput8.dll" in n and "modengine.ini" in n and "Mod Engine 1" in n for n in layout.notes)


def test_a_wrapper_folder_becomes_the_root(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", [f"Cinders 1.73/{f}" for f in CINDERS]))
    assert layout.roots == ("Cinders 1.73",)


def test_several_version_folders_are_all_candidates(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", ["Mod v1.0/parts/a.dcx", "Mod v2.0/parts/a.dcx", "Mod v2.0/sfx/b.ffx", "readme.txt"]))
    assert layout.kind == "loose" and layout.roots == ("Mod v1.0", "Mod v2.0")
    assert any("several" in n for n in layout.notes)


def test_roots_at_different_depths_are_independent_candidates(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", ["A/parts/a.dcx", "B/inner/msg/x.msgbnd"]))
    assert layout.roots == ("A", "B/inner")


def test_nested_roots_under_a_candidate_do_not_count(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", ["Mod/parts/a.dcx", "Mod/optional/msg/x.msgbnd", "Mod/optional/parts/b.dcx"]))
    assert layout.roots == ("Mod",)


def test_asset_folder_names_are_case_insensitive(tmp_path: Path) -> None:
    assert analyze(build(tmp_path / "s", ["Mod/PARTS/a.dcx"])).roots == ("Mod",)
    assert analyze(build(tmp_path / "t", ["DATA0.BDT"])).roots == (".",)


def test_a_file_named_like_an_asset_folder_does_not_count(tmp_path: Path) -> None:
    assert analyze(build(tmp_path / "s", ["Mod/parts", "Mod/readme.txt"])).kind == "unknown"


def test_search_stops_at_depth_four(tmp_path: Path) -> None:
    assert analyze(build(tmp_path / "s", ["a/b/c/d/parts/x.dcx"])).roots == ("a/b/c/d",)
    assert analyze(build(tmp_path / "t", ["a/b/c/d/e/parts/x.dcx"])).kind == "unknown"


def test_macosx_resource_folders_are_ignored(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", ["Mod/parts/a.dcx", "__MACOSX/Mod/parts/._a.dcx", "__MACOSX/parts/._b"]))
    assert layout.roots == ("Mod",)


@pytest.mark.parametrize(
    "files",
    [
        ["SeamlessCoop/ds3sc.dll", "SeamlessCoop/ds3sc_settings.ini", "launch_ds3_seamlesscoop.exe"],
        ["HonestMerchant.dll"],
        ["xinput1_3.dll", "BlueSentinel.txt"],
        ["ModEngine-0.1.16/dinput8.dll", "ModEngine-0.1.16/modengine.ini"],
    ],
)
def test_dll_only_mods(tmp_path: Path, files: list[str]) -> None:
    layout = analyze(build(tmp_path / "s", files))
    assert layout.kind == "dll" and layout.roots == ()
    assert layout.notes and "DLL" in layout.notes[0]


def test_unknown_layout(tmp_path: Path) -> None:
    layout = analyze(build(tmp_path / "s", ["readme.txt", "images/shot.png"]))
    assert layout.kind == "unknown" and layout.roots == () and layout.notes


# ---------- folder names ----------


@pytest.mark.parametrize(
    "m,expected",
    [
        (meta(), "Cinders 1.73 (310-1116)"),
        (meta(name='A<b>:c"d/e\\f|g?h*', version="1.0"), "A_b__c_d_e_f_g_h_ 1.0 (310-1116)"),
        (meta(name="CON", version=""), "_CON (310-1116)"),  # over-cautious but harmless
        (meta(name="", version=""), "Mod 310 (310-1116)"),
        (meta(name="Trailing...", version="v2. "), "Trailing... v2 (310-1116)"),
        (meta(name="Tab\tand\nnewline", version="1"), "Tab and newline 1 (310-1116)"),
    ],
)
def test_folder_names_are_windows_safe(m: ModMeta, expected: str) -> None:
    assert folder_name_for(m) == expected


def test_reserved_name_alone_is_prefixed() -> None:
    assert library.sanitize_component("CON") == "_CON"
    assert library.sanitize_component("nul.txt") == "_nul.txt"


def test_long_names_keep_the_id_suffix_and_stay_within_100_chars() -> None:
    name = folder_name_for(meta(name="x" * 300, version="9" * 50))
    assert len(name) <= 100 and name.endswith(" (310-1116)")


# ---------- install ----------


def test_install_cinders_moves_files_and_writes_the_manifest(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    build(staging, CINDERS)
    mod = do_install(staging, mods_dir, paths, settings)
    target = mods_dir / "Cinders 1.73 (310-1116)"
    assert mod.path == target
    assert sorted(p.name for p in target.iterdir()) == ["Data0.bdt", MANIFEST_NAME, "event", "msg", "parts"]
    manifest = json.loads((target / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest == {
        "format": 1, "mod_id": 310, "file_id": 1116, "name": "Cinders", "version": "1.73",
        "file_name": "Cinders-310-1-73.zip", "kind": "loose", "installed_at": "2026-12-18T12:00:00+00:00", "root": ".",
        "source_url": "https://www.nexusmods.com/darksouls3/mods/310", "needs_review": False, "notes": [],
    }
    assert list_installed(mods_dir) == [mod]


def test_install_ashes_moves_only_the_root_and_skips_the_me1_loader(staging: Path, mods_dir: Path, paths: AppPaths,
                                                                    settings: Settings) -> None:
    build(staging, ASHES)
    mod = do_install(staging, mods_dir, paths, settings, m=meta(mod_id=1895, file_id=9, name="Champion's Ashes", version="1.0"))
    assert mod.root == "_ashes"
    assert sorted(p.name for p in mod.path.iterdir()) == ["chr", MANIFEST_NAME, "menu", "msg", "param", "parts", "sfx"]
    assert (staging / "dinput8.dll").exists()  # left behind in staging, never installed
    assert any("Mod Engine 1" in n for n in mod.notes)


def test_loader_files_inside_a_root_level_mod_are_not_installed(staging: Path, mods_dir: Path, paths: AppPaths,
                                                               settings: Settings) -> None:
    build(staging, ["parts/a.dcx", "dinput8.dll", "modengine.ini"])
    mod = do_install(staging, mods_dir, paths, settings)
    assert sorted(p.name for p in mod.path.iterdir()) == [MANIFEST_NAME, "parts"]


def test_multi_root_install_needs_a_valid_choice(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    build(staging, ["v1/parts/a.dcx", "v2/parts/b.dcx"])
    layout = analyze(staging)
    with pytest.raises(LibraryError, match="Choose"):
        do_install(staging, mods_dir, paths, settings, root=None, layout=layout)
    with pytest.raises(LibraryError, match="Choose"):
        do_install(staging, mods_dir, paths, settings, root="../v1", layout=layout)
    mod = do_install(staging, mods_dir, paths, settings, root="v2", layout=layout)
    assert sorted(p.name for p in (mod.path / "parts").iterdir()) == ["b.dcx"]
    assert mod.root == "v2"


def test_dll_mod_installs_everything_flagged_for_review(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    build(staging, ["SeamlessCoop/ds3sc.dll", "launch_ds3_seamlesscoop.exe"])
    mod = do_install(staging, mods_dir, paths, settings, m=meta(mod_id=1895, file_id=1, name="Seamless Co-op", version="1.6"))
    assert mod.kind == "dll" and mod.needs_review and mod.root == "."
    assert sorted(p.name for p in mod.path.iterdir()) == sorted([MANIFEST_NAME, "SeamlessCoop", "launch_ds3_seamlesscoop.exe"])
    assert list(staging.iterdir()) == []


def test_same_mod_file_twice_is_refused(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    build(staging, CINDERS)
    first = do_install(staging, mods_dir, paths, settings)
    second = library.staging_root(mods_dir) / "job-2"
    build(second, CINDERS)
    with pytest.raises(LibraryError, match="already installed") as info:
        do_install(second, mods_dir, paths, settings, m=meta(name="Renamed upstream"))
    assert first.path.name in str(info.value)
    assert sorted(p.name for p in second.iterdir()) == ["Data0.bdt", "event", "msg", "parts"]  # nothing moved


def test_existing_folder_with_the_target_name_is_never_overwritten(staging: Path, mods_dir: Path, paths: AppPaths,
                                                                   settings: Settings) -> None:
    mine = mods_dir / "Cinders 1.73 (310-1116)"
    mine.mkdir()
    (mine / "my notes.txt").write_text("mine")
    build(staging, CINDERS)
    with pytest.raises(LibraryError, match="already exists"):
        do_install(staging, mods_dir, paths, settings)
    assert [p.name for p in mine.iterdir()] == ["my notes.txt"]
    assert (staging / "Data0.bdt").exists()


def test_mods_dir_is_revalidated_before_writing(paths: AppPaths, settings: Settings) -> None:
    bad_mods = paths.ds3_save_root / "mods"  # inside the Dark Souls III save folder
    staging = library.staging_root(bad_mods) / "job-1"
    build(staging, CINDERS)
    with pytest.raises(LibraryError, match="not usable"):
        do_install(staging, bad_mods, paths, settings)
    assert sorted(p.name for p in bad_mods.iterdir()) == [".ds3mm"]


def test_staging_outside_the_mods_dir_is_refused(tmp_path: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    elsewhere = build(tmp_path / "elsewhere", CINDERS)
    with pytest.raises(LibraryError, match="not inside"):
        do_install(elsewhere, mods_dir, paths, settings)
    assert (elsewhere / "Data0.bdt").exists()


def test_an_archive_carrying_its_own_manifest_is_refused(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    build(staging, ["parts/a.dcx", MANIFEST_NAME])
    with pytest.raises(LibraryError, match=MANIFEST_NAME):
        do_install(staging, mods_dir, paths, settings)


def test_failed_final_rename_rolls_back(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings, monkeypatch) -> None:
    build(staging, CINDERS)

    def boom(src, dst):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(library.os, "rename", boom)
    with pytest.raises(LibraryError, match="Access is denied"):
        do_install(staging, mods_dir, paths, settings)
    assert sorted(p.name for p in staging.iterdir()) == ["Data0.bdt", "event", "msg", "parts"]
    assert not (staging.parent / "job-abc.install").exists()
    assert list_installed(mods_dir) == []


# ---------- listing ----------


def test_list_installed_ignores_folders_without_a_valid_manifest(staging: Path, mods_dir: Path, paths: AppPaths,
                                                                 settings: Settings) -> None:
    build(staging, CINDERS)
    good = do_install(staging, mods_dir, paths, settings)
    (mods_dir / "hand made mod" / "parts").mkdir(parents=True)
    broken = mods_dir / "broken"
    broken.mkdir()
    (broken / MANIFEST_NAME).write_text("{not json")
    wrong = mods_dir / "wrong"
    wrong.mkdir()
    (wrong / MANIFEST_NAME).write_text(json.dumps({"format": 1, "mod_id": -1, "file_id": 2, "kind": "loose"}))
    huge = mods_dir / "huge"
    huge.mkdir()
    (huge / MANIFEST_NAME).write_text(" " * (library.MAX_MANIFEST_BYTES + 1))
    assert list_installed(mods_dir) == [good]
    assert list_installed(mods_dir / "missing") == []


# ---------- cleanup ----------


def test_cleanup_stale_removes_only_our_work_leftovers(mods_dir: Path, staging: Path, tmp_path: Path, paths: AppPaths,
                                                      settings: Settings) -> None:
    build(staging, ["parts/a.dcx"])
    (library.staging_root(mods_dir) / "job-old.install").mkdir()
    downloads = library.downloads_dir(mods_dir)
    downloads.mkdir(parents=True)
    (downloads / "Cinders.zip.part").write_bytes(b"half")
    (downloads / "Kept after failure.zip").write_bytes(b"whole")
    installers = library.installers_dir(mods_dir)
    installers.mkdir(parents=True)
    (installers / "setup.exe").write_bytes(b"MZ")
    other = library.staging_root(mods_dir) / "job-2"
    build(other, CINDERS)
    installed = do_install(other, mods_dir, paths, settings)
    assert cleanup_stale(mods_dir) == 4  # job-abc, job-old.install, job-2 (emptied), the .part file
    assert list(library.staging_root(mods_dir).iterdir()) == []
    assert sorted(p.name for p in downloads.iterdir()) == ["Kept after failure.zip"]
    assert (installers / "setup.exe").exists()
    assert list_installed(mods_dir) == [installed]


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_cleanup_never_follows_a_junction_out_of_staging(mods_dir: Path, staging: Path, tmp_path: Path) -> None:
    import _winapi

    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.txt").write_text("keep")
    _winapi.CreateJunction(str(victim), str(staging / "escape"))
    assert cleanup_stale(mods_dir) == 1
    assert (victim / "precious.txt").read_text() == "keep"
    assert not staging.exists()


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_cleanup_does_nothing_if_the_work_dir_is_a_junction(mods_dir: Path, tmp_path: Path) -> None:
    import _winapi

    victim = tmp_path / "victim"
    (victim / "staging" / "important").mkdir(parents=True)
    (victim / "downloads").mkdir()
    (victim / "downloads" / "x.part").write_text("keep")
    _winapi.CreateJunction(str(victim), str(library.work_dir(mods_dir)))
    assert cleanup_stale(mods_dir) == 0
    assert (victim / "staging" / "important").is_dir()
    assert (victim / "downloads" / "x.part").exists()


def test_cleanup_with_nothing_there(tmp_path: Path) -> None:
    assert cleanup_stale(tmp_path / "nothing") == 0


# ----- mods that need more than their root (me3) -----


def lay(root: Path, *files: str) -> Path:
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root


def test_a_mod_with_an_me3_profile_is_installed_complete(staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    """The Blades of Ashina: the profile sits beside the mod folder and used to be lost."""
    lay(staging, "BladesOfAshina/param/a.dcx", "BladesOfAshina/natives/HoodiePatcher.ini")
    (staging / "BladesOfAshina.me3").write_text(
        '[[packages]]\npath = "BladesOfAshina"\n[[natives]]\npath = "BladesOfAshina/natives/HoodiePatcher.dll"\n')
    layout = analyze(staging)
    assert layout.kind == "loose" and layout.roots == (".",) and layout.whole
    mod = install(staging, layout, None, mods_dir, ModMeta(572, 8525, "Ashina"), paths=paths, settings=settings)
    assert (mod.path / "BladesOfAshina.me3").is_file()
    contents = library.modfiles.read_mod(mod.path)
    assert contents.packages == (mod.path / "BladesOfAshina",)
    assert [d.path for d in contents.missing] == [mod.path / "BladesOfAshina" / "natives" / "HoodiePatcher.dll"]


def test_dlls_beside_the_root_are_kept_and_the_other_versions_are_not(
        staging: Path, mods_dir: Path, paths: AppPaths, settings: Settings) -> None:
    lay(staging, "Pack/Easy/parts/a.dcx", "Pack/Hard/parts/a.dcx", "Pack/Helper.dll", "dinput8.dll")
    layout = analyze(staging)
    assert layout.roots == ("Pack/Easy", "Pack/Hard") and layout.whole
    mod = install(staging, layout, "Pack/Hard", mods_dir, ModMeta(1, 2, "Pack"), paths=paths, settings=settings)
    assert sorted(p.name for p in (mod.path / "Pack").iterdir()) == ["Hard", "Helper.dll"]
    assert not (mod.path / "dinput8.dll").exists() and mod.root == "Pack/Hard"
    contents = library.modfiles.read_mod(mod.path)
    assert contents.packages == (mod.path / "Pack" / "Hard",) and [d.name for d in contents.natives] == ["Helper.dll"]


def test_a_mod_that_bundles_mod_engine_2_is_still_unwrapped(staging: Path) -> None:
    lay(staging, "mod/parts/a.dcx", "modengine2/bin/modengine2.dll", "modengine2/bin/lua.dll", "modengine2_launcher.exe")
    assert analyze(staging).roots == ("mod",) and not analyze(staging).whole


def test_a_save_file_download_is_named_as_one(staging: Path) -> None:
    layout = analyze(lay(staging, "DS30000.sl2"))
    assert layout.kind == "unknown" and layout.notes == (library.SAVE_FILE_NOTE,)
