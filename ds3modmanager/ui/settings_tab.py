"""Settings tab: game folder, me3, Mod Engine 2 launcher, backup folder, SteamID64 override, mod library folder,
the Nexus API key, and which program opens Mod Manager Download (``nxm://``) links.

The API key is only ever read from the password field, checked with Nexus off the GUI thread, then
encrypted (DPAPI) and stored; it is never shown again, and no label, status message or error contains
it. Registry access goes through the :mod:`~ds3modmanager.core.nxm` module (``nxm.read_handler`` etc.)
so tests can replace it; taking over nxm links is offered only in the built ``DS3ModManager.exe``.
"""
from __future__ import annotations

import ntpath
import os
import sys
import threading
import weakref
from collections.abc import Callable
from dataclasses import replace

import shiboken6
from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..core import nxm
from ..core import secrets as key_store
from ..core.config import (
    ConfigError,
    detect_game_path,
    detect_steam_id,
    save_settings,
    validate_backup_dir,
    validate_mods_dir,
)
from ..core.me3 import detect_me3_path
from ..core.nexus import NexusAccount, NexusAccountClient, NexusError
from ..core.nxm import HandlerRecord, NxmError
from ..core.secrets import SecretError
from . import dialogs, theme
from .chrome import Page, section
from .explore_tab import _get_dispatcher, _plain_label

Job = Callable[[], None]

APP_EXE_NAME = "DS3ModManager.exe"
API_KEY_URL = "https://www.nexusmods.com/users/myaccount?tab=api"
KEY_SAVED_TEXT = "API key saved (encrypted for this Windows user)."
NO_KEY_TEXT = "No API key saved. Downloads need your personal API key from Nexus Mods."
CHECKING_TEXT = "Checking the key with Nexus Mods…"
NOT_FROZEN_NOTE = "Only available in the built DS3ModManager.exe."
DOWNLOADS_ACTIVE_TEXT = (
    "Downloads are in progress or waiting for a choice in the Mods tab. Finish or cancel them before "
    "changing the mod library folder."
)


def open_url(url: str) -> bool:
    """Open ``url`` in the user's browser. Tests replace this."""
    return QDesktopServices.openUrl(QUrl(url))


def run_in_thread(job: Job) -> None:
    """Default runner: ``job`` on a new daemon thread. Tests replace this."""
    threading.Thread(target=job, name="nexus-key-check", daemon=True).start()


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def is_this_app(record: HandlerRecord | None, exe: str) -> bool:
    """True if ``record`` starts this program, or any program named ``DS3ModManager.exe``.

    Any copy of this app shares the data folder and would hand a link straight back to this window,
    so passing a link to one would loop.
    """
    if record is None:
        return False
    program = record.program or ""
    return record.points_to(exe) or ntpath.basename(program).casefold() == APP_EXE_NAME.casefold()


def _norm_path(value: object) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _check_key(key: str) -> tuple[NexusAccount, str]:
    """Worker thread: who the key belongs to, and the key encrypted for storage."""
    account = NexusAccountClient(key).validate_key()
    return account, key_store.protect_text(key)


def _key_job(dispatcher, tab_ref: weakref.ref, generation: int, key: str) -> Job:
    """Check ``key`` off the GUI thread; the result goes to the tab on the GUI thread.

    Error texts never contain the key: Nexus and DPAPI errors are written not to, and any other
    exception is reported by its type name only.
    """

    def job() -> None:
        result: tuple[NexusAccount, str] | None = None
        error: str | None = None
        try:
            result = _check_key(key)
        except NexusError as exc:
            error = str(exc)
        except SecretError as exc:
            error = f"The key could not be encrypted for storage: {exc}"
        except Exception as exc:  # never let a worker fail silently, never echo its text
            error = f"The key could not be checked ({type(exc).__name__})."

        def deliver() -> None:  # GUI thread
            tab = tab_ref()
            if tab is not None and shiboken6.isValid(tab):
                tab._key_checked(generation, result, error)

        try:
            dispatcher.deliver.emit(deliver)
        except RuntimeError:  # the app is shutting down
            pass

    return job


