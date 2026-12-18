"""The window's frame: the page background, the menu on the left with its pages, and the bonfire."""
from __future__ import annotations

from PySide6.QtCore import QByteArray, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QLinearGradient, QPainter, QPaintEvent, QPixmap, QShortcut
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from . import art, theme

PAGE_MARGINS = (26, 24, 30, 20)
SIDEBAR_WIDTH = 206
EMBLEM_SIZE = 64
ROW_HEIGHT = 34


class Page(QWidget):
    """Base of every page: paints the dim background, warmer while a bonfire burns on it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._warm = False

    def set_warm(self, warm: bool) -> None:
        if warm != self._warm:
            self._warm = warm
            self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 (Qt name)
        painter = QPainter(self)
        fade = QLinearGradient(self.width() * 0.35, 0, self.width(), self.height())
        fade.setColorAt(0, QColor(theme.SOOT))
        fade.setColorAt(1, QColor(theme.WARM if self._warm else theme.COOL))
        painter.fillRect(self.rect(), fade)

    def page_layout(self, title: str, *corner: QWidget) -> QVBoxLayout:
        """The standard page: its title with ``corner`` buttons to the right, and a line below."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*PAGE_MARGINS)
        top = QHBoxLayout()
        top.addWidget(theme.heading(title), 1)
        for widget in corner:
            top.addWidget(widget)
        layout.addLayout(top)
        layout.addWidget(theme.rule())
        layout.addSpacing(8)
        return layout


def section(title: str) -> tuple[QWidget, QVBoxLayout]:
    """A titled part of a page, and the layout to fill."""
    box = QWidget()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 6)
    layout.addWidget(theme.heading(title, "section"))
    return box, layout


def tidy(table: QTableWidget) -> QTableWidget:
    """The table look every page shares: no grid, quiet left-aligned headers, roomy rows."""
    table.setShowGrid(False)
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(ROW_HEIGHT)
    header = table.horizontalHeader()
    header.setHighlightSections(False)
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    return table


class NameDelegate(QStyledItemDelegate):
    """List rows with a name, and under it a small second line (the item's text after a line break)."""

    LEFT, RIGHT, TOP, GAP = 14, 8, 10, 1

    def _fonts(self, option: QStyleOptionViewItem) -> tuple[QFont, QFont]:
        return option.font, QFont(theme.BODY_FONT, theme.BODY_SIZE - 1)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802 (Qt name)
        name_font, small_font = self._fonts(option)
        height = QFontMetrics(name_font).height() + 2 * self.TOP
        if "\n" in (index.data() or ""):
            height += QFontMetrics(small_font).height() + self.GAP
        return QSize(80, height)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        row = QStyleOptionViewItem(option)
        self.initStyleOption(row, index)
        row.text = ""  # the style draws the selection, the text follows below
        row.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, row, painter, row.widget)
        name, _, below = (index.data() or "").partition("\n")
        area = option.rect.adjusted(self.LEFT, self.TOP, -self.RIGHT, 0)
        painter.save()
        for text, font, colour in zip((name, below), self._fonts(option), (theme.BONE, theme.ASH)):
            metrics = QFontMetrics(font)
            painter.setFont(font)
            painter.setPen(QColor(colour))
            line = QRect(area.left(), area.top(), area.width(), metrics.height())
            painter.drawText(line, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             metrics.elidedText(text, Qt.TextElideMode.ElideRight, line.width()))
            area.setTop(line.bottom() + 1 + self.GAP)
        painter.restore()


class PageStack(QWidget):
    """The menu on the left and the page it shows. Offers the parts of ``QTabWidget`` the window uses."""

    currentChanged = Signal(int)  # noqa: N815 (Qt name)

    def __init__(self, version: str, footer: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.menu = QListWidget()
        self.menu.setObjectName("navigation")
        self.menu.setAccessibleName("Pages")
        self.menu.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.stack = QStackedWidget()

        emblem = QLabel()
        ratio = self.devicePixelRatioF()
        picture = QPixmap.fromImage(art.render(art.estus_svg(), round(EMBLEM_SIZE * ratio)))
        picture.setDevicePixelRatio(ratio)
        emblem.setPixmap(picture)
        brand = QLabel("DS3 Mod Manager")
        brand.setObjectName("brand")
        release = theme.heading(f"Version {version}", "quiet")
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        sidebar.setFixedWidth(SIDEBAR_WIDTH)
        left = QVBoxLayout(sidebar)
        left.setContentsMargins(0, 22, 0, 14)
        for label in (emblem, brand):
            label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            left.addWidget(label)
        left.addSpacing(18)
        left.addWidget(self.menu, 1)
        release.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        left.addWidget(release)

        right = QVBoxLayout()
        right.setSpacing(0)
        right.addWidget(self.stack, 1)
        right.addWidget(footer)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(sidebar)
        layout.addLayout(right, 1)

        self.menu.currentRowChanged.connect(self._show)
        for keys, step in ((QKeySequence.StandardKey.NextChild, 1), (QKeySequence.StandardKey.PreviousChild, -1)):
            QShortcut(QKeySequence(keys), self, activated=lambda step=step: self._move(step))

    def _show(self, row: int) -> None:
        if 0 <= row < self.stack.count():
            self.stack.setCurrentIndex(row)
            self.currentChanged.emit(row)

    def _move(self, step: int) -> None:
        if self.count():
            self.setCurrentIndex((self.currentIndex() + step) % self.count())

    def addTab(self, page: QWidget, title: str) -> int:  # noqa: N802 (Qt name)
        index = self.stack.addWidget(page)
        self.menu.addItem(title)
        if index == 0:
            self.menu.setCurrentRow(0)
        return index

    def count(self) -> int:
        return self.stack.count()

    def widget(self, index: int) -> QWidget | None:
        return self.stack.widget(index)

    def indexOf(self, page: QWidget) -> int:  # noqa: N802 (Qt name)
        return self.stack.indexOf(page)

    def tabText(self, index: int) -> str:  # noqa: N802 (Qt name)
        item = self.menu.item(index)
        return item.text() if item is not None else ""

    def currentIndex(self) -> int:  # noqa: N802 (Qt name)
        return self.stack.currentIndex()

    def currentWidget(self) -> QWidget | None:  # noqa: N802 (Qt name)
        return self.stack.currentWidget()

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802 (Qt name)
        if 0 <= index < self.count():
            self.menu.setCurrentRow(index)

    def setCurrentWidget(self, page: QWidget) -> None:  # noqa: N802 (Qt name)
        self.setCurrentIndex(self.indexOf(page))


class Bonfire(QWidget):
    """Burns while the selected profile is ready to launch, and stands cold while something blocks it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pictures = {lit: QSvgRenderer(QByteArray(art.bonfire_svg(lit).encode()), self) for lit in (True, False)}
        for picture in self._pictures.values():
            picture.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self._lit = False
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.setMinimumSize(170, 152)
        self._describe()

    @property
    def lit(self) -> bool:
        return self._lit

    def set_lit(self, lit: bool) -> None:
        if lit != self._lit:
            self._lit = lit
            self._describe()
            self.update()

    def _describe(self) -> None:
        self.setAccessibleName("Bonfire lit: ready to launch" if self._lit else "Bonfire cold: not ready to launch")

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt name)
        return QSize(340, 304)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 (Qt name)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._pictures[self._lit].render(painter, self.rect().toRectF())
