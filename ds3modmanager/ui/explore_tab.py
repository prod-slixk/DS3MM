"""Explore Nexus tab: browse and search Dark Souls III mods on Nexus Mods (read-only, no downloads).

Nothing here touches the network at construction. Requests run only on a user action (the first
time the tab is shown, Search, sort change, Previous/Next, selecting a row for its thumbnail),
one at a time per kind, off the GUI thread.

Threading: each request is a ``job`` handed to ``run_in_background`` (default :func:`run_in_thread`,
one daemon thread per request, so an in-flight request never delays app exit). The job never
touches a widget: it calls the client, then emits the result on a process-wide dispatcher QObject
whose slot runs on the GUI thread (Qt queues the signal across threads). The callback holds only a
weak reference to the tab and drops results for a destroyed tab or a superseded request
(generation counters, one for the listing and one for the thumbnail).
"""
from __future__ import annotations

import functools
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime

import shiboken6
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QImage, QImageReader, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..context import AppContext
from ..core.nexus import (
    MAX_SEARCH_LENGTH,
    PAGE_SIZE,
    ModPage,
    NexusClient,
    NexusError,
    NexusMod,
    SortOrder,
    mod_page_url,
)

Job = Callable[[], None]

COLUMNS = ("Name", "Author", "Endorsements", "Downloads", "Updated")
THUMB_WIDTH, THUMB_HEIGHT = 320, 180
MAX_IMAGE_SIDE = 8192  # refuse to decode absurd dimensions
THUMB_CACHE_SIZE = 64
AUTHOR_COLUMN_WIDTH = 110
CELL_PADDING = 28
NO_PREVIEW = "No preview"
LOADING = "Loading…"
ATTRIBUTION = "Mod data from Nexus Mods. Downloads happen on nexusmods.com."
INSTALL_HINT = "To install: open the mod on Nexus → Files → 'Mod Manager Download'."
SEARCH_PLACEHOLDER = "Search Dark Souls III mods on Nexus"
_ERROR_STYLE = "color: #b3261e;"
_SORT_ORDERS = tuple(SortOrder)


def open_url(url: str) -> bool:
    """Open ``url`` in the user's browser. Tests replace this."""
    return QDesktopServices.openUrl(QUrl(url))


def run_in_thread(job: Job) -> None:
    """Default runner: ``job`` on a new daemon thread, so a request in flight never delays app exit."""
    threading.Thread(target=job, name="nexus-request", daemon=True).start()


class _Dispatcher(QObject):
    """Runs callbacks on the GUI thread. Workers emit ``deliver``; Qt queues it across threads.

    One instance lives for the whole process, so a worker never emits on (or frees) a QObject that
    a closed tab has already destroyed.
    """

    deliver = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.deliver.connect(self._run)

    @Slot(object)
    def _run(self, callback: Callable[[], None]) -> None:
        callback()


_dispatcher: _Dispatcher | None = None


def _get_dispatcher() -> _Dispatcher:
    """The process-wide dispatcher, created on first use (on the GUI thread)."""
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = _Dispatcher()
    return _dispatcher


def _make_job(
    dispatcher: _Dispatcher,
    tab_ref: weakref.ref,
    work: Callable[[], object],
    finished: Callable[..., None],
    context: tuple,
) -> Job:
    """Wrap ``work`` for a worker thread. ``finished(tab, *context, result, error)`` later runs on the GUI thread."""

    def job() -> None:
        result: object = None
        error: str | None = None
        try:
            result = work()
        except NexusError as exc:
            error = str(exc)
        except Exception as exc:  # never let a worker fail silently
            error = f"Unexpected error while talking to Nexus Mods ({type(exc).__name__}: {exc})"[:300]

        def deliver() -> None:  # GUI thread
            tab = tab_ref()
            if tab is not None and shiboken6.isValid(tab):
                finished(tab, *context, result, error)

        try:
            dispatcher.deliver.emit(deliver)
        except RuntimeError:  # the dispatcher's C++ object is gone: the app is shutting down
            pass

    return job


def _plain_label(text: str = "", *, wrap: bool = True, selectable: bool = True) -> QLabel:
    """A QLabel that can never render HTML or follow links: API text is user-generated."""
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setOpenExternalLinks(False)
    label.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse if selectable else Qt.TextInteractionFlag.NoTextInteraction
    )
    label.setWordWrap(wrap)
    label.setText(text)
    return label