class SettingsTab(Page):
    settings_changed = Signal()
    status = Signal(str)

    def __init__(
        self,
        ctx: AppContext,
        parent: QWidget | None = None,
        *,
        downloads_active: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._downloads_active = downloads_active or (lambda: False)
        self._dispatcher = _get_dispatcher()  # created on the GUI thread
        self._key_generation = 0
        self._checking_key = False
        self._account: NexusAccount | None = None  # validated this session

        self.game_edit = QLineEdit()
        self.me3_edit = QLineEdit()
        self.me2_edit = QLineEdit()
        self.backup_edit = QLineEdit()
        self.mods_edit = QLineEdit()
        self.steam_edit = QLineEdit()
        self.detected_label = QLabel()
        self.game_edit.setPlaceholderText(r"...\steamapps\common\DARK SOULS III\Game")
        self.me3_edit.setPlaceholderText("me3.exe")
        self.me2_edit.setPlaceholderText("modengine2_launcher.exe (only for profiles that use Mod Engine 2)")
        self.backup_edit.setPlaceholderText("Leave blank to use the default backup folder")
        self.mods_edit.setPlaceholderText(f"Leave blank to use the default: {ctx.paths.default_mods_dir}")
        self.steam_edit.setPlaceholderText("Leave blank to auto-detect")

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        form.addRow("Game folder:", self._row(self.game_edit, ("Browse…", self.browse_game), ("Auto-detect", self.autodetect_game)))
        form.addRow("me3:", self._row(self.me3_edit, ("Browse…", self.browse_me3), ("Auto-detect", self.autodetect_me3)))
        form.addRow("Mod Engine 2 launcher:", self._row(self.me2_edit, ("Browse…", self.browse_me2)))
        form.addRow("Backup folder:", self._row(self.backup_edit, ("Browse…", self.browse_backup)))
        form.addRow("Mod library folder:", self._row(self.mods_edit, ("Browse…", self.browse_mods)))
        form.addRow("SteamID64 override:", self.steam_edit)
        form.addRow("Detected save folder:", self.detected_label)

        save_btn = QPushButton("Save settings")
        save_btn.clicked.connect(self.save)

        # Nexus account
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText("Paste your personal API key from Nexus Mods")
        self.key_edit.setMaxLength(1024)
        self.save_key_btn = QPushButton("Save key")
        self.remove_key_btn = QPushButton("Remove key")
        self.get_key_btn = QPushButton("Get your API key")
        self.account_label = _plain_label()
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_edit, 1)
        key_row.addWidget(self.save_key_btn)
        key_row.addWidget(self.remove_key_btn)
        key_row.addWidget(self.get_key_btn)
        account_box, account_layout = section("Nexus Mods account")
        account_layout.addLayout(key_row)
        account_layout.addWidget(self.account_label)
        self.key_edit.returnPressed.connect(self.save_key)
        self.save_key_btn.clicked.connect(self.save_key)
        self.remove_key_btn.clicked.connect(self.remove_key)
        self.get_key_btn.clicked.connect(self.open_api_key_page)

        # nxm links
        self.handler_label = _plain_label()
        self.register_btn = QPushButton("Use DS3 Mod Manager for these links")
        self.restore_btn = QPushButton("Restore previous app")
        self.register_note = _plain_label(NOT_FROZEN_NOTE)
        theme.set_role(self.register_note, "quiet")
        link_buttons = QHBoxLayout()
        link_buttons.addWidget(self.register_btn)
        link_buttons.addWidget(self.restore_btn)
        link_buttons.addStretch(1)
        links_box, links_layout = section("Mod Manager Download links")
        links_layout.addWidget(self.handler_label)
        links_layout.addLayout(link_buttons)
        links_layout.addWidget(self.register_note)
        self.register_btn.clicked.connect(self.register_links)
        self.restore_btn.clicked.connect(self.restore_links)

        tools_box, tools_layout = section("Game and tools")
        tools_layout.addLayout(form)
        tools_layout.addSpacing(6)
        tools_layout.addWidget(save_btn, 0, Qt.AlignmentFlag.AlignLeft)
        content = QWidget()
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 12, 0)
        column.setSpacing(14)
        for box in (tools_box, account_box, links_box):
            column.addWidget(box)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        self.page_layout("Settings").addWidget(scroll, 1)
        self.refresh()

    @staticmethod
    def _row(edit: QLineEdit, *buttons: tuple[str, object]) -> QWidget:
        row = QWidget()
        box = QHBoxLayout(row)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(edit, 1)
        for label, slot in buttons:
            btn = QPushButton(label)
            btn.clicked.connect(slot)
            box.addWidget(btn)
        return row

    # ----- load / save -----

    def refresh(self) -> None:
        s = self.ctx.settings
        self.game_edit.setText(s.game_path or "")
        self.me3_edit.setText(s.me3_path or "")
        self.me2_edit.setText(s.me2_launcher_path or "")
        self.backup_edit.setText(s.backup_dir or "")
        self.mods_edit.setText(s.mods_dir or "")
        self.steam_edit.setText(s.steam_id or "")
        try:
            detected = detect_steam_id(self.ctx.paths)
        except ConfigError:
            detected = None
        self.detected_label.setText(detected or "none found (has Dark Souls III been started once?)")
        self._show_account()
        self.refresh_handler()

    def save(self) -> None:
        paths, s = self.ctx.paths, self.ctx.settings
        steam = self.steam_edit.text().strip() or None
        try:
            detect_steam_id(paths, override=steam)  # validates the override
        except ConfigError as exc:
            dialogs.show_error(self, "Invalid SteamID64", str(exc))
            return
        backup = self.backup_edit.text().strip() or None
        mods = self.mods_edit.text().strip() or None
        # Validate against the settings as they will be, so a new backup folder and a new mod library
        # folder are checked against each other.
        new = replace(s, game_path=self.game_edit.text().strip() or None,
                      me3_path=self.me3_edit.text().strip() or None,
                      me2_launcher_path=self.me2_edit.text().strip() or None,
                      backup_dir=backup, mods_dir=mods, steam_id=steam)
        if _norm_path(new.effective_mods_dir(paths)) != _norm_path(s.effective_mods_dir(paths)) and self._downloads_active():
            dialogs.show_error(self, "Downloads in progress", DOWNLOADS_ACTIVE_TEXT)
            return
        if backup is not None:
            try:
                validate_backup_dir(paths, backup, new)
            except ConfigError as exc:
                dialogs.show_error(self, "Invalid backup folder", str(exc))
                return
        if mods is not None:
            try:
                validate_mods_dir(paths, new, mods)
            except ConfigError as exc:
                dialogs.show_error(self, "Invalid mod library folder", str(exc))
                return
        old = replace(s)
        s.game_path, s.me3_path, s.me2_launcher_path = new.game_path, new.me3_path, new.me2_launcher_path
        s.backup_dir, s.mods_dir, s.steam_id = backup, mods, steam
        try:
            save_settings(paths, s)
        except OSError as exc:
            s.game_path, s.me3_path, s.me2_launcher_path = old.game_path, old.me3_path, old.me2_launcher_path
            s.backup_dir, s.mods_dir, s.steam_id = old.backup_dir, old.mods_dir, old.steam_id
            dialogs.show_error(self, "Could not save settings", str(exc))
            return
        self.status.emit("Settings saved.")
        self.settings_changed.emit()

    # ----- pickers -----

    def browse_game(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select the DARK SOULS III 'Game' folder", self.game_edit.text())
        if path:
            self.game_edit.setText(path)

    def autodetect_game(self) -> None:
        found = detect_game_path()
        if found is None:
            dialogs.show_info(self, "Not found", "Could not find Dark Souls III in any Steam library. Use Browse… instead.")
        else:
            self.game_edit.setText(str(found))

    def browse_me3(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select me3.exe", self.me3_edit.text(), "me3 (me3.exe);;All files (*)")
        if path:
            self.me3_edit.setText(os.path.normpath(path))

    def autodetect_me3(self) -> None:
        found = detect_me3_path()
        if found is None:
            dialogs.show_info(self, "Not found", "Could not find me3 on this computer. Use Browse… to select me3.exe "
                                                 "(it is in the 'bin' folder of the me3 download).")
        else:
            self.me3_edit.setText(str(found))

    def browse_me2(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select modengine2_launcher.exe", self.me2_edit.text(), "Executable (*.exe);;All files (*)")
        if path:
            self.me2_edit.setText(path)

    def browse_backup(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select the backup folder", self.backup_edit.text())
        if path:
            self.backup_edit.setText(path)

    def browse_mods(self) -> None:
        start = self.mods_edit.text() or str(self.ctx.settings.effective_mods_dir(self.ctx.paths))
        path = QFileDialog.getExistingDirectory(self, "Select the mod library folder", start)
        if path:
            self.mods_edit.setText(os.path.normpath(path))

    # ----- Nexus API key -----

    def _show_account(self, error: str | None = None) -> None:
        theme.set_role(self.account_label, "problem" if error else "")
        if error:
            self.account_label.setText(error)
        elif self._checking_key:
            self.account_label.setText(CHECKING_TEXT)
        elif not self.ctx.settings.nexus_api_key_protected:
            self.account_label.setText(NO_KEY_TEXT)
        elif self._account is not None:
            plan = "Premium" if self._account.is_premium else "Free"
            self.account_label.setText(f"Connected as {self._account.name or 'your Nexus Mods account'} ({plan}).")
        else:
            self.account_label.setText(KEY_SAVED_TEXT)
        self.save_key_btn.setEnabled(not self._checking_key)
        self.remove_key_btn.setEnabled(not self._checking_key and bool(self.ctx.settings.nexus_api_key_protected))

    def save_key(self) -> None:
        """Check the key in the field with Nexus (off the GUI thread); store it encrypted only if it works."""
        if self._checking_key:
            return
        key = self.key_edit.text().strip()
        self.key_edit.clear()  # the key is never kept in (or shown again by) the field
        if not key:
            self._show_account("Paste your API key into the field first.")
            return
        self._key_generation += 1
        self._checking_key = True
        self._show_account()
        job = _key_job(self._dispatcher, weakref.ref(self), self._key_generation, key)
        try:
            run_in_thread(job)
        except Exception as exc:  # e.g. no thread could be started
            self._key_checked(self._key_generation, None, f"The key could not be checked ({type(exc).__name__}).")

    def _key_checked(self, generation: int, result: tuple[NexusAccount, str] | None, error: str | None) -> None:
        if generation != self._key_generation:
            return  # superseded (the key was removed or another one is being checked)
        self._checking_key = False
        if error is not None or result is None:
            text = f"The API key was not saved. {error or 'Nexus Mods sent no answer.'}"
            self._show_account(text)
            self.status.emit("The Nexus API key was not saved.")
            dialogs.show_error(self, "API key not saved", text)
            return
        account, blob = result
        s = self.ctx.settings
        old = s.nexus_api_key_protected
        s.nexus_api_key_protected = blob
        try:
            save_settings(self.ctx.paths, s)
        except OSError as exc:
            s.nexus_api_key_protected = old
            text = f"The API key was not saved: the settings file could not be written ({exc.strerror or type(exc).__name__})."
            self._show_account(text)
            dialogs.show_error(self, "API key not saved", text)
            return
        self._account = account
        self._show_account()
        self.status.emit("Nexus API key saved.")

    def remove_key(self) -> None:
        s = self.ctx.settings
        if not s.nexus_api_key_protected or self._checking_key:
            return
        if not dialogs.confirm(self, "Remove API key",
                               "Remove the saved Nexus API key? Downloads stop working until you add a key again."):
            return
        old = s.nexus_api_key_protected
        s.nexus_api_key_protected = None
        try:
            save_settings(self.ctx.paths, s)
        except OSError as exc:
            s.nexus_api_key_protected = old
            dialogs.show_error(self, "Could not save settings", f"The key was not removed ({exc.strerror or type(exc).__name__}).")
            return
        self._key_generation += 1
        self._account = None
        self._show_account()
        self.status.emit("Nexus API key removed.")

    def open_api_key_page(self) -> None:
        if open_url(API_KEY_URL) is False:
            self.status.emit("Couldn't open your web browser.")
            return
        self.status.emit(f"Opened {API_KEY_URL} in your browser.")

    # ----- nxm link handler -----

    def _saved_previous(self) -> tuple[bool, HandlerRecord | None, str]:
        """(is there a saved record, the record, why it can't be read)."""
        text = self.ctx.settings.nxm_previous_handler
        if not text:
            return False, None, ""
        try:
            return True, nxm.load_previous_handler(text), ""
        except NxmError as exc:
            return True, None, str(exc)

    def refresh_handler(self) -> None:
        exe = sys.executable
        try:
            current = nxm.read_handler()
        except (NxmError, OSError) as exc:
            self.handler_label.setText(f"Could not read which app opens Mod Manager Download links: {exc}")
            current = None
        else:
            if current is None or not current.program:
                text = "No app is set up to open Mod Manager Download links."
            elif current.points_to(exe):
                text = f"Mod Manager Download links open in DS3 Mod Manager ({current.program})."
                saved, previous, _why = self._saved_previous()
                if saved and previous is not None and previous.program and not is_this_app(previous, exe):
                    text += f" Links for other games are passed on to {previous.program}."
            else:
                text = f"Mod Manager Download links open in {current.program} (not DS3 Mod Manager)."
            self.handler_label.setText(text)
        frozen = is_frozen()
        saved, _previous, _why = self._saved_previous()
        self.register_btn.setEnabled(frozen)
        self.restore_btn.setEnabled(frozen and saved)
        self.register_note.setVisible(not frozen)

    def register_links(self) -> None:
        """Make this exe the nxm handler (HKCU only), saving the previous handler first."""
        if not is_frozen():
            return
        exe = sys.executable
        try:
            current = nxm.read_handler()
        except (NxmError, OSError) as exc:
            dialogs.show_error(self, "Cannot read the link settings", str(exc))
            return
        if current is None or not current.program:
            text = ("No app opens Mod Manager Download links yet. DS3 Mod Manager will take them over. "
                    "You can undo this here. Continue?")
        elif is_this_app(current, exe):
            text = "DS3 Mod Manager already opens Mod Manager Download links. Register it again?"
            if self.ctx.settings.nxm_previous_handler:
                text += " The saved record of the previous app is kept."
        else:
            program = current.program
            text = (f"Mod Manager Download links currently open in {program}. DS3 Mod Manager will take them over "
                    f"and pass links for other games on to {program}. You can undo this here. Continue?")
        if not dialogs.confirm(self, "Use DS3 Mod Manager for Mod Manager Download links", text):
            return
        s = self.ctx.settings
        old = s.nxm_previous_handler
        replaced: list[HandlerRecord | None] = []  # the handler whose record was saved below

        def before_write(previous: HandlerRecord | None) -> None:
            # Runs before anything in the registry changes; if saving fails, nothing is written.
            if is_this_app(previous, exe):
                return  # already ours: keep the record saved when DS3 Mod Manager first took over
            s.nxm_previous_handler = nxm.dump_previous_handler(previous)
            save_settings(self.ctx.paths, s)
            replaced.append(previous)

        try:
            nxm.register_handler(exe, before_write=before_write)
        except (NxmError, OSError) as exc:
            detail = str(exc) if isinstance(exc, NxmError) else f"Settings could not be saved ({exc.strerror or type(exc).__name__})."
            if replaced and not self._handler_is(replaced[0]):
                # The old registration was not put back: the saved record is the only copy of it.
                detail += " The previous app's registration was saved: use 'Restore previous app' to put it back."
            elif s.nxm_previous_handler != old:
                s.nxm_previous_handler = old
                try:
                    save_settings(self.ctx.paths, s)
                except OSError:
                    pass
            dialogs.show_error(self, "DS3 Mod Manager did not take over the links", detail)
            self.refresh_handler()
            return
        self.status.emit("DS3 Mod Manager now opens Mod Manager Download links.")
        self.refresh_handler()

    @staticmethod
    def _handler_is(record: HandlerRecord | None) -> bool:
        """True if ``record`` is exactly what is registered now (False if that can't be read)."""
        try:
            return nxm.read_handler() == record
        except (NxmError, OSError):
            return False

    def restore_links(self) -> None:
        """Give nxm links back to the app that had them before (only if they are still ours)."""
        saved, previous, why = self._saved_previous()
        if not saved:
            return
        if why:
            dialogs.show_error(self, "Cannot restore the previous app", why)
            return
        program = previous.program if previous is not None else None
        if program:
            text = f"Mod Manager Download links will open in {program} again. Continue?"
        else:
            text = ("No app opened Mod Manager Download links before DS3 Mod Manager. DS3 Mod Manager will stop "
                    "opening them, and no app will. Continue?")
        if not dialogs.confirm(self, "Restore previous app", text):
            return
        try:
            restored = nxm.restore_handler(previous, expected_exe=sys.executable)
        except (NxmError, OSError) as exc:
            dialogs.show_error(self, "Could not restore the previous app", str(exc))
            self.refresh_handler()
            return
        if not restored:
            dialogs.show_info(self, "Nothing changed",
                              "Another app has taken over Mod Manager Download links since, so nothing was changed.")
            self.refresh_handler()
            return
        s = self.ctx.settings
        s.nxm_previous_handler = None
        try:
            save_settings(self.ctx.paths, s)
        except OSError as exc:
            dialogs.show_error(self, "Could not save settings",
                               f"The previous app was restored, but settings could not be saved ({exc.strerror or type(exc).__name__}).")
        self.status.emit(f"Mod Manager Download links open in {program} again." if program
                         else "DS3 Mod Manager no longer opens Mod Manager Download links.")
        self.refresh_handler()
