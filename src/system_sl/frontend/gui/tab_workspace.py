"""Browser-style tab workspace for the main window.

Each tab owns one feature page: any number of independent Agent chats, plus
one tab each for Tasks, Daily Intel, Goals and Settings. Switching tabs keeps
every page alive, so an in-flight reply, a draft, a task selection or an
unsaved LLM form is still there when the Player comes back. Only the layout
(thread ids, tab order, active tab) is persisted; the work itself lives in the
existing conversation/task/goal stores.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial
from typing import Callable, Iterator, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QMenu,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.icons import get_icon
from system_sl.utils.tab_session import load_tab_session, save_tab_session

logger = logging.getLogger(__name__)

AGENT = "agent"
TASKS = "tasks"
INTEL = "intel"
GOALS = "goals"
SETTINGS = "settings"

_KIND_LABELS = {
    AGENT: "Agent",
    TASKS: "Tasks",
    INTEL: "Daily Intel",
    GOALS: "Goals",
    SETTINGS: "Settings",
}
_KIND_ICONS = {
    AGENT: "model",
    TASKS: "tasks",
    INTEL: "intel",
    GOALS: "goals",
    SETTINGS: "settings",
}
_TITLE_LIMIT = 40


@dataclass
class TabRecord:
    """One tab: its feature kind, page widget and (for chats) thread id."""

    kind: str
    widget: QWidget
    thread_id: str = ""
    title: str = ""


PageFactory = Callable[[str, str], QWidget]


class TabWorkspace(QWidget):
    """A closable tab bar hosting the app's feature pages."""

    tab_created = Signal(str, object)
    tab_closed = Signal(str, object)
    active_tab_changed = Signal(str, object)

    def __init__(self, page_factory: PageFactory, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._factory = page_factory
        self._pages: dict[str, QWidget] = {}

        self.tabs = QTabWidget()
        self.tabs.setObjectName("mainTabs")
        self.tabs.setTabsClosable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.setMovable(True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(self._on_current_changed)

        self._new_menu = QMenu(self)
        # QAction.triggered passes a checked bool; drop it so it is never
        # mistaken for a thread id or a settings-tab index.
        self._new_menu.addAction(
            get_icon("model"),
            "New Agent Tab",
            lambda _checked=False: self.new_agent_tab(),
        )
        self._new_menu.addSeparator()
        for kind in (TASKS, INTEL, GOALS, SETTINGS):
            self._new_menu.addAction(
                get_icon(_KIND_ICONS[kind]),
                f"Open {_KIND_LABELS[kind]}",
                lambda _checked=False, k=kind: self.open_or_focus(k),
            )

        self._add_button = QPushButton()
        self._add_button.setObjectName("newTabButton")
        self._add_button.setIcon(get_icon("add"))
        self._add_button.setFixedSize(26, 24)
        self._add_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_button.setToolTip("New tab (Ctrl+T)")
        self._add_button.setAccessibleName("New tab")
        self._add_button.clicked.connect(self._show_new_menu)
        self.tabs.setCornerWidget(self._add_button, Qt.Corner.TopRightCorner)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.tabs)

    # ----- tab access -----

    def count(self) -> int:
        return self.tabs.count()

    def current_index(self) -> int:
        return self.tabs.currentIndex()

    def _record_at(self, index: int) -> Optional[TabRecord]:
        if index < 0 or index >= self.tabs.count():
            return None
        record = self.tabs.tabBar().tabData(index)
        return record if isinstance(record, TabRecord) else None

    def _iter_records(self) -> Iterator[tuple[int, TabRecord]]:
        for index in range(self.tabs.count()):
            record = self._record_at(index)
            if record is not None:
                yield index, record

    def _index_of_widget(self, widget: QWidget) -> int:
        for index in range(self.tabs.count()):
            if self.tabs.widget(index) is widget:
                return index
        return -1

    def chat_panels(self) -> list[QWidget]:
        """Every open Agent page, in tab order."""
        return [r.widget for _, r in self._iter_records() if r.kind == AGENT]

    def active_chat_panel(self) -> Optional[QWidget]:
        record = self._record_at(self.tabs.currentIndex())
        return record.widget if record is not None and record.kind == AGENT else None

    def get_page(self, kind: str) -> Optional[QWidget]:
        """The single cached non-chat page for ``kind``, if it exists."""
        return self._pages.get(kind)

    def all_pages(self) -> list[QWidget]:
        return [self.tabs.widget(i) for i in range(self.tabs.count())]

    # ----- opening / closing -----

    @staticmethod
    def _tab_text(record: TabRecord) -> str:
        title = (record.title or "").strip()
        if not title:
            return _KIND_LABELS.get(record.kind, record.kind)
        if len(title) > _TITLE_LIMIT:
            return title[: _TITLE_LIMIT - 1].rstrip() + "…"
        return title

    def _add_page(self, record: TabRecord, *, select: bool = True) -> int:
        index = self.tabs.addTab(
            record.widget, get_icon(_KIND_ICONS[record.kind]), self._tab_text(record)
        )
        self.tabs.tabBar().setTabData(index, record)
        if select:
            self.tabs.setCurrentIndex(index)
        self._wire_page(record)
        # _wire_page may have learned the panel's thread/title; reflect it.
        self.tabs.setTabText(index, self._tab_text(record))
        self.tab_created.emit(record.kind, record.widget)
        self.save_session()
        return index

    def _wire_page(self, record: TabRecord) -> None:
        if record.kind != AGENT:
            return
        panel = record.widget
        # A fresh ChatPanel picks the active conversation in its constructor,
        # before the workspace can connect to its signals. Sync the record now
        # so two new tabs never end up owning the same thread id.
        if not record.thread_id:
            record.thread_id = str(getattr(panel, "_thread_id", "") or "")
        if not record.title and record.thread_id:
            from system_sl.chatbot.memory import get_conversation

            entry = get_conversation(record.thread_id) or {}
            record.title = (entry.get("title") or "").strip()
        if hasattr(panel, "conversation_titled"):
            panel.conversation_titled.connect(
                partial(self._on_conversation_titled, record)
            )
        if hasattr(panel, "thread_changed"):
            panel.thread_changed.connect(partial(self._on_thread_changed, record))

    def new_agent_tab(self, thread_id: str = "", title: str = "") -> QWidget:
        """Open a fresh Agent tab, or focus the tab already on ``thread_id``."""
        if thread_id:
            for _, record in self._iter_records():
                if record.kind == AGENT and record.thread_id == thread_id:
                    self.tabs.setCurrentWidget(record.widget)
                    return record.widget
        panel = self._factory(AGENT, thread_id)
        record = TabRecord(AGENT, panel, thread_id=thread_id, title=title)
        self._add_page(record)
        return panel

    def open_or_focus(
        self, kind: str, *, settings_tab: Optional[int] = None
    ) -> QWidget:
        """Focus a feature's tab, opening it once if it is not open yet."""
        if kind != AGENT and kind in self._pages:
            widget = self._pages[kind]
            index = self._index_of_widget(widget)
            if index >= 0:
                self.tabs.setCurrentIndex(index)
            else:
                self._add_page(TabRecord(kind, widget), select=True)
        else:
            widget = self._factory(kind, "")
            if kind != AGENT:
                self._pages[kind] = widget
            self._add_page(TabRecord(kind, widget))

        if kind == SETTINGS and settings_tab is not None:
            pane = self.get_page(SETTINGS)
            if pane is not None and hasattr(pane, "set_current_tab"):
                pane.set_current_tab(settings_tab)
        return widget

    def close_tab(self, index: int) -> None:
        record = self._record_at(index)
        if record is None:
            return
        widget = record.widget
        if record.kind == AGENT:
            # A tab removal does not deliver closeEvent, so stop its reply and
            # flush pending outcomes explicitly before deleting the panel.
            if hasattr(widget, "shutdown"):
                widget.shutdown()
        else:
            widget.hide()
            # Keep non-chat pages cached so reopening preserves their state;
            # only abandon background work started by their forms.
            if hasattr(widget, "shutdown_threads"):
                widget.shutdown_threads()
        self.tabs.removeTab(index)
        if record.kind == AGENT:
            widget.deleteLater()
        self.tab_closed.emit(record.kind, widget)
        self.save_session()

    def next_tab(self, step: int = 1) -> None:
        if self.tabs.count() < 2:
            return
        self.tabs.setCurrentIndex(
            (self.tabs.currentIndex() + step) % self.tabs.count()
        )

    # ----- session -----

    def save_session(self) -> None:
        session = [
            {
                "kind": record.kind,
                "thread_id": record.thread_id,
                "title": record.title,
            }
            for _, record in self._iter_records()
        ]
        save_tab_session(session, self.tabs.currentIndex())

    def restore_session(self, *, restore: bool) -> None:
        """Rebuild the saved tabs, or open a single fresh Agent tab.

        Must be called on an empty workspace.
        """
        if not restore:
            self.new_agent_tab()
            return

        session = load_tab_session()
        from system_sl.chatbot.memory import get_conversation

        for entry in session["tabs"]:
            kind = entry["kind"]
            if kind == AGENT:
                thread_id = str(entry.get("thread_id") or "")
                if thread_id and get_conversation(thread_id) is None:
                    # The conversation was deleted; do not reopen an empty tab.
                    thread_id = ""
                self.new_agent_tab(thread_id, str(entry.get("title") or ""))
            else:
                self.open_or_focus(kind)

        if not self.tabs.count():
            self.new_agent_tab()
        else:
            active = min(session["active"], self.tabs.count() - 1)
            self.tabs.setCurrentIndex(active)

    def shutdown_all(self) -> None:
        """Stop all page work and save the layout for the next launch."""
        for _, record in self._iter_records():
            if record.kind == AGENT and hasattr(record.widget, "shutdown"):
                record.widget.shutdown()
        for widget in self._pages.values():
            if hasattr(widget, "shutdown"):
                widget.shutdown()
            if hasattr(widget, "shutdown_threads"):
                widget.shutdown_threads()
        self.save_session()

    # ----- internal slots -----

    def _show_new_menu(self) -> None:
        self._new_menu.exec(
            self._add_button.mapToGlobal(self._add_button.rect().bottomLeft())
        )

    def _on_current_changed(self, index: int) -> None:
        record = self._record_at(index)
        if record is not None:
            self.active_tab_changed.emit(record.kind, record.widget)
        self.save_session()

    def _on_conversation_titled(self, record: TabRecord, title: str) -> None:
        record.title = (title or "").strip()
        index = self._index_of_widget(record.widget)
        if index >= 0:
            self.tabs.setTabText(index, self._tab_text(record))
            self.tabs.setTabToolTip(
                index,
                f"{_KIND_LABELS[AGENT]}: {record.title}" if record.title else "Agent",
            )
        self.save_session()

    def _on_thread_changed(self, record: TabRecord, thread_id: str) -> None:
        record.thread_id = thread_id
        record.title = ""
        index = self._index_of_widget(record.widget)
        if index >= 0:
            self.tabs.setTabText(index, self._tab_text(record))
        self.save_session()
