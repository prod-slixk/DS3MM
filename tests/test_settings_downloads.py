"""Settings tab: mod library folder, Nexus API key, and taking over / giving back Mod Manager Download links.

The registry is conftest's in-memory fake, the Nexus client and DPAPI are fakes, and the key is made up.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QLabel, QLineEdit, QWidget  # noqa: E402

from ds3modmanager.core import secrets as key_store  # noqa: E402
from ds3modmanager.core.config import load_settings, save_settings  # noqa: E402
from ds3modmanager.core.nexus import NexusAccount, NexusApiError  # noqa: E402
from ds3modmanager.core.nxm import HandlerRecord, dump_previous_handler, handler_tree, load_previous_handler  # noqa: E402
from ds3modmanager.core.secrets import SecretError  # noqa: E402
from ds3modmanager.ui import settings_tab  # noqa: E402
from ds3modmanager.ui.settings_tab import (  # noqa: E402
    API_KEY_URL,
    DOWNLOADS_ACTIVE_TEXT,
    KEY_SAVED_TEXT,
    NO_KEY_TEXT,
    NOT_FROZEN_NOTE,
    SettingsTab,
)

S1MM = r"D:\S1MM\S1ModManager.exe"
KEY = "TOPSECRET-made-up-key-0123456789=="
BLOB = "dpapi:encrypted-blob"


def statuses_of(tab: SettingsTab) -> list[str]:
    seen: list[str] = []
    tab.status.connect(seen.append)
    return seen


def visible_text(tab: QWidget) -> str:
    """Everything the tab currently shows as text, including what is in the fields."""
    parts = [w.text() for w in tab.findChildren(QLabel)]
    parts += [w.text() + w.placeholderText() + w.toolTip() for w in tab.findChildren(QLineEdit)]
    return "\n".join(parts)


# ----- Mod Manager Download links -----


@pytest.fixture
def frozen_exe(monkeypatch, tmp_path: Path) -> str:
    """Pretend to be the built DS3ModManager.exe."""
    exe = tmp_path / "app" / "DS3ModManager.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return str(exe)


def test_both_link_buttons_are_disabled_when_not_frozen(ui_ctx, fake_nxm_registry, other_app_tree, dialog_log) -> None:
    fake_nxm_registry.tree = tree = other_app_tree()
    ui_ctx.settings.nxm_previous_handler = dump_previous_handler(HandlerRecord(tree=tree))
    tab = SettingsTab(ui_ctx)
    assert not tab.register_btn.isEnabled() and not tab.restore_btn.isEnabled()
    assert tab.register_note.text() == NOT_FROZEN_NOTE and not tab.register_note.isHidden()
    tab.register_links()  # even a direct call does nothing
    assert fake_nxm_registry.tree is tree and dialog_log.shown == 0
    assert set(fake_nxm_registry.calls) == {"read"}


def test_the_label_names_the_current_handler(ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe) -> None:
    tab = SettingsTab(ui_ctx)
    assert "No app is set up" in tab.handler_label.text()
    fake_nxm_registry.tree = other_app_tree()
    tab.refresh()
    assert S1MM in tab.handler_label.text() and "not DS3 Mod Manager" in tab.handler_label.text()
    fake_nxm_registry.tree = handler_tree(frozen_exe)
    tab.refresh()
    assert "open in DS3 Mod Manager" in tab.handler_label.text()
    assert tab.register_btn.isEnabled() and tab.register_note.isHidden()


def test_register_confirms_naming_the_current_app_and_saves_its_record_before_any_registry_write(
    ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log, monkeypatch
) -> None:
    fake_nxm_registry.tree = old = other_app_tree()
    on_disk_at_write: list[str | None] = []
    for name in ("delete_tree", "write_tree"):
        real = getattr(fake_nxm_registry, name)

        def recorded(*args, _real=real):
            on_disk_at_write.append(load_settings(ui_ctx.paths).nxm_previous_handler)
            return _real(*args)

        monkeypatch.setattr(fake_nxm_registry, name, recorded)
    tab = SettingsTab(ui_ctx)
    seen = statuses_of(tab)
    tab.register_links()

    assert dialog_log.confirms == [
        f"Mod Manager Download links currently open in {S1MM}. DS3 Mod Manager will take them over and pass "
        f"links for other games on to {S1MM}. You can undo this here. Continue?"
    ]
    # delete, then write: the settings file already held the exact old registration both times
    assert len(on_disk_at_write) == 2
    assert all(load_previous_handler(text) == HandlerRecord(tree=old) for text in on_disk_at_write)
    assert HandlerRecord(tree=fake_nxm_registry.tree).points_to(frozen_exe)
    assert seen == ["DS3 Mod Manager now opens Mod Manager Download links."]
    assert S1MM in tab.handler_label.text() and tab.restore_btn.isEnabled()
    assert dialog_log.errors == []


def test_a_declined_confirm_writes_nothing(ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log) -> None:
    fake_nxm_registry.tree = old = other_app_tree()
    dialog_log.answer = False
    tab = SettingsTab(ui_ctx)
    tab.register_links()
    assert len(dialog_log.confirms) == 1
    assert fake_nxm_registry.tree is old and set(fake_nxm_registry.calls) == {"read"}
    assert ui_ctx.settings.nxm_previous_handler is None and not ui_ctx.paths.settings_file.exists()


def test_nothing_is_written_to_the_registry_if_the_settings_cannot_be_saved(
    ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log, monkeypatch
) -> None:
    fake_nxm_registry.tree = old = other_app_tree()

    def fail(*_args) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(settings_tab, "save_settings", fail)
    tab = SettingsTab(ui_ctx)
    tab.register_links()
    assert fake_nxm_registry.tree is old and set(fake_nxm_registry.calls) == {"read"}
    assert ui_ctx.settings.nxm_previous_handler is None
    assert len(dialog_log.errors) == 1 and "No space left on device" in dialog_log.errors[0][1]


def test_with_no_handler_before_register_then_restore_removes_ours(ui_ctx, fake_nxm_registry, frozen_exe, dialog_log) -> None:
    tab = SettingsTab(ui_ctx)
    tab.register_links()
    assert "No app opens Mod Manager Download links yet" in dialog_log.confirms[0]
    assert load_previous_handler(load_settings(ui_ctx.paths).nxm_previous_handler) is None
    assert HandlerRecord(tree=fake_nxm_registry.tree).points_to(frozen_exe) and tab.restore_btn.isEnabled()
    tab.restore_links()
    assert fake_nxm_registry.tree is None
    assert load_settings(ui_ctx.paths).nxm_previous_handler is None and not tab.restore_btn.isEnabled()


@pytest.mark.parametrize("same_path", [True, False], ids=["this exe", "another copy of DS3ModManager.exe"])
def test_registering_again_keeps_the_saved_record_of_the_previous_app(
    ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log, same_path: bool
) -> None:
    saved = dump_previous_handler(HandlerRecord(tree=other_app_tree()))
    ui_ctx.settings.nxm_previous_handler = saved
    save_settings(ui_ctx.paths, ui_ctx.settings)
    fake_nxm_registry.tree = handler_tree(frozen_exe if same_path else r"C:\Old\ds3modmanager.EXE")
    tab = SettingsTab(ui_ctx)
    tab.register_links()
    assert "already opens" in dialog_log.confirms[0] and "record of the previous app is kept" in dialog_log.confirms[0]
    assert load_settings(ui_ctx.paths).nxm_previous_handler == saved == ui_ctx.settings.nxm_previous_handler
    assert HandlerRecord(tree=fake_nxm_registry.tree).points_to(frozen_exe)


def test_registering_again_without_a_saved_record_does_not_claim_there_is_one(
    ui_ctx, fake_nxm_registry, frozen_exe, dialog_log
) -> None:
    fake_nxm_registry.tree = handler_tree(frozen_exe)
    tab = SettingsTab(ui_ctx)
    tab.register_links()
    assert "record" not in dialog_log.confirms[0]
    assert ui_ctx.settings.nxm_previous_handler is None and not tab.restore_btn.isEnabled()


def test_a_rolled_back_registration_puts_the_setting_back_too(
    ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log, monkeypatch
) -> None:
    fake_nxm_registry.tree = old = other_app_tree()
    real_write = fake_nxm_registry.write_tree
    attempts: list[int] = []

    def fail_once(tree) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("denied")
        real_write(tree)

    monkeypatch.setattr(fake_nxm_registry, "write_tree", fail_once)
    tab = SettingsTab(ui_ctx)
    tab.register_links()
    assert fake_nxm_registry.tree == old
    assert ui_ctx.settings.nxm_previous_handler is None and load_settings(ui_ctx.paths).nxm_previous_handler is None
    assert len(dialog_log.errors) == 1 and "Restore previous app" not in dialog_log.errors[0][1]


def test_the_saved_record_survives_when_the_old_registration_could_not_be_put_back(
    ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log, monkeypatch
) -> None:
    """Write and rollback both fail: the saved record is then the only copy of the other app's registration."""
    fake_nxm_registry.tree = old = other_app_tree()
    real_write = fake_nxm_registry.write_tree

    def fail(_tree) -> None:
        raise OSError("denied")

    monkeypatch.setattr(fake_nxm_registry, "write_tree", fail)
    tab = SettingsTab(ui_ctx)
    tab.register_links()
    assert fake_nxm_registry.tree is None  # the old registration is gone
    assert load_previous_handler(load_settings(ui_ctx.paths).nxm_previous_handler) == HandlerRecord(tree=old)
    assert "Restore previous app" in dialog_log.errors[0][1] and tab.restore_btn.isEnabled()
    monkeypatch.setattr(fake_nxm_registry, "write_tree", real_write)
    tab.restore_links()
    assert fake_nxm_registry.tree == old


