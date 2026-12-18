"""Headless tests for the Explore Nexus tab (QT_QPA_PLATFORM=offscreen). No network, ever.

A fake client stands in for NexusClient and jobs run inline (``run_in_background=lambda job: job()``)
or are queued by a deferred runner so tests can finish them out of order. One test uses the real
daemon-thread runner to prove results come back to the GUI thread through the queued signal.
"""
from __future__ import annotations

import gc
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

pytest.importorskip("PySide6")

import shiboken6  # noqa: E402
from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QAbstractItemView, QApplication, QLabel, QMessageBox  # noqa: E402

from ds3modmanager.context import AppContext, load_context  # noqa: E402
from ds3modmanager.core.config import AppPaths  # noqa: E402
from ds3modmanager.core.nexus import MAX_SEARCH_LENGTH, PAGE_SIZE, ModPage, NexusError, NexusMod, SortOrder  # noqa: E402
from ds3modmanager.ui import dialogs, explore_tab  # noqa: E402
from ds3modmanager.ui.explore_tab import ATTRIBUTION, NO_PREVIEW, ExploreTab, format_date  # noqa: E402
from ds3modmanager.ui.explore_tab import run_in_thread as real_run_in_thread  # noqa: E402  (bound before conftest patches it)
from ds3modmanager.ui.main_window import MainWindow  # noqa: E402

THUMB = "https://staticdelivery.nexusmods.com/mods/1392/images/thumbnails/{}/{}.png"
NOON = datetime(2024, 3, 15, 12, 0, tzinfo=timezone.utc)  # same calendar date in every UTC-11..UTC+11 zone
HTML_SUMMARY = '<b>x</b><a href="https://evil.example/">click</a><img src="file:///C:/x.png">'


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def ctx(qapp, paths: AppPaths) -> AppContext:
    return load_context(paths, steam_roots=[])


def make_mod(mod_id: int, **overrides) -> NexusMod:
    values = dict(
        mod_id=mod_id,
        name=f"Mod {mod_id}",
        summary=f"Summary of mod {mod_id}",
        author=f"Author {mod_id}",
        uploader=f"uploader{mod_id}",
        version="1.0",
        category="Utilities",
        endorsements=1000 + mod_id,
        downloads=250000 + mod_id,
        created_at=NOON,
        updated_at=NOON,
        thumbnail_url=THUMB.format(mod_id, mod_id),
    )
    values.update(overrides)
    return NexusMod(**values)


def png_bytes(width: int = 64, height: int = 36) -> bytes:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("darkred"))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    buffer.close()
    return bytes(data)


@dataclass
class FakeClient:
    """Records every call. Pages are generated: ``total`` mods, ids offset+1.., or ``mods`` for page one."""

    total: int = 45
    mods: tuple[NexusMod, ...] | None = None
    error: BaseException | None = None
    images: dict[str, bytes] = field(default_factory=dict)
    image_error: BaseException | None = None
    searches: list[tuple] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    threads: list[threading.Thread] = field(default_factory=list)

    def search_mods(self, search="", sort=SortOrder.ENDORSEMENTS, offset=0, count=PAGE_SIZE) -> ModPage:
        self.searches.append((search, sort, offset, count))
        self.threads.append(threading.current_thread())
        if self.error is not None:
            raise self.error
        if self.mods is not None:
            return ModPage(mods=self.mods, total=len(self.mods), offset=offset)
        n = max(0, min(count, self.total - offset))
        return ModPage(mods=tuple(make_mod(offset + i + 1) for i in range(n)), total=self.total, offset=offset)

    def fetch_image(self, url: str) -> bytes:
        self.fetched.append(url)
        if self.image_error is not None:
            raise self.image_error
        return self.images.get(url, b"not an image at all")


class Deferred:
    """A runner that queues jobs so a test decides when (and in which order) they finish."""

    def __init__(self) -> None:
        self.jobs: list = []

    def __call__(self, job) -> None:
        self.jobs.append(job)

    def run(self, index: int) -> None:
        self.jobs[index]()


def inline(job) -> None:
    job()


