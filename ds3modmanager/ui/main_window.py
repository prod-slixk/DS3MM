"""Main window: persistent offline-warning banner over four tabs (Explore Nexus is last)."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QMainWindow, QTabWidget, QVBoxLayout, QWidget

from ..context import AppContext
from .explore_tab import ExploreTab
from .profiles_tab import ProfilesTab
from .saves_tab import SavesTab
from .settings_tab import SettingsTab

BANNER_TEXT = "Modded profiles launch OFFLINE. Never go online on a modded save — soft-ban risk."


class MainWindow(QMainWindow):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle("DS3 Mod Manager")
        self.resize(1000, 680)

        self.banner = QLabel(BANNER_TEXT)
        self.banner.setObjectName("offlineBanner")
        self.banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.banner.setWordWrap(True)
        self.banner.setStyleSheet(
            "QLabel#offlineBanner { background: #7a1f1f; color: white; font-weight: bold; padding: 8px; }"
        )

        self.profiles_tab = ProfilesTab(ctx)
        self.saves_tab = SavesTab(ctx)
        self.settings_tab = SettingsTab(ctx)
        self.explore_tab = ExploreTab(ctx)  # no network until the tab is first shown
        self.tabs = QTabWidget()
        self.tabs.addTab(self.profiles_tab, "Profiles")
        self.tabs.addTab(self.saves_tab, "Saves")
        self.tabs.addTab(self.settings_tab, "Settings")
        self.tabs.addTab(self.explore_tab, "Explore Nexus")  # last, so existing tab indexes keep their meaning

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.banner)
        layout.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        # Tabs report through signals; the window keeps them in sync.
        for tab in (self.profiles_tab, self.saves_tab, self.settings_tab, self.explore_tab):
            tab.status.connect(self.statusBar().showMessage)
        self.profiles_tab.changed.connect(self.saves_tab.refresh)
        self.saves_tab.changed.connect(self.profiles_tab.refresh)
        self.settings_tab.settings_changed.connect(self.saves_tab.refresh)
        self.settings_tab.settings_changed.connect(self.profiles_tab.refresh)
        self.tabs.currentChanged.connect(self._refresh_current)

    def _refresh_current(self, _index: int) -> None:
        """Re-read from disk when a tab is shown (the save folder can change while the game runs).

        The Explore tab loads its first listing here, the first time it is shown, and ignores later calls.
        """
        widget = self.tabs.currentWidget()
        refresh = getattr(widget, "refresh", None)
        if callable(refresh):
            refresh()