def take_over(ui_ctx, fake_nxm_registry, tree, exe: str) -> None:
    """State after a successful takeover: ours registered, ``tree`` saved as the previous handler."""
    ui_ctx.settings.nxm_previous_handler = dump_previous_handler(HandlerRecord(tree=tree))
    save_settings(ui_ctx.paths, ui_ctx.settings)
    fake_nxm_registry.tree = handler_tree(exe)


def test_restore_puts_the_previous_app_back_and_clears_the_record(
    ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log
) -> None:
    old = other_app_tree()
    take_over(ui_ctx, fake_nxm_registry, old, frozen_exe)
    tab = SettingsTab(ui_ctx)
    seen = statuses_of(tab)
    tab.restore_links()
    assert S1MM in dialog_log.confirms[0]
    assert fake_nxm_registry.tree == old
    assert ui_ctx.settings.nxm_previous_handler is None and load_settings(ui_ctx.paths).nxm_previous_handler is None
    assert not tab.restore_btn.isEnabled() and S1MM in tab.handler_label.text()
    assert seen == [f"Mod Manager Download links open in {S1MM} again."]


def test_a_declined_restore_changes_nothing(ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log) -> None:
    take_over(ui_ctx, fake_nxm_registry, other_app_tree(), frozen_exe)
    saved, ours = ui_ctx.settings.nxm_previous_handler, fake_nxm_registry.tree
    dialog_log.answer = False
    tab = SettingsTab(ui_ctx)
    tab.restore_links()
    assert fake_nxm_registry.tree is ours and set(fake_nxm_registry.calls) == {"read"}
    assert load_settings(ui_ctx.paths).nxm_previous_handler == saved


