"""Tiny wrappers over QMessageBox so every tab asks and reports the same way.

Tabs call these through the module (``dialogs.confirm(...)``) so tests can replace them. Text is
always shown as plain text: messages can contain names and paths from Nexus Mods, archives or the
registry, which must never be rendered as HTML.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox, QWidget

_YES = QMessageBox.StandardButton.Yes
_NO = QMessageBox.StandardButton.No
_OK = QMessageBox.StandardButton.Ok


def _box(parent: QWidget | None, icon: QMessageBox.Icon, title: str, text: str, buttons) -> QMessageBox:
    box = QMessageBox(icon, title, text, buttons, parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    return box


def confirm(parent: QWidget | None, title: str, text: str) -> bool:
    """Yes/No question. No is the default button, so Enter never confirms by accident."""
    box = _box(parent, QMessageBox.Icon.Question, title, text, _YES | _NO)
    box.setDefaultButton(_NO)
    box.setEscapeButton(_NO)
    box.exec()
    return box.standardButton(box.clickedButton()) == _YES


def show_error(parent: QWidget | None, title: str, text: str) -> None:
    _box(parent, QMessageBox.Icon.Critical, title, text, _OK).exec()


def show_info(parent: QWidget | None, title: str, text: str) -> None:
    _box(parent, QMessageBox.Icon.Information, title, text, _OK).exec()
