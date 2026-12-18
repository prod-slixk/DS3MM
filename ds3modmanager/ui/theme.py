"""The look of the app: ash and stone, firelight for what matters, gold lines, a book serif for names.

:func:`apply` sets it for the whole application (windows, dialogs and message boxes). Widgets pick a style by
*role*, a dynamic property (:func:`set_role`), so the pages hold no colours of their own:

``title``, ``section``, ``name``
    Headings, in the serif.
``quiet``
    Explanations and labels that should step back.
``problem``
    Something is wrong or blocked.
``ready``, ``cold``
    The line under the bonfire.
"""
from __future__ import annotations

import html

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QWidget

from .art import app_icon

SOOT = "#161817"  # window
STONE = "#1e201f"  # sidebar, panels
SLAB = "#262827"  # buttons and fields
IRON = "#3b3a35"  # borders
BONE = "#ddd5c3"  # text
ASH = "#989287"  # quiet text
EMBER = "#d96f26"  # selection, progress
FLAME = "#f4a648"  # ready, focus
GOLD = "#b79d66"  # section headings and lines
BLOOD = "#e08a76"  # problems
WARM = "#2a1e17"  # page background near a lit bonfire
COOL = "#1d2021"  # page background otherwise

SERIF = '"Palatino Linotype", "Book Antiqua", Georgia, serif'
BODY_FONT = "Segoe UI"
BODY_SIZE = 10

_EMBER_RGB = "217, 111, 38"
_BAND = (f"qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 rgba({_EMBER_RGB}, 0), stop:0.12 rgba({_EMBER_RGB}, 95), "
         f"stop:0.55 rgba({_EMBER_RGB}, 55), stop:1 rgba({_EMBER_RGB}, 0))")
_LINE = f"qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {GOLD}, stop:0.7 rgba(183, 157, 102, 60), stop:1 rgba(183, 157, 102, 0))"