def test_restore_leaves_an_app_that_took_over_since_alone(
    ui_ctx, fake_nxm_registry, other_app_tree, frozen_exe, dialog_log
) -> None:
    take_over(ui_ctx, fake_nxm_registry, other_app_tree(), frozen_exe)
    saved = ui_ctx.settings.nxm_previous_handler
    fake_nxm_registry.tree = vortex = other_app_tree(r"C:\Vortex\Vortex.exe", '"-d" "%1"')
    tab = SettingsTab(ui_ctx)
    tab.restore_links()
    assert fake_nxm_registry.tree is vortex and set(fake_nxm_registry.calls) == {"read"}
    assert len(dialog_log.infos) == 1
    assert "Another app has taken over" in dialog_log.infos[0][1] and "nothing was changed" in dialog_log.infos[0][1]
    assert load_settings(ui_ctx.paths).nxm_previous_handler == saved


def test_a_damaged_saved_record_is_reported_and_nothing_is_written(ui_ctx, fake_nxm_registry, frozen_exe, dialog_log) -> None:
    ui_ctx.settings.nxm_previous_handler = "{not json"
    fake_nxm_registry.tree = ours = handler_tree(frozen_exe)
    tab = SettingsTab(ui_ctx)
    tab.restore_links()
    assert fake_nxm_registry.tree is ours and len(dialog_log.errors) == 1 and dialog_log.confirms == []


# ----- API key -----


@pytest.fixture
def account(monkeypatch):
    """A fake Nexus account check and DPAPI. ``state['error']`` is raised by the check if set."""
    state: dict = {"error": None, "account": NexusAccount(user_id=7, name="Ashen <b>One</b>", is_premium=False),
                   "checked": [], "protected": []}

    class Client:
        def __init__(self, key, transport=None) -> None:
            self.key = key

        def validate_key(self) -> NexusAccount:
            state["checked"].append(self.key)
            if state["error"] is not None:
                raise state["error"]
            return state["account"]

    def protect(text, **_kw) -> str:
        state["protected"].append(text)
        return BLOB

    monkeypatch.setattr(settings_tab, "NexusAccountClient", Client)
    monkeypatch.setattr(key_store, "protect_text", protect)
    return state


