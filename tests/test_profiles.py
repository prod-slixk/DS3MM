from __future__ import annotations

import json
from pathlib import Path

import pytest

from ds3modmanager.core import profiles as profiles_mod
from ds3modmanager.core.config import AppPaths, Settings, load_settings
from ds3modmanager.core.profiles import Profile, ProfileError, ProfileStore


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def store(paths: AppPaths, settings: Settings) -> ProfileStore:
    return ProfileStore(paths, settings)


def make(name: str = "Convergence", **kw) -> Profile:
    kw.setdefault("mod_folders", [r"C:\Mods\Convergence", "D:/Mods/Extra"])
    return Profile(name=name, **kw)


# ---------- create / get round trip ----------

def test_profile_defaults() -> None:
    p = Profile(name="x")
    assert p.mod_folders == [] and p.offline is True and p.save_slot is None and p.notes == ""


def test_create_then_get_round_trips_every_field(store: ProfileStore) -> None:
    original = make(offline=False, save_slot="modded", notes="boss rush")
    store.create(original)
    loaded = store.get("Convergence")
    assert loaded == original
    assert loaded is not original


def test_profile_is_stored_as_json_file_per_profile(store: ProfileStore, paths: AppPaths) -> None:
    store.create(make("Alpha"))
    data = json.loads((paths.profiles_dir / "Alpha.json").read_text(encoding="utf-8"))
    assert data == {
        "name": "Alpha",
        "mod_folders": [r"C:\Mods\Convergence", "D:/Mods/Extra"],
        "offline": True,
        "save_slot": None,
        "notes": "",
        "loader": "me3",
    }


def test_mod_folder_order_is_preserved(store: ProfileStore) -> None:
    store.create(make("o", mod_folders=["C:/c", "C:/a", "C:/b"]))
    assert store.get("o").mod_folders == ["C:/c", "C:/a", "C:/b"]


def test_get_missing_profile_raises(store: ProfileStore) -> None:
    with pytest.raises(ProfileError, match="does not exist"):
        store.get("nope")


# ---------- validation ----------

@pytest.mark.parametrize("name", ["", "../x", "a/b", "a\\b", "CON", ".hidden", "bad:name", "x" * 80])
def test_invalid_profile_names_rejected(store: ProfileStore, paths: AppPaths, name: str) -> None:
    with pytest.raises(ProfileError, match="profile name"):
        store.create(Profile(name=name))
    assert not paths.profiles_dir.exists() or list(paths.profiles_dir.iterdir()) == []


def test_create_duplicate_name_is_rejected_case_insensitively(store: ProfileStore) -> None:
    store.create(make("Alpha"))
    with pytest.raises(ProfileError, match="already exists"):
        store.create(make("alpha"))


@pytest.mark.parametrize("folder", ["relative/mod", "mod", "", "  "])
def test_relative_or_empty_mod_folders_rejected(store: ProfileStore, folder: str) -> None:
    with pytest.raises(ProfileError, match="absolute"):
        store.create(make("p", mod_folders=[folder]))


def test_save_slot_name_must_be_valid_when_given(store: ProfileStore) -> None:
    with pytest.raises(ProfileError, match="slot name"):
        store.create(make("p", save_slot="../evil"))


def test_missing_folders_lists_the_ones_not_on_disk(tmp_path: Path) -> None:
    here = tmp_path / "here"
    here.mkdir()
    p = Profile(name="p", mod_folders=[str(here), str(tmp_path / "gone")])
    assert p.missing_folders() == [str(tmp_path / "gone")]


# ---------- list ----------

def test_list_is_empty_when_directory_missing(store: ProfileStore) -> None:
    assert store.list_profiles() == []


def test_list_is_sorted_case_insensitively(store: ProfileStore) -> None:
    for n in ("beta", "Alpha", "gamma"):
        store.create(make(n))
    assert [p.name for p in store.list_profiles()] == ["Alpha", "beta", "gamma"]


def test_corrupt_profile_file_is_skipped_but_reported_and_never_deleted(store: ProfileStore, paths: AppPaths) -> None:
    store.create(make("good"))
    bad = paths.profiles_dir / "bad.json"
    bad.write_text("{ nope")
    assert [p.name for p in store.list_profiles()] == ["good"]
    assert store.broken == [bad]
    assert bad.read_text() == "{ nope"
    with pytest.raises(ProfileError, match="unreadable"):
        store.get("bad")


def test_wrong_field_types_count_as_broken(store: ProfileStore, paths: AppPaths) -> None:
    paths.profiles_dir.mkdir(parents=True)
    (paths.profiles_dir / "weird.json").write_text(json.dumps({"mod_folders": "not-a-list"}))
    assert store.list_profiles() == []
    assert [p.name for p in store.broken] == ["weird.json"]


def test_unknown_keys_in_profile_file_are_ignored(store: ProfileStore, paths: AppPaths) -> None:
    paths.profiles_dir.mkdir(parents=True)
    (paths.profiles_dir / "fut.json").write_text(json.dumps({"mod_folders": ["C:/m"], "from_the_future": 1}))
    assert store.get("fut").mod_folders == ["C:/m"]