STYLE = f"""
QMainWindow, QDialog, QMessageBox {{ background: {SOOT}; }}
QMessageBox QLabel {{ font-size: 10pt; }}
QToolTip {{ background: {SLAB}; color: {BONE}; border: 1px solid {GOLD}; padding: 4px; }}

QWidget#sidebar {{ background: {STONE}; border-right: 1px solid {IRON}; }}
QLabel#brand {{ font-family: {SERIF}; font-size: 15pt; }}
QLabel#offlineBanner {{ background: #2a1a17; color: #e6b5a8; border-top: 1px solid #5c2d24; padding: 7px 18px; }}
QStatusBar {{ background: {STONE}; color: {ASH}; border-top: 1px solid {IRON}; }}
QStatusBar::item {{ border: none; }}

QLabel[role="title"] {{ font-family: {SERIF}; font-size: 25pt; }}
QLabel[role="section"] {{ font-family: {SERIF}; font-size: 14pt; color: {GOLD}; }}
QLabel[role="name"] {{ font-family: {SERIF}; font-size: 14pt; }}
QLabel[role="quiet"] {{ color: {ASH}; }}
QLabel[role="problem"] {{ color: {BLOOD}; }}
QLabel[role="ready"] {{ font-family: {SERIF}; font-size: 13pt; color: {FLAME}; }}
QLabel[role="cold"] {{ font-family: {SERIF}; font-size: 13pt; color: {ASH}; }}
QLabel#thumbnail {{ background: {STONE}; border: 1px solid {IRON}; color: {ASH}; }}
QFrame#rule {{ background: {_LINE}; border: none; min-height: 1px; max-height: 1px; }}

QPushButton {{ background: {SLAB}; color: {BONE}; border: 1px solid #4a473f; border-radius: 2px; padding: 6px 15px; }}
QPushButton:hover {{ background: #30322f; border-color: {GOLD}; }}
QPushButton:pressed {{ background: {STONE}; }}
QPushButton:focus {{ border-color: {FLAME}; }}
QPushButton:disabled {{ color: #6d695f; background: {STONE}; border-color: {IRON}; }}
QPushButton#launch {{ font-family: {SERIF}; font-size: 14pt; padding: 10px 46px; color: #1b0f06; border-color: #ffc277;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #f6ac50, stop:1 #cf6420); }}
QPushButton#launch:hover {{ background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffc06c, stop:1 #de7430); }}
QPushButton#launch:focus {{ border: 2px solid #fff0cf; padding: 9px 45px; }}
QPushButton#launch:pressed {{ background: #cf6420; }}
QPushButton#launch:disabled {{ color: #7b766b; background: {SLAB}; border: 1px solid {IRON}; padding: 10px 46px; }}

QLineEdit, QPlainTextEdit, QComboBox {{ background: #111312; border: 1px solid {IRON}; border-radius: 2px; padding: 5px 7px;
    selection-background-color: {EMBER}; selection-color: #1b0f06; }}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{ border-color: {FLAME}; }}
QLineEdit:disabled, QComboBox:disabled {{ color: #6d695f; background: {STONE}; }}
QComboBox QAbstractItemView {{ background: {SLAB}; border: 1px solid {IRON}; selection-background-color: rgba({_EMBER_RGB}, 110); }}
QCheckBox {{ spacing: 8px; }}

QListWidget, QTableWidget {{ background: transparent; border: 1px solid transparent; outline: none; gridline-color: transparent;
    selection-background-color: transparent; font-size: 10pt; }}
QListWidget:focus, QTableWidget:focus {{ border-color: {IRON}; }}
QListWidget::item {{ padding: 7px 10px; }}
QListWidget::item:hover {{ background: rgba({_EMBER_RGB}, 22); }}
QListWidget::item:selected {{ background: {_BAND}; color: {BONE}; }}
QListWidget#navigation, QListWidget#profiles {{ font-family: {SERIF}; font-size: 12.5pt; }}
QListWidget#navigation::item {{ padding: 9px 18px; color: {ASH}; }}
QListWidget#navigation::item:selected {{ color: {BONE}; }}
QListWidget#navigation:focus {{ border-color: transparent; }}
QListWidget#navigation::item:selected:focus {{ color: {FLAME}; }}
QDialog QListWidget {{ background: #111312; border: 1px solid {IRON}; }}
QTableWidget::item {{ padding: 5px 8px; border-bottom: 1px solid #2c2d2b; }}
QTableWidget::item:selected {{ background: rgba({_EMBER_RGB}, 48); color: {BONE}; }}
QHeaderView {{ background: transparent; border: none; font-size: 10pt; }}
QHeaderView::section {{ background: transparent; color: {ASH}; border: none; border-bottom: 1px solid {IRON}; padding: 6px 8px; }}

QProgressBar {{ background: #111312; border: 1px solid {IRON}; border-radius: 2px; text-align: center; font-size: 9pt; }}
QProgressBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #7a3010, stop:1 #b5581c); }}
QTableWidget QProgressBar {{ margin: 3px 8px; }}

QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:hover {{ background: {IRON}; }}
QScrollBar:vertical {{ background: transparent; width: 11px; margin: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 11px; margin: 0; }}
QScrollBar::handle {{ background: #4a473f; border-radius: 3px; margin: 2px; min-width: 28px; min-height: 28px; }}
QScrollBar::handle:hover {{ background: {GOLD}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


def palette() -> QPalette:
    """Colours for everything the style sheet doesn't name (check boxes, arrows, links, placeholders)."""
    result = QPalette()
    role = QPalette.ColorRole
    for which, colour in {
        role.Window: SOOT, role.WindowText: BONE, role.Base: "#111312", role.AlternateBase: STONE, role.Text: BONE,
        role.Button: SLAB, role.ButtonText: BONE, role.BrightText: FLAME, role.ToolTipBase: SLAB, role.ToolTipText: BONE,
        role.Highlight: EMBER, role.HighlightedText: "#1b0f06", role.Link: FLAME, role.LinkVisited: GOLD,
        role.PlaceholderText: "#8a857a", role.Light: "#4a473f", role.Mid: IRON, role.Dark: "#0d0f0e", role.Shadow: "#000000",
    }.items():
        result.setColor(which, QColor(colour))
    for which in (role.WindowText, role.Text, role.ButtonText):
        result.setColor(QPalette.ColorGroup.Disabled, which, QColor("#6d695f"))
    return result


def apply(app: QApplication) -> None:
    """Style ``app``. Call it before any window or dialog is shown."""
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme"):  # Qt 6.8: also makes the Windows title bar dark
        hints.setColorScheme(Qt.ColorScheme.Dark)
    app.setStyle("Fusion")
    app.setPalette(palette())
    app.setFont(QFont(BODY_FONT, BODY_SIZE))
    app.setStyleSheet(STYLE)
    app.setWindowIcon(app_icon())


# ----- small building blocks -----


def set_role(widget: QWidget, role: str) -> None:
    """Give ``widget`` a style role, and restyle it if it is already on screen."""
    if widget.property("role") == role:
        return
    widget.setProperty("role", role)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)


def heading(text: str = "", role: str = "title") -> QLabel:
    """A heading that shows ``text`` exactly as it is (names can hold anything, also HTML)."""
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
    label.setText(text)
    set_role(label, role)
    return label


def tooltip(text: str) -> str:
    """``text`` as a tooltip that shows it literally (Qt would otherwise guess whether it is HTML)."""
    return f"<p style='white-space:pre'>{html.escape(text)}</p>"


def rule() -> QFrame:
    """The gold line under a heading that fades out to the right."""
    line = QFrame()
    line.setObjectName("rule")
    return line
