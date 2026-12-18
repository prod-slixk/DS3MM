"""Entry point: ``python -m ds3modmanager.app [nxm://...]``.

Only one instance runs at a time. A later launch (for example Windows opening a Mod Manager Download
link with ``DS3ModManager.exe "nxm://..."``) hands its link, or a plain "show", to the running window
through :mod:`ds3modmanager.ipc` and exits.
"""
from __future__ import annotations

import sys

from .core.config import AppPaths

ALREADY_RUNNING_TITLE = "Already running"
ALREADY_RUNNING_TEXT = (
    "DS3 Mod Manager is already open. Two windows could disagree about which save is live, "
    "so only one may run at a time."
)


def acquire_single_instance(paths: AppPaths):
    """Take the app-wide lock, or return None if another instance holds it.

    Two windows would each keep their own idea of which save slot is live, so only one may run.
    The lock is long-lived (``setStaleLockTime(0)``); a crashed holder is still detected by its
    process id, so a crash cannot lock the user out. Keep the returned object alive and call
    ``unlock()`` on exit.
    """
    from PySide6.QtCore import QLockFile

    paths.data_dir.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(paths.data_dir / "app.lock"))
    lock.setStaleLockTime(0)
    return lock if lock.tryLock(100) else None


def run_event_loop(app) -> int:
    """``app.exec()``; tests replace it."""
    return app.exec()


def hand_off(server: str, link: str | None) -> int:
    """Pass ``link`` (or "show") to the running instance. 0 if it accepted, 1 after showing why not."""
    from . import ipc
    from .ui import dialogs

    try:
        message = ipc.link_message(link) if link is not None else ipc.SHOW
    except ipc.IpcError as exc:
        dialogs.show_error(None, "Not a Nexus Mods link", f"DS3 Mod Manager was started with a link it cannot use. {exc}")
        return 1
    reply = ipc.send_message(server, message)
    if reply is None:
        dialogs.show_error(None, ALREADY_RUNNING_TITLE, ALREADY_RUNNING_TEXT)
        return 1
    if not reply.ok:
        dialogs.show_error(None, ALREADY_RUNNING_TITLE,
                           f"DS3 Mod Manager is already open, but it did not accept the request ({reply.reason}).")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from . import ipc
    from .context import load_context
    from .core.config import ConfigError
    from .ui import dialogs, theme

    args = list(sys.argv if argv is None else argv)
    app = QApplication.instance() or QApplication(args)
    app.setApplicationName("DS3 Mod Manager")
    theme.apply(app)  # before any dialog can appear
    try:
        paths = AppPaths.from_environment()
    except ConfigError as exc:
        dialogs.show_error(None, "DS3 Mod Manager cannot start", str(exc))
        return 1
    link = ipc.find_nxm_arg(args[1:])
    name = ipc.server_name(paths.data_dir)
    try:
        lock = acquire_single_instance(paths)
    except OSError as exc:
        dialogs.show_error(None, "DS3 Mod Manager cannot start", str(exc))
        return 1
    if lock is None:
        return hand_off(name, link)
    server = None
    try:
        server = ipc.InstanceServer(name)
        if not server.listen(remove_stale=True):  # we hold the lock, so a leftover endpoint is stale
            server = None  # the app still works; later launches then report "already running"
        try:
            ctx = load_context(paths)
        except (ConfigError, OSError) as exc:
            dialogs.show_error(None, "DS3 Mod Manager cannot start", str(exc))
            return 1
        from .ui.main_window import MainWindow

        window = MainWindow(ctx)
        app.aboutToQuit.connect(window.shutdown_downloads)  # also when quitting without a close event
        if server is not None:
            server.received.connect(window.handle_message)
        window.show()
        if link is not None:
            QTimer.singleShot(0, window, lambda: window.handle_link(link))  # once the window is up
        return run_event_loop(app)
    finally:
        if server is not None:
            server.close()
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