def assert_key_is_nowhere(tab: SettingsTab, seen: list[str], dialog_log) -> None:
    for text in (visible_text(tab), "\n".join(seen), dialog_log.all_text):
        assert KEY not in text


def test_the_key_field_is_a_password_field_and_is_never_prefilled(ui_ctx) -> None:
    ui_ctx.settings.nexus_api_key_protected = BLOB
    tab = SettingsTab(ui_ctx)
    tab.refresh()
    assert tab.key_edit.echoMode() is QLineEdit.EchoMode.Password and tab.key_edit.text() == ""
    assert tab.account_label.text() == KEY_SAVED_TEXT == "API key saved (encrypted for this Windows user)."
    assert BLOB not in visible_text(tab)


@pytest.mark.parametrize("premium, plan", [(False, "Free"), (True, "Premium")])
def test_a_valid_key_is_encrypted_stored_and_cleared_from_the_field(ui_ctx, account, dialog_log, premium, plan) -> None:
    account["account"] = NexusAccount(user_id=7, name="Ashen <b>One</b>", is_premium=premium)
    tab = SettingsTab(ui_ctx)
    seen = statuses_of(tab)
    tab.key_edit.setText(f"  {KEY} ")
    tab.save_key()
    assert account["checked"] == account["protected"] == [KEY]
    assert tab.key_edit.text() == ""
    assert ui_ctx.settings.nexus_api_key_protected == load_settings(ui_ctx.paths).nexus_api_key_protected == BLOB
    assert KEY not in ui_ctx.paths.settings_file.read_text(encoding="utf-8")
    assert tab.account_label.text() == f"Connected as Ashen <b>One</b> ({plan})."
    assert tab.account_label.textFormat().name == "PlainText"
    assert_key_is_nowhere(tab, seen, dialog_log)


@pytest.mark.parametrize("error", [
    NexusApiError("Nexus Mods refused the API key."),
    RuntimeError(f"unexpected failure mentioning {KEY}"),
])
def test_a_refused_key_stores_nothing_and_keeps_the_old_one(ui_ctx, account, dialog_log, error) -> None:
    ui_ctx.settings.nexus_api_key_protected = "old-blob"
    account["error"] = error
    tab = SettingsTab(ui_ctx)
    seen = statuses_of(tab)
    tab.key_edit.setText(KEY)
    tab.save_key()
    assert account["protected"] == []
    assert ui_ctx.settings.nexus_api_key_protected == "old-blob" and not ui_ctx.paths.settings_file.exists()
    assert tab.key_edit.text() == "" and len(dialog_log.errors) == 1
    assert_key_is_nowhere(tab, seen, dialog_log)


def test_a_key_that_cannot_be_encrypted_is_not_stored(ui_ctx, account, dialog_log, monkeypatch) -> None:
    def fail(_text, **_kw):
        raise SecretError("DPAPI is not available")

    monkeypatch.setattr(key_store, "protect_text", fail)
    tab = SettingsTab(ui_ctx)
    seen = statuses_of(tab)
    tab.key_edit.setText(KEY)
    tab.save_key()
    assert ui_ctx.settings.nexus_api_key_protected is None and not ui_ctx.paths.settings_file.exists()
    assert "DPAPI is not available" in dialog_log.errors[0][1]
    assert_key_is_nowhere(tab, seen, dialog_log)


def test_a_malformed_key_is_refused_without_echoing_it(ui_ctx, dialog_log) -> None:
    """The real client's own check (no request is made for a malformed key)."""
    bad = "TOPSECRET with spaces\tand tab"
    tab = SettingsTab(ui_ctx)
    tab.key_edit.setText(bad)
    tab.save_key()
    assert ui_ctx.settings.nexus_api_key_protected is None and len(dialog_log.errors) == 1
    assert "TOPSECRET" not in visible_text(tab) + dialog_log.all_text


def test_an_empty_key_field_checks_nothing(ui_ctx, account, dialog_log) -> None:
    tab = SettingsTab(ui_ctx)
    tab.key_edit.setText("   ")
    tab.save_key()
    assert account["checked"] == [] and dialog_log.shown == 0 and "Paste your API key" in tab.account_label.text()