def test_profile_name_comes_from_file_name_not_file_contents(store: ProfileStore, paths: AppPaths) -> None:
    paths.profiles_dir.mkdir(parents=True)
    (paths.profiles_dir / "real.json").write_text(json.dumps({"name": "../../evil", "mod_folders": []}))
    assert store.get("real").name == "real"


# ---------- update / rename ----------

def test_update_changes_fields(store: ProfileStore) -> None:
    store.create(make("p"))
    store.update(make("p", offline=False, notes="changed"))
    got = store.get("p")
    assert got.offline is False and got.notes == "changed"


def test_update_missing_profile_raises(store: ProfileStore) -> None:
    with pytest.raises(ProfileError, match="does not exist"):
        store.update(make("ghost"))


def test_rename_via_update_moves_content_and_updates_active(store: ProfileStore, settings: Settings, paths: AppPaths) -> None:
    store.create(make("old"))
    store.set_active("old")
    store.update(make("new"), original_name="old")
    assert [p.name for p in store.list_profiles()] == ["new"]
    assert settings.active_profile == "new"
    assert load_settings(paths).active_profile == "new"


def test_rename_to_existing_name_is_rejected_and_changes_nothing(store: ProfileStore) -> None:
    store.create(make("a"))
    store.create(make("b", notes="keep"))
    with pytest.raises(ProfileError, match="already exists"):
        store.update(make("b"), original_name="a")
    assert {p.name for p in store.list_profiles()} == {"a", "b"}
    assert store.get("b").notes == "keep"


def test_failed_write_during_rename_keeps_the_old_profile(store: ProfileStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.create(make("old", notes="precious"))

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(profiles_mod, "atomic_write_text", boom)
    with pytest.raises(ProfileError):
        store.update(make("new"), original_name="old")
    monkeypatch.undo()
    assert store.get("old").notes == "precious"
    assert [p.name for p in store.list_profiles()] == ["old"]


# ---------- duplicate ----------

def test_duplicate_gets_a_free_default_name_and_does_not_alias(store: ProfileStore) -> None:
    store.create(make("Base", notes="n"))
    first = store.duplicate("Base")
    second = store.duplicate("Base")
    assert first.name == "Base copy" and second.name == "Base copy 2"
    assert first.notes == "n" and first.mod_folders == store.get("Base").mod_folders
    first.mod_folders.append("C:/zzz")
    assert "C:/zzz" not in store.get("Base").mod_folders


def test_duplicate_with_explicit_name(store: ProfileStore) -> None:
    store.create(make("Base"))
    assert store.duplicate("Base", "Other").name == "Other"
    with pytest.raises(ProfileError, match="already exists"):
        store.duplicate("Base", "other")


# ---------- delete ----------

def test_delete_removes_only_the_profile_file(store: ProfileStore, paths: AppPaths, tmp_path: Path) -> None:
    mod = tmp_path / "mod"
    mod.mkdir()
    (mod / "file.txt").write_text("keep")
    store.create(make("p", mod_folders=[str(mod)]))
    store.delete("p")
    assert store.list_profiles() == []
    assert (mod / "file.txt").read_text() == "keep"


def test_delete_missing_raises(store: ProfileStore) -> None:
    with pytest.raises(ProfileError, match="does not exist"):
        store.delete("nope")


def test_delete_clears_active_profile(store: ProfileStore, settings: Settings, paths: AppPaths) -> None:
    store.create(make("p"))
    store.set_active("p")
    store.delete("p")
    assert settings.active_profile is None
    assert load_settings(paths).active_profile is None


# ---------- set active ----------

def test_set_active_persists_to_settings(store: ProfileStore, settings: Settings, paths: AppPaths) -> None:
    store.create(make("p"))
    store.set_active("p")
    assert settings.active_profile == "p"
    assert load_settings(paths).active_profile == "p"


def test_set_active_unknown_profile_raises_and_keeps_old(store: ProfileStore, settings: Settings) -> None:
    store.create(make("p"))
    store.set_active("p")
    with pytest.raises(ProfileError, match="does not exist"):
        store.set_active("ghost")
    assert settings.active_profile == "p"


# ----- the mod loader -----


def test_a_profile_from_an_older_version_uses_me3(store: ProfileStore, paths: AppPaths) -> None:
    paths.profiles_dir.mkdir(parents=True)
    (paths.profiles_dir / "Old.json").write_text('{"name": "Old", "mod_folders": [], "offline": true}', encoding="utf-8")
    assert store.get("Old").loader == "me3"


def test_the_loader_is_kept_and_checked(store: ProfileStore) -> None:
    store.create(make("Backup", loader="me2"))
    assert store.get("Backup").loader == "me2" and store.duplicate("Backup").loader == "me2"
    with pytest.raises(ProfileError, match="Unknown mod loader"):
        store.create(make("Odd", loader="me9"))
