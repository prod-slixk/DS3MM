"""Entry point: ``python -m ds3modmanager.app``."""
from __future__ import annotations

import sys

from .core.config import AppPaths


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


def main(argv: list[str] | None = None) -> int:
    from PySide6.QtWidgets import QApplication

    from .context import load_context
    from .core.config import ConfigError
    from .ui import dialogs
    from .ui.main_window import MainWindow

    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("DS3 Mod Manager")
    paths = AppPaths.from_environment()
    try:
        lock = acquire_single_instance(paths)
    except OSError as exc:
        dialogs.show_error(None, "DS3 Mod Manager cannot start", str(exc))
        return 1
    if lock is None:
        dialogs.show_error(
            None,
            "Already running",
            "DS3 Mod Manager is already open. Two windows could disagree about which save is live, "
            "so only one may run at a time.",
        )
        return 1
    try:
        try:
            ctx = load_context(paths)
        except (ConfigError, OSError) as exc:
            dialogs.show_error(None, "DS3 Mod Manager cannot start", str(exc))
            return 1
        window = MainWindow(ctx)
        window.show()
        return app.exec()
    finally:
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