@pytest.fixture
def recorder(monkeypatch):
    """Records open_url calls and any modal dialog; status messages are collected per tab."""
    rec = {"opened": [], "modals": []}
    monkeypatch.setattr(explore_tab, "open_url", lambda url: rec["opened"].append(url))
    for name in ("show_error", "show_info", "confirm"):
        monkeypatch.setattr(dialogs, name, lambda *a, _n=name: rec["modals"].append((_n, a)))
    for name in ("critical", "warning", "information", "question"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, _n=name: rec["modals"].append((_n, a))))
    return rec


def make_tab(ctx: AppContext, client: FakeClient, runner=inline) -> tuple[ExploreTab, list[str]]:
    tab = ExploreTab(ctx, client=client, run_in_background=runner)
    statuses: list[str] = []
    tab.status.connect(statuses.append)
    return tab, statuses


def names_in_table(tab: ExploreTab) -> list[str]:
    return [tab.table.item(row, 0).text() for row in range(tab.table.rowCount())]


# ----- no network until asked -----


def test_construction_makes_no_request(ctx: AppContext) -> None:
    client = FakeClient()
    tab, _ = make_tab(ctx, client)
    assert client.searches == [] and client.fetched == []
    assert tab.table.rowCount() == 0
    assert not tab.prev_btn.isEnabled() and not tab.next_btn.isEnabled()
    assert not tab.open_btn.isEnabled()


def test_first_refresh_loads_the_default_page_and_later_refreshes_do_nothing(ctx: AppContext) -> None:
    client = FakeClient()
    tab, _ = make_tab(ctx, client)
    tab.refresh()
    assert client.searches == [("", SortOrder.ENDORSEMENTS, 0, PAGE_SIZE)]
    assert names_in_table(tab)[:2] == ["Mod 1", "Mod 2"] and tab.table.rowCount() == PAGE_SIZE
    tab.refresh()
    tab.refresh()
    assert len(client.searches) == 1


def test_refresh_after_a_user_search_does_not_replace_it(ctx: AppContext) -> None:
    client = FakeClient()
    tab, _ = make_tab(ctx, client)
    tab.search_edit.setText("seamless")
    tab.search()
    tab.refresh()
    assert [s[0] for s in client.searches] == ["seamless"]


def test_main_window_construction_makes_no_request_and_the_tab_loads_once(ctx: AppContext, monkeypatch) -> None:
    client = FakeClient()
    monkeypatch.setattr(explore_tab, "NexusClient", lambda *a, **k: client)
    win = MainWindow(ctx)
    assert client.searches == []
    explore = win.tabs.indexOf(win.explore_tab)
    win.tabs.setCurrentIndex(explore)
    assert len(client.searches) == 1
    win.tabs.setCurrentIndex(0)
    win.tabs.setCurrentIndex(explore)
    assert len(client.searches) == 1


def test_main_window_tab_order(ctx: AppContext) -> None:
    """Downloads added a Mods tab; the order is now Profiles, Mods, Explore Nexus, Saves, Settings."""
    win = MainWindow(ctx)
    assert [win.tabs.tabText(i) for i in range(win.tabs.count())] == [
        "Profiles", "Mods", "Explore Nexus", "Saves", "Settings"
    ]
    assert [win.tabs.widget(i) for i in range(win.tabs.count())] == [
        win.profiles_tab, win.mods_tab, win.explore_tab, win.saves_tab, win.settings_tab
    ]


def test_explore_status_reaches_the_status_bar(ctx: AppContext) -> None:
    win = MainWindow(ctx)
    win.explore_tab.status.emit("from explore")
    assert win.statusBar().currentMessage() == "from explore"


def test_no_timers_are_created(ctx: AppContext) -> None:
    tab, _ = make_tab(ctx, FakeClient())
    tab.refresh()
    assert tab.findChildren(QTimer) == []


# ----- search, sort, paging -----


def test_search_passes_text_and_sort(ctx: AppContext) -> None:
    client = FakeClient()
    tab, _ = make_tab(ctx, client)
    tab.search_edit.setText("  seamless co-op ")
    tab.sort_box.blockSignals(True)
    tab.sort_box.setCurrentIndex(list(SortOrder).index(SortOrder.DOWNLOADS))
    tab.sort_box.blockSignals(False)
    tab.search_btn.click()
    assert client.searches[-1] == ("seamless co-op", SortOrder.DOWNLOADS, 0, PAGE_SIZE)