def test_the_key_check_runs_through_the_background_runner_and_blocks_a_second_one(ui_ctx, account, monkeypatch) -> None:
    jobs: list = []
    monkeypatch.setattr(settings_tab, "run_in_thread", jobs.append)
    tab = SettingsTab(ui_ctx)
    tab.key_edit.setText(KEY)
    tab.save_key()
    assert account["checked"] == [] and len(jobs) == 1  # nothing ran on the GUI thread yet
    assert not tab.save_key_btn.isEnabled() and not tab.remove_key_btn.isEnabled()
    assert tab.key_edit.text() == ""
    tab.key_edit.setText(KEY)
    tab.save_key()
    assert len(jobs) == 1
    jobs[0]()
    assert ui_ctx.settings.nexus_api_key_protected == BLOB and tab.save_key_btn.isEnabled()


def test_remove_key_asks_first(ui_ctx, dialog_log) -> None:
    ui_ctx.settings.nexus_api_key_protected = BLOB
    save_settings(ui_ctx.paths, ui_ctx.settings)
    tab = SettingsTab(ui_ctx)
    dialog_log.answer = False
    tab.remove_key()
    assert load_settings(ui_ctx.paths).nexus_api_key_protected == BLOB
    dialog_log.answer = True
    tab.remove_key()
    assert ui_ctx.settings.nexus_api_key_protected is None and load_settings(ui_ctx.paths).nexus_api_key_protected is None
    assert tab.account_label.text() == NO_KEY_TEXT and not tab.remove_key_btn.isEnabled()
    assert len(dialog_log.confirms) == 2


def test_get_your_api_key_opens_the_nexus_page(ui_ctx, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(settings_tab, "open_url", opened.append)
    tab = SettingsTab(ui_ctx)
    tab.get_key_btn.click()
    assert opened == [API_KEY_URL] == ["https://www.nexusmods.com/users/myaccount?tab=api"]


# ----- mod library folder -----


def test_a_valid_mods_folder_is_saved_and_blank_means_the_default(ui_ctx, tmp_path: Path, dialog_log) -> None:
    tab = SettingsTab(ui_ctx)
    changes: list[int] = []
    tab.settings_changed.connect(lambda: changes.append(1))
    target = tmp_path / "library"
    tab.mods_edit.setText(str(target))
    tab.save()
    assert load_settings(ui_ctx.paths).mods_dir == str(target) and changes == [1]
    tab.mods_edit.setText("")
    tab.save()
    assert load_settings(ui_ctx.paths).mods_dir is None and dialog_log.errors == []


@pytest.mark.parametrize("pick", [
    lambda paths: "relative\\folder",
    lambda paths: str(paths.ds3_save_root),
    lambda paths: str(paths.ds3_save_root / "mods"),
    lambda paths: str(paths.default_backups_dir),
    lambda paths: "C:\\",
])
def test_an_unsafe_mods_folder_is_refused(ui_ctx, dialog_log, pick) -> None:
    tab = SettingsTab(ui_ctx)
    tab.mods_edit.setText(pick(ui_ctx.paths))
    tab.save()
    assert [title for title, _ in dialog_log.errors] == ["Invalid mod library folder"]
    assert ui_ctx.settings.mods_dir is None and not ui_ctx.paths.settings_file.exists()


def test_the_new_backup_and_mods_folders_are_checked_against_each_other(ui_ctx, tmp_path: Path, dialog_log) -> None:
    tab = SettingsTab(ui_ctx)
    tab.backup_edit.setText(str(tmp_path / "data"))
    tab.mods_edit.setText(str(tmp_path / "data" / "mods"))
    tab.save()
    assert len(dialog_log.errors) == 1 and not ui_ctx.paths.settings_file.exists()


def test_the_mods_folder_cannot_change_while_downloads_are_active(ui_ctx, tmp_path: Path, dialog_log) -> None:
    active = [True]
    tab = SettingsTab(ui_ctx, downloads_active=lambda: active[0])
    tab.mods_edit.setText(str(tmp_path / "elsewhere"))
    tab.save()
    assert [text for _, text in dialog_log.errors] == [DOWNLOADS_ACTIVE_TEXT]
    assert ui_ctx.settings.mods_dir is None and not ui_ctx.paths.settings_file.exists()
    tab.mods_edit.setText(str(ui_ctx.paths.default_mods_dir))  # the same folder, spelled out: allowed
    tab.save()
    assert len(dialog_log.errors) == 1 and ui_ctx.paths.settings_file.exists()
    active[0] = False
    tab.mods_edit.setText(str(tmp_path / "elsewhere"))
    tab.save()
    assert ui_ctx.settings.mods_dir == str(tmp_path / "elsewhere")
