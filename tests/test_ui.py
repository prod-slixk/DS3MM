"""Headless UI tests (QT_QPA_PLATFORM=offscreen). Real core objects over temp dirs and fake .sl2 bytes.

Dialogs and the process launcher are replaced by recorders, so no window opens and nothing starts.
The point of these tests is the safety behaviour of the UI: nothing destructive happens without a
confirmation, and a failed save switch never leads to a game launch.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from ds3modmanager.context import AppContext  # noqa: E402
from ds3modmanager.core import saves as saves_core  # noqa: E402
from ds3modmanager.core.config import AppPaths, load_settings, save_settings  # noqa: E402
from ds3modmanager.core.modengine import SAVE_RULE_MESSAGE  # noqa: E402
from ds3modmanager.core.profiles import Profile, ProfileStore  # noqa: E402
from ds3modmanager.core.saves import SaveManager  # noqa: E402
from ds3modmanager.ui import dialogs, profiles_tab  # noqa: E402
from ds3modmanager.ui.main_window import BANNER_TEXT, MainWindow  # noqa: E402
from ds3modmanager.ui.profiles_tab import ProfilesTab  # noqa: E402
from ds3modmanager.ui.saves_tab import SavesTab  # noqa: E402
from ds3modmanager.ui.settings_tab import SettingsTab  # noqa: E402

STEAM = "01100001025e4c01"  # DS3 names the folder after the SteamID64 in hexadecimal (made-up account)
V0 = b"VANILLA-CHARACTER-LV10|" * 400
V1 = b"VANILLA-CHARACTER-LV35|" * 410  # vanilla after some play
M0 = b"MODDED-CHARACTER-LV80|" * 390


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@dataclass
class Env:
    ctx: AppContext
    live: Path
    launcher: Path
    mod_dir: Path
    running: dict = field(default_factory=lambda: {"v": False})
    confirms: list = field(default_factory=list)  # message of every confirm() call
    errors: list = field(default_factory=list)  # (title, text) of every show_error() call
    started: list = field(default_factory=list)  # every LaunchPlan passed to start()
    answer: dict = field(default_factory=lambda: {"v": True})  # what confirm() returns

    def seed(self) -> None:
        """First-run setup: live save V0 copied into 'vanilla' and 'modded'; live slot = vanilla."""
        self.ctx.saves.seed_slots()

    def set_slot_bytes(self, slot: str, data: bytes) -> None:
        self.ctx.saves.slot_file(slot).write_bytes(data)

    def backup_bytes(self) -> list[bytes]:
        return [b.path.read_bytes() for b in self.ctx.saves.list_backups()]


@pytest.fixture
def env(qapp, paths: AppPaths, tmp_path: Path, monkeypatch) -> Env:
    live_dir = paths.ds3_save_root / STEAM
    live_dir.mkdir(parents=True)
    live = live_dir / "DS30000.sl2"
    live.write_bytes(V0)

    launcher = tmp_path / "me3" / "me3.exe"
    launcher.parent.mkdir()
    for name in ("me3.exe", "me3-launcher.exe", "me3_mod_host.dll"):
        (launcher.parent / name).write_bytes(b"MZ")
    mod_dir = tmp_path / "mods" / "ModA"
    mod_dir.mkdir(parents=True)

    settings = load_settings(paths)
    settings.me3_path = str(launcher)
    holder: dict = {}
    saves = SaveManager(paths, settings, is_game_running=lambda: holder["env"].running["v"])
    ctx = AppContext(paths=paths, settings=settings, saves=saves, profiles=ProfileStore(paths, settings))
    e = Env(ctx=ctx, live=live, launcher=launcher, mod_dir=mod_dir)
    holder["env"] = e

    def fake_confirm(_parent, _title, text):
        e.confirms.append(text)
        return e.answer["v"]

    monkeypatch.setattr(dialogs, "confirm", fake_confirm)
    monkeypatch.setattr(dialogs, "show_error", lambda _p, title, text: e.errors.append((title, text)))
    monkeypatch.setattr(dialogs, "show_info", lambda *_a: None)
    monkeypatch.setattr(profiles_tab, "start", lambda plan: e.started.append(plan))
    return e


def select_slot(tab: SavesTab, name: str) -> None:
    for row in range(tab.slots_list.count()):
        if tab.slots_list.item(row).data(0x0100) == name:  # Qt.UserRole
            tab.slots_list.setCurrentRow(row)
            return
    raise AssertionError(f"slot {name!r} not listed")


def select_profile(tab: ProfilesTab, name: str) -> None:
    for row in range(tab.list.count()):
        if tab.list.item(row).data(0x0100) == name:
            tab.list.setCurrentRow(row)
            return
    raise AssertionError(f"profile {name!r} not listed")


# ----- main window -----


def test_offline_banner_is_visible_on_every_tab(env: Env) -> None:
    win = MainWindow(env.ctx)
    assert win.banner.text() == BANNER_TEXT
    for index in range(win.tabs.count()):
        win.tabs.setCurrentIndex(index)
        assert not win.banner.isHidden()


def test_tab_status_messages_reach_the_status_bar(env: Env) -> None:
    win = MainWindow(env.ctx)
    win.saves_tab.status.emit("hello")
    assert win.statusBar().currentMessage() == "hello"


def test_app_entry_point_is_importable() -> None:
    from ds3modmanager import app

    assert callable(app.main)


# ----- saves tab -----


def test_setup_button_is_shown_until_slots_exist_then_hidden(env: Env) -> None:
    tab = SavesTab(env.ctx)
    assert not tab.setup_btn.isHidden()
    tab.setup_btn.click()
    assert env.ctx.saves.list_slots()[:2] == ["vanilla", "modded"]
    assert tab.setup_btn.isHidden()
    assert env.live.read_bytes() == V0  # setting up never changes the live save


def test_setup_declined_creates_nothing(env: Env) -> None:
    env.answer["v"] = False
    tab = SavesTab(env.ctx)
    tab.setup_btn.click()
    assert env.ctx.saves.list_slots() == []
    assert env.ctx.saves.list_backups() == []


def test_switch_declined_changes_nothing(env: Env) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)
    backups_before = len(env.ctx.saves.list_backups())
    env.answer["v"] = False
    tab = SavesTab(env.ctx)
    select_slot(tab, "modded")
    tab.switch_btn.click()
    assert len(env.confirms) == 1
    assert env.live.read_bytes() == V1
    assert env.ctx.saves.current_slot == "vanilla"
    assert len(env.ctx.saves.list_backups()) == backups_before


def test_switch_confirmation_names_source_target_and_backup(env: Env) -> None:
    env.seed()
    env.live.write_bytes(V1)
    env.answer["v"] = False
    tab = SavesTab(env.ctx)
    select_slot(tab, "modded")
    tab.switch_btn.click()
    text = env.confirms[0].lower()
    assert "vanilla" in text and "modded" in text and "backup" in text


def test_switch_confirmed_swaps_saves_back_play_and_keeps_a_backup(env: Env) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)  # in-progress vanilla play, not yet stored in its slot
    tab = SavesTab(env.ctx)
    select_slot(tab, "modded")
    tab.switch_btn.click()
    assert env.live.read_bytes() == M0
    assert env.ctx.saves.current_slot == "modded"
    assert env.ctx.saves.slot_file("vanilla").read_bytes() == V1
    assert V1 in env.backup_bytes()
    assert "modded" in tab.slot_label.text()


def test_switch_failure_is_reported_and_live_save_is_untouched(env: Env) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)
    env.running["v"] = True  # Dark Souls III is running
    tab = SavesTab(env.ctx)
    select_slot(tab, "modded")
    tab.switch_btn.click()
    assert len(env.errors) == 1
    assert env.live.read_bytes() == V1
    assert env.ctx.saves.current_slot == "vanilla"


def test_restore_declined_leaves_live_save_alone(env: Env) -> None:
    env.live.write_bytes(V1)
    tab = SavesTab(env.ctx)
    tab.backup_btn.click()
    env.live.write_bytes(M0)
    env.answer["v"] = False
    row = next(r for r in range(tab.backups_list.count()) if Path(tab.backups_list.item(r).data(0x0100)).read_bytes() == V1)
    tab.backups_list.setCurrentRow(row)
    tab.restore_btn.click()
    assert len(env.confirms) == 1
    assert env.live.read_bytes() == M0


def test_restore_confirmed_replaces_live_save_and_snapshots_it_first(env: Env) -> None:
    env.live.write_bytes(V1)
    tab = SavesTab(env.ctx)
    tab.backup_btn.click()
    env.live.write_bytes(M0)
    row = next(r for r in range(tab.backups_list.count()) if Path(tab.backups_list.item(r).data(0x0100)).read_bytes() == V1)
    tab.backups_list.setCurrentRow(row)
    tab.restore_btn.click()
    assert env.live.read_bytes() == V1
    assert M0 in env.backup_bytes()  # what was live before the restore is still recoverable


def test_backup_now_adds_a_backup_without_confirmation(env: Env) -> None:
    tab = SavesTab(env.ctx)
    tab.backup_btn.click()
    assert env.confirms == []
    assert V0 in env.backup_bytes()
    assert tab.backups_list.count() == 1


# ----- profiles tab -----


def make_profile(env: Env, **overrides) -> Profile:
    fields = dict(name="Modded", mod_folders=[str(env.mod_dir)], offline=True, save_slot="modded")
    fields.update(overrides)
    profile = Profile(**fields)
    env.ctx.profiles.create(profile)
    return profile


def test_launch_confirmed_swaps_save_then_starts_me3(env: Env) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)
    make_profile(env)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.launch_btn.click()
    text = env.confirms[0]
    assert "vanilla" in text and "modded" in text
    assert env.live.read_bytes() == M0
    assert len(env.started) == 1
    assert env.started[0].command[0] == str(env.launcher)


def test_launch_declined_does_nothing(env: Env) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)
    make_profile(env)
    env.answer["v"] = False
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.launch_btn.click()
    assert env.started == []
    assert env.live.read_bytes() == V1
    assert env.ctx.saves.current_slot == "vanilla"


def test_launch_does_not_start_the_game_when_the_save_switch_fails(env: Env) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)
    make_profile(env)
    env.running["v"] = True
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.launch_btn.click()
    assert env.started == []
    assert env.live.read_bytes() == V1
    assert len(env.errors) == 1
    assert "not started" in env.errors[0][1].lower()


def test_launch_without_a_save_slot_leaves_saves_alone(env: Env) -> None:
    make_profile(env, save_slot=None, mod_folders=[])  # the save rule only lets a profile WITHOUT mods skip the slot
    env.live.write_bytes(V1)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.launch_btn.click()
    assert len(env.started) == 1
    assert env.live.read_bytes() == V1
    assert env.ctx.saves.list_backups() == []
    assert "switched" not in env.confirms[0].lower()


def test_launch_skips_the_switch_when_the_slot_is_already_live(env: Env) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.ctx.settings.live_slot = "modded"
    save_settings(env.ctx.paths, env.ctx.settings)  # the real app always records it on disk
    env.live.write_bytes(V1)  # differs from the modded slot: a needless swap would overwrite it
    make_profile(env)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.launch_btn.click()
    assert len(env.started) == 1
    assert env.live.read_bytes() == V1
    assert "switched" not in env.confirms[0].lower()


def test_launch_is_refused_before_any_confirmation_when_the_launcher_is_not_set(env: Env) -> None:
    env.seed()
    env.live.write_bytes(V1)
    make_profile(env)
    env.ctx.settings.me3_path = None
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    assert not tab.launch_btn.isEnabled() and tab.state_label.text() == "Set me3 in Settings first"
    tab.launch()  # refused even when called directly
    assert env.confirms == []
    assert env.started == []
    assert env.live.read_bytes() == V1
    assert len(env.errors) == 1


def test_launch_warns_about_online_profiles_with_mods(env: Env) -> None:
    env.seed()
    make_profile(env, offline=False)  # a modded profile needs a non-vanilla slot (save rule)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.launch_btn.click()
    assert "soft-ban" in env.confirms[0]


@pytest.mark.parametrize("slot", [None, "vanilla", "Vanilla"])
def test_launch_of_a_modded_profile_without_a_modded_slot_is_refused_before_anything_happens(env: Env, slot) -> None:
    env.seed()
    env.live.write_bytes(V1)
    make_profile(env, save_slot=slot)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    assert not tab.launch_btn.isEnabled() and tab.state_label.text() == "Pick a modded save slot first"
    tab.launch()  # refused even when called directly
    assert env.confirms == []
    assert env.started == []
    assert env.live.read_bytes() == V1
    assert env.errors == [("Cannot launch", SAVE_RULE_MESSAGE)]
    assert not (env.ctx.paths.data_dir / "generated").exists()


@pytest.mark.parametrize("slot", [None, "vanilla", "Vanilla"])
def test_selecting_a_modded_profile_without_a_modded_slot_shows_the_save_rule(env: Env, slot) -> None:
    make_profile(env, save_slot=slot)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    assert not tab.rule_label.isHidden()
    assert tab.rule_label.text() == f"⚠ {SAVE_RULE_MESSAGE}"
    assert tab.rule_label.textFormat().name == "PlainText"


def test_the_save_rule_warning_goes_away_for_profiles_that_follow_it(env: Env) -> None:
    make_profile(env, name="Bad", save_slot=None)
    make_profile(env, name="Good", save_slot="modded")
    make_profile(env, name="NoMods", save_slot=None, mod_folders=[])
    tab = ProfilesTab(env.ctx)
    for name, hidden in [("Bad", False), ("Good", True), ("Bad", False), ("NoMods", True), ("Bad", False)]:
        select_profile(tab, name)
        assert tab.rule_label.isHidden() is hidden and bool(tab.rule_label.text()) is not hidden
    for name in ("Bad", "Good", "NoMods"):
        env.ctx.profiles.delete(name)
    tab.refresh()
    assert tab.list.count() == 0 and tab.rule_label.isHidden()


def test_list_marks_active_profile_and_missing_folders(env: Env, tmp_path: Path) -> None:
    make_profile(env, name="Good", save_slot=None)
    make_profile(env, name="Broken", save_slot=None, mod_folders=[str(tmp_path / "gone")])
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Good")
    tab.active_btn.click()
    labels = {tab.list.item(r).data(0x0100): tab.list.item(r).text() for r in range(tab.list.count())}
    assert "active" in labels["Good"]
    assert "missing" in labels["Broken"]
    assert env.ctx.settings.active_profile == "Good"


def test_delete_declined_keeps_profile_and_confirmed_removes_it(env: Env) -> None:
    make_profile(env, save_slot=None)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    env.answer["v"] = False
    tab.del_btn.click()
    assert [p.name for p in env.ctx.profiles.list_profiles()] == ["Modded"]
    env.answer["v"] = True
    tab.del_btn.click()
    assert env.ctx.profiles.list_profiles() == []
    assert tab.list.count() == 0


def test_duplicate_button_creates_a_copy(env: Env) -> None:
    make_profile(env, save_slot=None)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.dup_btn.click()
    assert [p.name for p in env.ctx.profiles.list_profiles()] == ["Modded", "Modded copy"]


def test_buttons_are_disabled_without_a_selection(env: Env) -> None:
    tab = ProfilesTab(env.ctx)
    for b in (tab.edit_btn, tab.dup_btn, tab.del_btn, tab.active_btn, tab.launch_btn):
        assert not b.isEnabled()


# ----- settings tab -----


def test_invalid_steamid_is_rejected_and_not_saved(env: Env, paths: AppPaths) -> None:
    tab = SettingsTab(env.ctx)
    tab.steam_edit.setText("12abc")
    tab.game_edit.setText("/some/game")
    tab.save()
    assert len(env.errors) == 1
    assert load_settings(paths).steam_id is None
    assert load_settings(paths).game_path is None


def test_valid_settings_are_persisted_to_disk(env: Env, paths: AppPaths, tmp_path: Path) -> None:
    tab = SettingsTab(env.ctx)
    tab.game_edit.setText(str(tmp_path / "Game"))
    tab.backup_edit.setText(str(tmp_path / "bk"))
    tab.steam_edit.setText(STEAM)
    tab.save()
    assert env.errors == []
    stored = load_settings(paths)
    assert stored.game_path == str(tmp_path / "Game")
    assert stored.backup_dir == str(tmp_path / "bk")
    assert stored.steam_id == STEAM
    assert stored.me3_path == str(env.launcher)  # untouched fields survive the round trip


# ----- context wiring -----


def _fake_steam_with_game(tmp_path: Path) -> tuple[Path, Path]:
    steam = tmp_path / "Steam"
    game = steam / "steamapps" / "common" / "DARK SOULS III" / "Game"
    game.mkdir(parents=True)
    return steam, game


def test_load_context_autodetects_and_persists_the_game_path_on_first_run(paths: AppPaths, tmp_path: Path) -> None:
    from ds3modmanager.context import load_context

    steam, game = _fake_steam_with_game(tmp_path)
    ctx = load_context(paths, steam_roots=[steam])
    assert ctx.settings.game_path == str(game)
    assert load_settings(paths).game_path == str(game)


def test_load_context_never_overrides_a_game_path_the_user_set(paths: AppPaths, tmp_path: Path) -> None:
    from ds3modmanager.context import load_context
    from ds3modmanager.core.config import save_settings

    steam, _game = _fake_steam_with_game(tmp_path)
    settings = load_settings(paths)
    settings.game_path = str(tmp_path / "my own copy")
    save_settings(paths, settings)
    ctx = load_context(paths, steam_roots=[steam])
    assert ctx.settings.game_path == str(tmp_path / "my own copy")


def test_load_context_shares_one_settings_object_with_the_managers(paths: AppPaths) -> None:
    from ds3modmanager.context import load_context

    ctx = load_context(paths, steam_roots=[])
    assert ctx.saves.settings is ctx.settings
    assert ctx.profiles.settings is ctx.settings


# ----- review fixes: stale state, honest error titles, single instance, backup folder -----


def _fail_settings_writes_from(mp, nth: int) -> None:
    real = saves_core.save_settings
    calls = {"n": 0}

    def fake(paths, settings):
        calls["n"] += 1
        if calls["n"] >= nth:
            raise OSError("settings disk error")
        return real(paths, settings)

    mp.setattr(saves_core, "save_settings", fake)


def test_switch_confirmation_uses_the_live_slot_recorded_on_disk(env: Env) -> None:
    env.seed()  # this window believes the live save is vanilla
    tab = SavesTab(env.ctx)
    other = load_settings(env.ctx.paths)  # another window switched to modded meanwhile
    other.live_slot = "modded"
    save_settings(env.ctx.paths, other)
    env.answer["v"] = False
    select_slot(tab, "vanilla")
    tab.switch_btn.click()
    assert "from: modded" in env.confirms[0]


def test_switch_record_failure_is_not_reported_as_untouched(env: Env, monkeypatch) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)
    tab = SavesTab(env.ctx)
    select_slot(tab, "modded")
    _fail_settings_writes_from(monkeypatch, 2)
    tab.switch_btn.click()
    assert len(env.errors) == 1
    title = env.errors[0][0].lower()
    assert "untouched" not in title and "not recorded" in title
    assert env.live.read_bytes() == M0  # the save really was switched


def test_launch_record_failure_says_the_save_was_switched_and_does_not_start_the_game(env: Env, monkeypatch) -> None:
    env.seed()
    env.set_slot_bytes("modded", M0)
    env.live.write_bytes(V1)
    make_profile(env)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    _fail_settings_writes_from(monkeypatch, 2)
    tab.launch_btn.click()
    assert env.started == []
    assert len(env.errors) == 1
    title = env.errors[0][0].lower()
    assert "switched" in title and "not recorded" in title


def test_single_instance_lock_blocks_a_second_instance_until_released(env: Env) -> None:
    from ds3modmanager.app import acquire_single_instance

    first = acquire_single_instance(env.ctx.paths)
    assert first is not None
    assert acquire_single_instance(env.ctx.paths) is None
    first.unlock()
    again = acquire_single_instance(env.ctx.paths)
    assert again is not None
    again.unlock()


def test_settings_tab_rejects_a_backup_folder_that_overlaps_the_slots_or_is_relative(env: Env, paths: AppPaths) -> None:
    tab = SettingsTab(env.ctx)
    tab.backup_edit.setText(str(paths.slots_dir / "vanilla"))
    tab.save()
    tab.backup_edit.setText("backups")
    tab.save()
    assert len(env.errors) == 2
    assert load_settings(paths).backup_dir is None


# ----- the mod loader -----


class FakeProcess:
    def __init__(self, code) -> None:
        self.code = code

    def poll(self):
        return self.code


def launch_with(env: Env, monkeypatch, process) -> ProfilesTab:
    env.seed()
    make_profile(env)

    def fake_start(plan):
        plan.log_path.write_text("boom: game not found\n", encoding="utf-8")
        return process

    monkeypatch.setattr(profiles_tab, "start", fake_start)
    monkeypatch.setattr(profiles_tab, "WATCH_INTERVAL_MS", 0)
    monkeypatch.setattr(profiles_tab, "WATCH_CHECKS", 3)
    tab = ProfilesTab(env.ctx)
    select_profile(tab, "Modded")
    tab.launch_btn.click()
    for _ in range(200):
        QApplication.processEvents()
        if not tab._watch_timer.isActive():
            break
    assert not tab._watch_timer.isActive()
    return tab


def test_me3_stopping_with_an_error_is_shown_with_its_last_words(env: Env, monkeypatch) -> None:
    launch_with(env, monkeypatch, FakeProcess(1))
    (title, text), = env.errors
    assert title == "me3 stopped" and "game not found" in text and "me3-launch.log" in text


@pytest.mark.parametrize("code", [None, 0])
def test_me3_still_running_or_ending_normally_is_not_an_error(env: Env, monkeypatch, code) -> None:
    launch_with(env, monkeypatch, FakeProcess(code))
    assert env.errors == []


def test_the_profile_editor_offers_both_loaders(env: Env) -> None:
    dlg = profiles_tab.ProfileDialog(Profile(name="x"), ["modded"])
    assert dlg.result_profile().loader == "me3" and "blocks online play" in dlg.loader_hint.text()
    dlg.loader_box.setCurrentIndex(dlg.loader_box.findData("me2"))
    assert dlg.result_profile().loader == "me2" and "can't block online play" in dlg.loader_hint.text()
    assert profiles_tab.ProfileDialog(Profile(name="x", loader="me2"), []).result_profile().loader == "me2"


def test_settings_find_and_store_me3(env: Env, monkeypatch, tmp_path: Path) -> None:
    from ds3modmanager.ui import settings_tab

    tab = SettingsTab(env.ctx)
    assert tab.me3_edit.text() == str(env.launcher)
    monkeypatch.setattr(settings_tab, "detect_me3_path", lambda: None)
    tab.autodetect_me3()
    assert tab.me3_edit.text() == str(env.launcher)  # nothing found: left alone
    monkeypatch.setattr(settings_tab, "detect_me3_path", lambda: tmp_path / "me3.exe")
    tab.autodetect_me3()
    tab.save()
    assert load_settings(env.ctx.paths).me3_path == str(tmp_path / "me3.exe")


# ----- the profile page -----


def mod_rows(tab: ProfilesTab) -> list[tuple[str, str]]:
    return [(tab.mods_table.item(r, 0).text(), tab.mods_table.item(r, 1).text()) for r in range(tab.mods_table.rowCount())]


def test_the_bonfire_burns_only_while_the_profile_can_launch(env: Env) -> None:
    make_profile(env, name="Good")
    make_profile(env, name="Rule", save_slot=None)
    make_profile(env, name="Gone", mod_folders=[str(env.mod_dir.parent / "gone")])
    make_profile(env, name="Other", loader="me2")
    tab = ProfilesTab(env.ctx)
    for name, hint in (("Good", "Ready to launch"), ("Rule", "Pick a modded save slot first"), ("Gone", "A mod folder is missing"),
                       ("Good", "Ready to launch"), ("Other", "Set Mod Engine 2 in Settings first")):
        select_profile(tab, name)
        ready = name == "Good"
        assert (tab.bonfire.lit, tab.launch_btn.isEnabled(), tab.rule_label.isHidden()) == (ready, ready, ready)
        assert tab.state_label.text() == hint and tab.title.text() == name
        assert ("lit" in tab.bonfire.accessibleName()) is ready
    assert not env.ctx.paths.generated_dir.exists()  # looking at a profile writes nothing


def test_the_page_notices_changes_made_outside_the_app(env: Env, tmp_path: Path) -> None:
    folder = tmp_path / "later"
    make_profile(env, mod_folders=[str(folder)])
    win = MainWindow(env.ctx)
    assert not win.profiles_tab.launch_btn.isEnabled()
    folder.mkdir()
    win.profiles_tab.recheck()
    assert win.profiles_tab.launch_btn.isEnabled()


def test_the_facts_say_what_happens_to_online_play_and_the_save(env: Env) -> None:
    make_profile(env, name="A")
    make_profile(env, name="B", offline=False)
    make_profile(env, name="C", loader="me2", save_slot=None)
    make_profile(env, name="D", mod_folders=[], save_slot=None)
    tab = ProfilesTab(env.ctx)
    seen = {}
    for name in "ABCD":
        select_profile(tab, name)
        seen[name] = [(label.text(), label.property("role")) for label in (tab.loader_value, tab.online_value, tab.slot_value)]
    assert seen == {
        "A": [("me3", ""), ("Blocked", ""), ("modded", "")],
        "B": [("me3", ""), ("Allowed", "problem"), ("modded", "")],
        "C": [("Mod Engine 2", ""), ("Not blocked, set the game to offline", "problem"), ("None chosen", "problem")],
        "D": [("me3", ""), ("Blocked", ""), ("Not changed", "")],
    }


def test_the_mod_list_names_each_mod_and_its_kind(env: Env, tmp_path: Path) -> None:
    (tmp_path / "Patcher").mkdir()
    (tmp_path / "Patcher" / "Patcher.dll").write_bytes(b"x")
    make_profile(env, mod_folders=[str(env.mod_dir), str(tmp_path / "Patcher"), str(tmp_path / "gone")])
    assert mod_rows(ProfilesTab(env.ctx)) == [("ModA", "Game files"), ("Patcher", "DLL mod"), ("gone", "Missing")]


def test_the_active_profile_is_selected_at_the_start(env: Env) -> None:
    make_profile(env, name="A")
    make_profile(env, name="B")
    assert ProfilesTab(env.ctx).selected_name() == "A"
    env.ctx.profiles.set_active("B")
    tab = ProfilesTab(env.ctx)
    assert tab.selected_name() == "B"
    select_profile(tab, "A")
    tab.refresh()
    assert tab.selected_name() == "A"  # a refresh keeps what the user chose


def test_names_and_notes_are_shown_literally(env: Env) -> None:
    make_profile(env, name="A_B", notes="<b>bold</b>")
    tab = ProfilesTab(env.ctx)
    assert tab.title.text() == "A_B" and tab.detail.text() == "<b>bold</b>"
    assert all(label.textFormat().name == "PlainText" for label in (tab.title, tab.detail, tab.state_label, tab.slot_value))
    assert "A_B" in tab.list.item(0).toolTip()


def test_without_profiles_the_page_says_how_to_start(env: Env) -> None:
    tab = ProfilesTab(env.ctx)
    assert tab.title.text() == "No profiles yet" and "Create a profile" in tab.detail.text()
    assert not tab.bonfire.lit and tab.facts.isHidden() and tab.mods_table.isHidden() and tab.new_btn.isEnabled()


def test_a_new_copied_or_renamed_profile_is_shown(env: Env, monkeypatch) -> None:
    make_profile(env, name="A")
    env.ctx.profiles.set_active("A")
    tab = ProfilesTab(env.ctx)

    def accept_as(name: str) -> None:
        def edit(profile, apply):
            changed = Profile(name=name, save_slot=profile.save_slot)
            apply(changed)
            return changed
        monkeypatch.setattr(tab, "_edit_loop", edit)

    accept_as("New")
    tab.new_profile()
    assert tab.selected_name() == tab.title.text() == "New"
    accept_as("Renamed")
    tab.edit_profile()
    assert tab.selected_name() == tab.title.text() == "Renamed"
    tab.duplicate_profile()
    assert tab.selected_name() not in ("A", "Renamed") and tab.selected_name() == tab.title.text()