def test_return_in_the_search_box_searches(ctx: AppContext) -> None:
    client = FakeClient()
    tab, _ = make_tab(ctx, client)
    tab.search_edit.setText("cinders")
    tab.search_edit.returnPressed.emit()
    assert client.searches[-1][0] == "cinders"


def test_search_box_is_capped(ctx: AppContext) -> None:
    tab, _ = make_tab(ctx, FakeClient())
    assert tab.search_edit.maxLength() == MAX_SEARCH_LENGTH
    assert tab.search_edit.placeholderText() == "Search Dark Souls III mods on Nexus"


def test_sort_labels_and_sort_change_refetches_from_the_first_page(ctx: AppContext) -> None:
    client = FakeClient()
    tab, _ = make_tab(ctx, client)
    assert [tab.sort_box.itemText(i) for i in range(tab.sort_box.count())] == [
        "Most endorsed", "Most downloaded", "Recently updated", "Newest"
    ]
    tab.refresh()
    tab.next_btn.click()
    tab.search_edit.setText("ash")
    tab.sort_box.setCurrentIndex(list(SortOrder).index(SortOrder.NEWEST))
    assert client.searches[-1] == ("ash", SortOrder.NEWEST, 0, PAGE_SIZE)


def test_next_and_previous_move_by_a_page_and_enable_correctly(ctx: AppContext) -> None:
    client = FakeClient(total=45)
    tab, _ = make_tab(ctx, client)
    tab.refresh()
    assert tab.count_label.text() == "Showing 1–20 of 45"
    assert not tab.prev_btn.isEnabled() and tab.next_btn.isEnabled()

    tab.next_btn.click()
    assert client.searches[-1][2] == 20
    assert tab.count_label.text() == "Showing 21–40 of 45"
    assert tab.prev_btn.isEnabled() and tab.next_btn.isEnabled()

    tab.next_btn.click()
    assert client.searches[-1][2] == 40
    assert tab.count_label.text() == "Showing 41–45 of 45"
    assert tab.table.rowCount() == 5
    assert tab.prev_btn.isEnabled() and not tab.next_btn.isEnabled()

    tab.prev_btn.click()
    assert client.searches[-1][2] == 20
    assert tab.count_label.text() == "Showing 21–40 of 45"


def test_count_uses_thousands_separators(ctx: AppContext) -> None:
    client = FakeClient(total=1650)
    tab, _ = make_tab(ctx, client)
    tab.refresh()
    tab.next_btn.click()
    assert tab.count_label.text() == "Showing 21–40 of 1,650"
    assert tab.table.item(0, 2).text() == "1,021"  # endorsements of mod 21
    assert tab.table.item(0, 3).text() == "250,021"


def test_paging_keeps_the_search_that_is_on_screen(ctx: AppContext) -> None:
    client = FakeClient(total=45)
    tab, _ = make_tab(ctx, client)
    tab.search_edit.setText("ash")
    tab.search()
    tab.search_edit.setText("typed but not searched")
    tab.next_btn.click()
    assert client.searches[-1] == ("ash", SortOrder.ENDORSEMENTS, 20, PAGE_SIZE)


def test_empty_result_says_no_mods_found(ctx: AppContext) -> None:
    tab, _ = make_tab(ctx, FakeClient(total=0))
    tab.search()
    assert tab.count_label.text() == "No mods found"
    assert tab.table.rowCount() == 0
    assert not tab.prev_btn.isEnabled() and not tab.next_btn.isEnabled()


def test_table_is_read_only_single_row_and_unsorted(ctx: AppContext) -> None:
    tab, _ = make_tab(ctx, FakeClient())
    tab.refresh()
    assert [tab.table.horizontalHeaderItem(c).text() for c in range(5)] == [
        "Name", "Author", "Endorsements", "Downloads", "Updated"
    ]
    assert tab.table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    assert tab.table.selectionMode() == QAbstractItemView.SelectionMode.SingleSelection
    assert tab.table.selectionBehavior() == QAbstractItemView.SelectionBehavior.SelectRows
    assert not tab.table.isSortingEnabled()
    assert tab.table.item(0, 4).text() == "2024-03-15"