def format_date(value: datetime | None) -> str:
    """``yyyy-mm-dd`` in local time (UTC if the conversion fails), or ``unknown``."""
    if value is None:
        return "unknown"
    try:
        value = value.astimezone()
    except (OverflowError, OSError, ValueError):
        pass
    return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"


def _read_image(device: QBuffer) -> QImage | None:
    reader = QImageReader(device)
    size = reader.size()
    if size.isValid() and (size.width() > MAX_IMAGE_SIDE or size.height() > MAX_IMAGE_SIDE):
        return None
    image = reader.read()
    return None if image.isNull() else image


def decode_thumbnail(data: bytes) -> QPixmap | None:
    """Decode image bytes (GUI thread) and scale to fit the preview box; None if they aren't a sane image."""
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        return None
    image = _read_image(buffer)  # the reader is released before the buffer it reads from
    buffer.close()
    if image is None:
        return None
    return QPixmap.fromImage(image).scaled(
        THUMB_WIDTH, THUMB_HEIGHT, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
    )


class ExploreTab(QWidget):
    status = Signal(str)

    def __init__(
        self,
        ctx: AppContext,
        parent: QWidget | None = None,
        *,
        client: NexusClient | None = None,
        run_in_background: Callable[[Job], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.client = client if client is not None else NexusClient()
        self._run_in_background = run_in_background
        self._dispatcher = _get_dispatcher()
        self._requested = False  # has any listing been asked for yet (refresh() loads only the first one)
        self._listing_generation = 0
        self._thumbnail_generation = 0
        self._loading = False
        self._pending: tuple[str, SortOrder, int] | None = None
        self._page: ModPage | None = None
        self._search = ""  # query of the page on screen; Previous/Next keep using it
        self._sort = SortOrder.ENDORSEMENTS
        self._mods: list[NexusMod] = []
        self._thumbnails: OrderedDict[str, QPixmap] = OrderedDict()

        # top row
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(SEARCH_PLACEHOLDER)
        self.search_edit.setMaxLength(MAX_SEARCH_LENGTH)
        self.search_edit.setClearButtonEnabled(True)
        self.sort_box = QComboBox()
        for order in _SORT_ORDERS:
            self.sort_box.addItem(order.label)
        self.search_btn = QPushButton("Search")
        top = QHBoxLayout()
        top.addWidget(self.search_edit, 1)
        top.addWidget(self.sort_box)
        top.addWidget(self.search_btn)

        # results table (the server sorts; no client-side sorting)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionsClickable(False)
        header.setHighlightSections(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)  # Name takes the spare width
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)  # authors can be very long: elide
        header.resizeSection(1, AUTHOR_COLUMN_WIDTH)
        for column in (2, 3):  # counts: the header text is wider than the numbers
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        # Dates get an explicit width: some styles (Windows 11) pad cells more than their size hint says.
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        date_width = self.table.fontMetrics().horizontalAdvance("0000-00-00") + CELL_PADDING
        header.resizeSection(4, max(header.sectionSizeHint(4), date_width))

        # details panel
        self.thumbnail_label = _plain_label(NO_PREVIEW, wrap=False, selectable=False)
        self.thumbnail_label.setFixedSize(THUMB_WIDTH, THUMB_HEIGHT)
        self.thumbnail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail_label.setStyleSheet("QLabel { border: 1px solid palette(mid); }")
        self.name_label = _plain_label()
        font = self.name_label.font()
        font.setBold(True)
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 1.2)
        self.name_label.setFont(font)
        self.author_label = _plain_label()
        self.version_label = _plain_label()
        self.category_label = _plain_label()
        self.dates_label = _plain_label()
        self.counts_label = _plain_label()
        self.summary_label = _plain_label()
        self.summary_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.open_btn = QPushButton("Open on Nexus")
        self.install_hint_label = _plain_label(INSTALL_HINT)
        self.install_hint_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        details = QWidget()
        column = QVBoxLayout(details)
        column.addWidget(self.thumbnail_label, 0, Qt.AlignmentFlag.AlignHCenter)
        for label in (
            self.name_label,
            self.author_label,
            self.version_label,
            self.category_label,
            self.dates_label,
            self.counts_label,
            self.summary_label,
        ):
            column.addWidget(label)
        column.addWidget(self.open_btn, 0, Qt.AlignmentFlag.AlignLeft)
        column.addWidget(self.install_hint_label)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(details)
        scroll.setMinimumWidth(THUMB_WIDTH + 30)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.addWidget(self.table)
        self.splitter.addWidget(scroll)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setStretchFactor(0, 1)  # extra window width goes to the table
        self.splitter.setStretchFactor(1, 0)

        # bottom row
        self.prev_btn = QPushButton("Previous")
        self.next_btn = QPushButton("Next")
        self.count_label = _plain_label(wrap=False)
        self.message_label = _plain_label()
        bottom = QHBoxLayout()
        bottom.addWidget(self.prev_btn)
        bottom.addWidget(self.next_btn)
        bottom.addWidget(self.count_label)
        bottom.addSpacing(12)
        bottom.addWidget(self.message_label, 1)

        self.attribution_label = _plain_label(ATTRIBUTION)
        self.attribution_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        small = self.attribution_label.font()
        if small.pointSizeF() > 0:
            small.setPointSizeF(small.pointSizeF() * 0.9)
        self.attribution_label.setFont(small)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.splitter, 1)
        layout.addLayout(bottom)
        layout.addWidget(self.attribution_label)

        self.search_btn.clicked.connect(self.search)
        self.search_edit.returnPressed.connect(self.search)
        self.sort_box.currentIndexChanged.connect(self._sort_changed)
        self.prev_btn.clicked.connect(self.previous_page)
        self.next_btn.clicked.connect(self.next_page)
        self.open_btn.clicked.connect(self.open_selected)
        self.table.itemSelectionChanged.connect(self._selection_changed)

        self._show_details(None)
        self._update_paging()
        # No refresh() here: nothing may touch the network until the tab is shown.

    # ----- public actions -----

    def refresh(self) -> None:
        """Called on every switch to this tab: loads the default listing the first time only."""
        if not self._requested:
            self.search()

    def search(self) -> None:
        """Run the search in the box with the chosen sort, from the first page."""
        self._load(self.search_edit.text().strip(), self.current_sort(), 0)

    def _sort_changed(self, _index: int) -> None:
        self.search()

    def previous_page(self) -> None:
        page = self._page
        if page is not None and page.offset > 0:
            self._load(self._search, self._sort, max(0, page.offset - PAGE_SIZE))

    def next_page(self) -> None:
        page = self._page
        if page is not None and page.offset + PAGE_SIZE < page.total:
            self._load(self._search, self._sort, page.offset + PAGE_SIZE)

    def open_selected(self) -> None:
        """Open the selected mod's page. The URL is built from the mod id, never taken from the response."""
        mod = self.selected_mod()
        if mod is None:
            return
        url = mod_page_url(mod.mod_id)
        if open_url(url) is False:
            self._set_message("Couldn't open your web browser.", error=True)
            return
        self.status.emit(f"Opened {url} in your browser.")

    # ----- state -----

    def current_sort(self) -> SortOrder:
        index = self.sort_box.currentIndex()
        return _SORT_ORDERS[index] if 0 <= index < len(_SORT_ORDERS) else SortOrder.ENDORSEMENTS

    def selected_mod(self) -> NexusMod | None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        return self._mods[row] if 0 <= row < len(self._mods) else None

    def _count_text(self) -> str:
        page = self._page
        if page is None:
            return ""
        if not page.mods:
            return "No mods found"
        return f"Showing {page.offset + 1}–{page.offset + len(page.mods)} of {page.total:,}"

    def _set_message(self, text: str, *, error: bool = False) -> None:
        self.message_label.setText(text)
        self.message_label.setStyleSheet(_ERROR_STYLE if error else "")

    def _update_paging(self) -> None:
        page = self._page
        idle = not self._loading and page is not None
        self.prev_btn.setEnabled(idle and page.offset > 0)
        self.next_btn.setEnabled(idle and page.offset + PAGE_SIZE < page.total)
        self.count_label.setText(self._count_text())

    # ----- background work -----

    def _submit(self, work: Callable[[], object], finished: Callable[..., None], *context: object) -> None:
        """Run ``work()`` off the GUI thread; ``finished(self, *context, result, error)`` runs on the GUI thread."""
        job = _make_job(self._dispatcher, weakref.ref(self), work, finished, context)
        runner = self._run_in_background or run_in_thread
        try:
            runner(job)
        except Exception as exc:  # e.g. no thread could be started
            finished(self, *context, None, f"Couldn't start the request ({exc}).")

    def _load(self, search: str, sort: SortOrder, offset: int) -> None:
        request = (search, sort, offset)
        if self._loading and self._pending == request:
            return  # the same page is already on its way (double click, repeated Return)
        self._requested = True
        self._listing_generation += 1
        self._loading = True
        self._pending = request
        self._set_message(LOADING)
        self._update_paging()
        work = functools.partial(self.client.search_mods, search, sort, offset, PAGE_SIZE)
        self._submit(work, ExploreTab._listing_finished, self._listing_generation, search, sort)

    def _listing_finished(
        self, generation: int, search: str, sort: SortOrder, page: object, error: str | None
    ) -> None:
        if generation != self._listing_generation:
            return  # a newer request superseded this one
        self._loading = False
        self._pending = None
        if error is None and isinstance(page, ModPage):
            self._page, self._search, self._sort = page, search, sort
            self._fill_table(page)
            self._set_message("")
            self.status.emit(f"Nexus Mods: {self._count_text()}.")
        else:
            text = error or "Nexus Mods sent a response this app doesn't understand."
            self._set_message(text, error=True)
            self.status.emit(text)
        self._update_paging()

    def _fill_table(self, page: ModPage) -> None:
        self.table.clearSelection()  # resets the details panel and drops any pending thumbnail
        self._mods = list(page.mods)
        self.table.setRowCount(len(self._mods))
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for row, mod in enumerate(self._mods):
            cells = (
                mod.name or "(untitled)",
                mod.author or mod.uploader,
                f"{mod.endorsements:,}",
                f"{mod.downloads:,}",
                format_date(mod.updated_at),
            )
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if col in (2, 3):
                    item.setTextAlignment(right)
                self.table.setItem(row, col, item)
        self.table.scrollToTop()

    # ----- details and thumbnail -----

    def _selection_changed(self) -> None:
        mod = self.selected_mod()
        self._thumbnail_generation += 1  # any thumbnail still in flight is now stale
        self._show_details(mod)
        if mod is None or mod.thumbnail_url is None:
            return
        url = mod.thumbnail_url
        cached = self._thumbnails.get(url)
        if cached is not None:
            self._thumbnails.move_to_end(url)
            self.thumbnail_label.setPixmap(cached)
            return
        self.thumbnail_label.setText(LOADING)
        work = functools.partial(self.client.fetch_image, url)
        self._submit(work, ExploreTab._thumbnail_finished, self._thumbnail_generation, url)

    def _thumbnail_finished(self, generation: int, url: str, data: object, error: str | None) -> None:
        if generation != self._thumbnail_generation:
            return  # the user selected another mod meanwhile
        pixmap = decode_thumbnail(bytes(data)) if error is None and isinstance(data, (bytes, bytearray)) else None
        if pixmap is None:
            self.thumbnail_label.setText(NO_PREVIEW)
            return
        self._thumbnails[url] = pixmap
        while len(self._thumbnails) > THUMB_CACHE_SIZE:
            self._thumbnails.popitem(last=False)
        self.thumbnail_label.setPixmap(pixmap)

    def _show_details(self, mod: NexusMod | None) -> None:
        self.thumbnail_label.setText(NO_PREVIEW)  # also clears any pixmap
        if mod is None:
            self.name_label.setText("Select a mod to see its details.")
            for label in (
                self.author_label,
                self.version_label,
                self.category_label,
                self.dates_label,
                self.counts_label,
                self.summary_label,
            ):
                label.setText("")
            self.open_btn.setEnabled(False)
            return
        by = mod.author or mod.uploader or "unknown"
        credit = f"by {by}"
        if mod.uploader and mod.uploader != by:
            credit += f" (uploaded by {mod.uploader})"
        self.name_label.setText(mod.name or "(untitled)")
        self.author_label.setText(credit)
        self.version_label.setText(f"Version: {mod.version if mod.version not in ('', '-') else 'not given'}")
        self.category_label.setText(f"Category: {mod.category or 'none'}")
        self.dates_label.setText(f"Created {format_date(mod.created_at)}   Updated {format_date(mod.updated_at)}")
        self.counts_label.setText(f"{mod.endorsements:,} endorsements   {mod.downloads:,} downloads")
        self.summary_label.setText(mod.summary)
        self.open_btn.setEnabled(True)
