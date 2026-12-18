"""Entry point: ``python -m ds3modmanager.app``."""
from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    from PySide6.QtWidgets import QApplication

    from .context import load_context
    from .core.config import ConfigError
    from .ui import dialogs
    from .ui.main_window import MainWindow

    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("DS3 Mod Manager")
    try:
        ctx = load_context()
    except (ConfigError, OSError) as exc:
        dialogs.show_error(None, "DS3 Mod Manager cannot start", str(exc))
        return 1
    window = MainWindow(ctx)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