def test_loading_disables_paging_but_not_search(ctx: AppContext) -> None:
    client = FakeClient(total=45)
    runner = Deferred()
    tab, _ = make_tab(ctx, client, runner)
    tab.refresh()
    runner.run(0)
    tab.next_btn.click()
    assert tab.message_label.text() == "Loading…"
    assert not tab.prev_btn.isEnabled() and not tab.next_btn.isEnabled()
    assert tab.search_btn.isEnabled() and tab.search_edit.isEnabled()
    runner.run(1)
    assert tab.message_label.text() == ""
    assert tab.prev_btn.isEnabled() and tab.next_btn.isEnabled()


def test_a_repeated_identical_request_while_loading_is_not_sent_twice(ctx: AppContext) -> None:
    runner = Deferred()
    tab, _ = make_tab(ctx, FakeClient(), runner)
    tab.search_edit.setText("ash")
    tab.search()
    tab.search()
    tab.search_edit.returnPressed.emit()
    assert len(runner.jobs) == 1


def test_a_stale_listing_is_ignored(ctx: AppContext) -> None:
    client = FakeClient()
    runner = Deferred()
    tab, _ = make_tab(ctx, client, runner)
    client_pages = {"old": (make_mod(1, name="Old result"),), "new": (make_mod(2, name="New result"),)}

    def search_mods(search="", sort=SortOrder.ENDORSEMENTS, offset=0, count=PAGE_SIZE):
        client.searches.append((search, sort, offset, count))
        return ModPage(mods=client_pages[search], total=1, offset=0)

    client.search_mods = search_mods  # type: ignore[method-assign]
    tab.search_edit.setText("old")
    tab.search()
    tab.search_edit.setText("new")
    tab.search()
    runner.run(1)  # the newer search finishes first
    runner.run(0)  # then the older one
    assert names_in_table(tab) == ["New result"]
    assert tab.message_label.text() == ""


# ----- details, security, open on Nexus -----


def test_selecting_a_row_fills_the_details(ctx: AppContext) -> None:
    mod = make_mod(310, name="Cinders", author="Vawser", uploader="Vawser", version="-",
                   category="Gameplay Changes", endorsements=30959, downloads=2102705)
    tab, _ = make_tab(ctx, FakeClient(mods=(mod,)))
    tab.search()
    tab.table.selectRow(0)
    assert tab.selected_mod() == mod
    assert tab.name_label.text() == "Cinders"
    assert tab.author_label.text() == "by Vawser"
    assert tab.version_label.text() == "Version: not given"
    assert tab.category_label.text() == "Category: Gameplay Changes"
    assert tab.counts_label.text() == "30,959 endorsements   2,102,705 downloads"
    assert tab.dates_label.text() == "Created 2024-03-15   Updated 2024-03-15"
    assert tab.summary_label.text() == "Summary of mod 310"
    assert tab.summary_label.wordWrap()
    assert tab.open_btn.isEnabled()


def test_author_and_uploader_are_both_shown_when_different(ctx: AppContext) -> None:
    tab, _ = make_tab(ctx, FakeClient(mods=(make_mod(1, author="", uploader="up"), make_mod(2))))
    tab.search()
    tab.table.selectRow(0)
    assert tab.author_label.text() == "by up"
    tab.table.selectRow(1)
    assert tab.author_label.text() == "by Author 2 (uploaded by uploader2)"


def test_html_in_api_text_is_shown_literally(ctx: AppContext) -> None:
    mod = make_mod(7, name="<i>Name</i>", author="<b>bold</b>", summary=HTML_SUMMARY)
    tab, _ = make_tab(ctx, FakeClient(mods=(mod,)))
    tab.search()
    tab.table.selectRow(0)
    assert tab.summary_label.textFormat() == Qt.TextFormat.PlainText
    assert tab.summary_label.text() == HTML_SUMMARY
    assert tab.name_label.text() == "<i>Name</i>"
    assert tab.table.item(0, 0).text() == "<i>Name</i>"
    for label in tab.findChildren(QLabel):
        assert label.textFormat() == Qt.TextFormat.PlainText, label.text()
        assert not label.openExternalLinks()
        assert not label.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByMouse
        assert not label.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByKeyboard


def test_open_on_nexus_opens_only_the_url_built_from_the_mod_id(ctx: AppContext, recorder) -> None:
    mod = make_mod(1895, summary="see https://evil.example/", thumbnail_url=None)
    tab, statuses = make_tab(ctx, FakeClient(mods=(mod,)))
    tab.search()
    assert not tab.open_btn.isEnabled()
    tab.table.selectRow(0)
    tab.open_btn.click()
    assert recorder["opened"] == ["https://www.nexusmods.com/darksouls3/mods/1895"]
    assert statuses[-1] == "Opened https://www.nexusmods.com/darksouls3/mods/1895 in your browser."


def test_open_on_nexus_reports_a_browser_failure(ctx: AppContext, monkeypatch) -> None:
    monkeypatch.setattr(explore_tab, "open_url", lambda url: False)
    tab, _ = make_tab(ctx, FakeClient(mods=(make_mod(5),)))
    tab.search()
    tab.table.selectRow(0)
    tab.open_btn.click()
    assert tab.message_label.text() == "Couldn't open your web browser."


def test_attribution_is_shown(ctx: AppContext) -> None:
    tab, _ = make_tab(ctx, FakeClient())
    assert tab.attribution_label.text() == ATTRIBUTION == "Mod data from Nexus Mods. Downloads happen on nexusmods.com."


# ----- errors -----


def test_nexus_error_shows_inline_and_in_status_without_a_modal(ctx: AppContext, recorder) -> None:
    client = FakeClient(error=NexusError("Couldn't reach Nexus Mods. Check your internet connection."))
    tab, statuses = make_tab(ctx, client)
    tab.refresh()
    assert tab.message_label.text() == "Couldn't reach Nexus Mods. Check your internet connection."
    assert statuses == ["Couldn't reach Nexus Mods. Check your internet connection."]
    assert recorder["modals"] == []


def test_unexpected_worker_exception_is_reported_not_lost(ctx: AppContext, recorder) -> None:
    tab, statuses = make_tab(ctx, FakeClient(error=KeyError("boom")))
    tab.search()
    assert "Unexpected error" in tab.message_label.text() and "KeyError" in tab.message_label.text()
    assert statuses and "KeyError" in statuses[-1]
    assert recorder["modals"] == []


def test_an_error_keeps_the_previous_results_and_paging(ctx: AppContext) -> None:
    client = FakeClient(total=45)
    tab, _ = make_tab(ctx, client)
    tab.refresh()
    client.error = NexusError("Nexus Mods is rate limiting requests right now. Please try again later.")
    tab.next_btn.click()
    assert tab.message_label.text().startswith("Nexus Mods is rate limiting")
    assert tab.count_label.text() == "Showing 1–20 of 45"
    assert tab.next_btn.isEnabled()


def test_a_runner_that_cannot_start_is_reported(ctx: AppContext) -> None:
    def broken_runner(job):
        raise RuntimeError("can't start new thread")

    tab, statuses = make_tab(ctx, FakeClient(), broken_runner)
    tab.search()
    assert "Couldn't start the request" in tab.message_label.text()
    assert tab.search_btn.isEnabled()


# ----- thumbnails -----


def test_thumbnail_is_fetched_only_through_fetch_image_and_shown(ctx: AppContext) -> None:
    mod = make_mod(3)
    client = FakeClient(mods=(mod, make_mod(4, thumbnail_url=None)), images={mod.thumbnail_url: png_bytes(640, 360)})
    tab, _ = make_tab(ctx, client)
    tab.search()
    assert client.fetched == []  # listing a page never prefetches thumbnails
    tab.table.selectRow(0)
    assert client.fetched == [mod.thumbnail_url]
    pixmap = tab.thumbnail_label.pixmap()
    assert not pixmap.isNull()
    assert (pixmap.width(), pixmap.height()) == (320, 180)
    tab.table.selectRow(1)  # no thumbnail URL: nothing fetched
    assert client.fetched == [mod.thumbnail_url]
    assert tab.thumbnail_label.text() == NO_PREVIEW


def test_reselecting_a_mod_reuses_its_thumbnail(ctx: AppContext) -> None:
    first, second = make_mod(1), make_mod(2)
    client = FakeClient(mods=(first, second), images={first.thumbnail_url: png_bytes(), second.thumbnail_url: png_bytes()})
    tab, _ = make_tab(ctx, client)
    tab.search()
    tab.table.selectRow(0)
    tab.table.selectRow(1)
    tab.table.selectRow(0)
    assert client.fetched == [first.thumbnail_url, second.thumbnail_url]
    assert not tab.thumbnail_label.pixmap().isNull()


