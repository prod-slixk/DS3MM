"""Tiny wrappers over QMessageBox so every tab asks and reports the same way.

Tabs call these through the module (``dialogs.confirm(...)``) so tests can replace them.
"""
from __future__ import annotations

from PySide6.QtWidgets import QMessageBox, QWidget

_YES = QMessageBox.StandardButton.Yes
_NO = QMessageBox.StandardButton.No


def confirm(parent: QWidget | None, title: str, text: str) -> bool:
    """Yes/No question. No is the default button, so Enter never confirms by accident."""
    return QMessageBox.question(parent, title, text, _YES | _NO, _NO) == _YES


def show_error(parent: QWidget | None, title: str, text: str) -> None:
    QMessageBox.critical(parent, title, text)


def show_info(parent: QWidget | None, title: str, text: str) -> None:
    QMessageBox.information(parent, title, text)
