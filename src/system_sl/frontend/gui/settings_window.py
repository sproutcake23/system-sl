"""Settings UI: general options and LLM settings, in tabs.

``SettingsPane`` is the embeddable widget used as a browser-style tab in the
main workspace. ``AppSettingsDialog`` keeps the same UI inside a modal dialog
for callers that still need one; both share the same LLM form and behaviour.
"""

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.chat_panel import LLMSettingsPage
from system_sl.frontend.gui.engine_settings import EngineSettingsPage
from system_sl.frontend.gui.knowledge_settings import KnowledgeSettingsPage
from system_sl.frontend.gui.local_model_settings import LocalModelSettingsPage
from system_sl.frontend.gui.notification_settings_page import NotificationSettingsPage


def _scrollable(page: QWidget) -> QScrollArea:
    """Let a settings page scroll/shrink instead of overlapping when narrow."""
    area = QScrollArea()
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setWidget(page)
    return area


class SettingsPane(QWidget):
    """The settings tabs, usable as a page of a larger tab workspace."""

    GENERAL_TAB = 0
    LLM_TAB = 1
    ENGINE_TAB = 2
    KNOWLEDGE_TAB = 3
    LOCAL_MODEL_TAB = 4
    NOTIFICATION_TAB = 5
    NEWS_TAB = 6

    llm_saved = Signal()
    engine_saved = Signal()
    knowledge_saved = Signal()
    local_model_saved = Signal()
    notification_saved = Signal()
    news_saved = Signal()
    knowledge_run_requested = Signal()
    close_requested = Signal()

    def __init__(self, general_page: QWidget, parent: Optional[QWidget] = None):
        super().__init__(parent)

        general_tab = QWidget()
        general_layout = QVBoxLayout(general_tab)
        general_layout.setContentsMargins(0, 0, 0, 0)
        general_layout.addWidget(_scrollable(general_page))

        self.llm_page = LLMSettingsPage()
        self.llm_page.saved.connect(self.llm_saved)
        self.llm_page.finished.connect(self._on_llm_finished)

        self.engine_page = EngineSettingsPage()
        self.engine_page.saved.connect(self.engine_saved)

        self.knowledge_page = KnowledgeSettingsPage()
        self.knowledge_page.saved.connect(self.knowledge_saved)
        self.knowledge_page.run_requested.connect(self.knowledge_run_requested)

        self.local_model_page = LocalModelSettingsPage()
        self.local_model_page.saved.connect(self.local_model_saved)

        self.notification_page = NotificationSettingsPage()
        self.notification_page.saved.connect(self.notification_saved)

        # Imported lazily: intel_window pulls the whole intel/feed stack, which
        # main.py deliberately avoids at startup.
        from system_sl.frontend.gui.intel_window import IntelPreferencesPage

        self.news_page = IntelPreferencesPage()
        self.news_page.preferences_changed.connect(self.news_saved)

        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        self.tabs.addTab(general_tab, "General")
        self.tabs.addTab(_scrollable(self.llm_page), "LLM")
        self.tabs.addTab(_scrollable(self.engine_page), "Goals")
        self.tabs.addTab(_scrollable(self.knowledge_page), "Knowledge")
        self.tabs.addTab(_scrollable(self.local_model_page), "Local Model")
        self.tabs.addTab(_scrollable(self.notification_page), "Notifications")
        self.tabs.addTab(_scrollable(self.news_page), "News")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tabs)

    def _on_llm_finished(self, ok: bool) -> None:
        """The LLM form's OK/Cancel closes whichever host owns this pane."""
        top = self.window()
        if isinstance(top, QDialog):
            top.accept() if ok else top.reject()
        else:
            self.close_requested.emit()

    def set_current_tab(self, index: int) -> None:
        """Show a tab, loading the LLM and Engine forms freshly on each visit."""
        self.llm_page.reload()
        self.engine_page.reload()
        self.knowledge_page.reload()
        self.local_model_page.reload()
        self.news_page.reload()
        self.tabs.setCurrentIndex(index)

    def select_llm_preset(self, preset_key: str) -> None:
        """Pre-select a provider preset in the LLM form."""
        idx = self.llm_page.preset_combo.findData(preset_key)
        if idx >= 0:
            self.llm_page.preset_combo.setCurrentIndex(idx)

    def current_tab(self) -> int:
        return self.tabs.currentIndex()

    def set_llm_available(self, available: bool) -> None:
        """Saving reloads the agent, so the LLM tab must wait out a reply."""
        self.tabs.setTabEnabled(self.LLM_TAB, available)
        self.tabs.setTabToolTip(
            self.LLM_TAB, "" if available else "Available once the reply finishes"
        )

    def shutdown_threads(self) -> None:
        """Abandon any background model fetch when the pane is closed."""
        self.llm_page.shutdown_threads()
        self.news_page.shutdown()


class AppSettingsDialog(QDialog):
    """Modal wrapper around ``SettingsPane`` (General options apply as they change)."""

    GENERAL_TAB = SettingsPane.GENERAL_TAB
    LLM_TAB = SettingsPane.LLM_TAB
    ENGINE_TAB = SettingsPane.ENGINE_TAB
    KNOWLEDGE_TAB = SettingsPane.KNOWLEDGE_TAB
    LOCAL_MODEL_TAB = SettingsPane.LOCAL_MODEL_TAB
    NOTIFICATION_TAB = SettingsPane.NOTIFICATION_TAB
    NEWS_TAB = SettingsPane.NEWS_TAB

    llm_saved = Signal()
    engine_saved = Signal()
    knowledge_saved = Signal()
    local_model_saved = Signal()
    notification_saved = Signal()
    news_saved = Signal()
    knowledge_run_requested = Signal()

    def __init__(self, general_page: QWidget, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(700, 550)

        self.pane = SettingsPane(general_page, self)
        self.pane.llm_saved.connect(self.llm_saved)
        self.pane.engine_saved.connect(self.engine_saved)
        self.pane.knowledge_saved.connect(self.knowledge_saved)
        self.pane.local_model_saved.connect(self.local_model_saved)
        self.pane.notification_saved.connect(self.notification_saved)
        self.pane.news_saved.connect(self.news_saved)
        self.pane.knowledge_run_requested.connect(self.knowledge_run_requested)

        close_box = QDialogButtonBox(QDialogButtonBox.Close)
        close_box.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self.pane, stretch=1)
        layout.addWidget(close_box)

    @property
    def llm_page(self) -> LLMSettingsPage:
        """Kept for callers/tests that reach into the LLM form directly."""
        return self.pane.llm_page

    def show_tab(self, index: int) -> None:
        """Run the window on the given tab, with the LLM form freshly loaded."""
        self.pane.set_current_tab(index)
        self.exec()

    def set_llm_available(self, available: bool) -> None:
        self.pane.set_llm_available(available)

    def done(self, result: int) -> None:
        """Abandon the LLM page's background work however the dialog closes.

        Close, Esc, accept, reject and the window's X all end here; a dialog
        closed that way does not get a closeEvent.
        """
        self.pane.shutdown_threads()
        super().done(result)