def test_bad_image_bytes_show_no_preview(ctx: AppContext) -> None:
    mod = make_mod(9)
    client = FakeClient(mods=(mod,), images={mod.thumbnail_url: b"\x89PNG\r\n\x1a\n definitely broken"})
    tab, statuses = make_tab(ctx, client)
    tab.search()
    tab.table.selectRow(0)
    assert tab.thumbnail_label.text() == NO_PREVIEW
    assert tab.thumbnail_label.pixmap().isNull()


def test_thumbnail_errors_show_no_preview_quietly(ctx: AppContext, recorder) -> None:
    client = FakeClient(mods=(make_mod(9),), image_error=NexusError("The preview image is too large to show."))
    tab, _ = make_tab(ctx, client)
    tab.search()
    tab.table.selectRow(0)
    assert tab.thumbnail_label.text() == NO_PREVIEW
    assert recorder["modals"] == []


def test_a_stale_thumbnail_is_ignored(ctx: AppContext) -> None:
    first, second = make_mod(1), make_mod(2)
    client = FakeClient(mods=(first, second), images={first.thumbnail_url: png_bytes(), second.thumbnail_url: b"junk"})
    runner = Deferred()
    tab, _ = make_tab(ctx, client, runner)
    tab.search()
    runner.run(0)  # the listing
    tab.table.selectRow(0)
    tab.table.selectRow(1)
    runner.run(2)  # second mod's (bad) image arrives first
    runner.run(1)  # first mod's good image arrives late and must be ignored
    assert tab.selected_mod() == second
    assert tab.thumbnail_label.text() == NO_PREVIEW
    assert tab.thumbnail_label.pixmap().isNull()


def test_a_new_listing_drops_a_pending_thumbnail(ctx: AppContext) -> None:
    mod = make_mod(1)
    client = FakeClient(mods=(mod,), images={mod.thumbnail_url: png_bytes()})
    runner = Deferred()
    tab, _ = make_tab(ctx, client, runner)
    tab.search()
    runner.run(0)
    tab.table.selectRow(0)
    tab.search_edit.setText("other")
    tab.search()
    runner.run(2)  # new listing
    runner.run(1)  # old thumbnail
    assert tab.selected_mod() is None
    assert tab.thumbnail_label.pixmap().isNull()


# ----- lifetime and threads -----


def test_results_for_a_destroyed_tab_are_dropped_without_crashing(ctx: AppContext) -> None:
    client = FakeClient()
    runner = Deferred()
    tab, _ = make_tab(ctx, client, runner)
    tab.search()
    shiboken6.delete(tab)  # the C++ widget is gone, the Python wrapper is not
    runner.run(0)  # must not raise
    assert len(client.searches) == 1


def test_results_for_a_collected_tab_are_dropped_without_crashing(ctx: AppContext) -> None:
    runner = Deferred()
    tab = ExploreTab(ctx, client=FakeClient(), run_in_background=runner)
    tab.search()
    del tab
    gc.collect()
    runner.run(0)  # must not raise


def test_real_worker_thread_delivers_on_the_gui_thread(ctx: AppContext) -> None:
    client = FakeClient(total=3)
    tab, statuses = make_tab(ctx, client, real_run_in_thread)
    tab.refresh()
    deadline = time.monotonic() + 10
    while tab.table.rowCount() == 0 and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)
    assert names_in_table(tab) == ["Mod 1", "Mod 2", "Mod 3"]
    worker = client.threads[0]
    assert worker is not threading.main_thread() and worker.daemon
    assert statuses == ["Nexus Mods: Showing 1–3 of 3."]


def test_default_runner_uses_a_daemon_thread() -> None:
    seen: list[threading.Thread] = []
    done = threading.Event()

    def job() -> None:
        seen.append(threading.current_thread())
        done.set()

    real_run_in_thread(job)
    assert done.wait(5)
    assert seen[0] is not threading.main_thread() and seen[0].daemon


def test_format_date() -> None:
    assert format_date(None) == "unknown"
    assert format_date(NOON) == "2024-03-15"
