"""Browser-style tab workspace for the main window.

Each tab owns one feature page: any number of independent Agent chats, plus
one tab each for Tasks, Daily Intel, Goals and Settings. Switching tabs keeps
every page alive, so an in-flight reply, a draft, a task selection or an
unsaved LLM form is still there when the Player comes back. Tabs can also be
dragged out into their own windows to work side by side, and reattached.

Only the layout (tab order, thread ids, detached windows, active tab) is
persisted; the work itself lives in the existing conversation/task/goal stores.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial
from typing import Callable, Iterator, Optional

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QTabBar,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import get_current_theme_tokens
from system_sl.utils.tab_session import load_tab_session, save_tab_session

logger = logging.getLogger(__name__)

AGENT = "agent"
TASKS = "tasks"
INTEL = "intel"
ACTIVITY = "activity"
GOALS = "goals"
SETTINGS = "settings"

_KIND_LABELS = {
    AGENT: "Agent",
    TASKS: "Tasks",
    INTEL: "Daily Intel",
    ACTIVITY: "Activity",
    GOALS: "Goals",
    SETTINGS: "Settings",
}
_KIND_ICONS = {
    AGENT: "model",
    TASKS: "tasks",
    INTEL: "intel",
    ACTIVITY: "activity",
    GOALS: "goals",
    SETTINGS: "settings",
}
_TITLE_LIMIT = 40
_RECENT_LIMIT = 10
# Drag must leave the tab strip by this many pixels to tear the tab off.
_TEAR_OFF_MARGIN = 10


class _TabCloseButton(QToolButton):
    """Theme-coloured qtawesome close button for a tab.

    Resolves the tab by its page widget instead of a captured index, so tabs
    that are reordered or dragged out still close the right page.
    """

    def __init__(self, workspace: TabWorkspace, page: QWidget):
        super().__init__()
        self.setObjectName("tabClose")
        self.setIcon(get_icon("close", size=12))
        self.setFixedSize(16, 16)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Close tab")
        self.setAccessibleName("Close tab")
        self.setAutoRaise(True)
        self._workspace = workspace
        self._page = page
        self.clicked.connect(self._close_tab)

    def _close_tab(self, _checked: bool = False) -> None:
        index = self._workspace._index_of_widget(self._page)
        if index >= 0:
            self._workspace.close_tab(index)


class TabBar(QTabBar):
    """Tab bar with an inline "+" button, permanent Agent toggle, and drag-to-detach support.

    QTabWidget has no API for placing a widget between tabs, so the buttons are
    painted directly into the bar just after the last tab. Dragging a tab
    within the strip still reorders it; dragging it out of the strip requests
    a separate window instead.
    """

    addRequested = Signal()
    tabDetachRequested = Signal(int)
    agentToggled = Signal(bool)

    _ADD_WIDTH = 22
    _ADD_MARGIN = 6
    _AGENT_BTN_WIDTH = 80

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setMouseTracking(True)
        # Reordering and tear-off are handled here rather than by QTabBar's
        # QDrag, whose nested loop would swallow the drag-out gesture.
        self.setMovable(False)
        self._drag_index = -1
        self._drag_origin: Optional[QPoint] = None
        self._detaching = False
        self._hover_add = False
        self._hover_agent = False
        self._agent_visible = True

    def tabSizeHint(self, index: int) -> QSize:
        size = super().tabSizeHint(index)
        if index == self.count() - 1:
            # Reserve room for the painted "+" button and Agent button after the last tab.
            size.setWidth(size.width() + self._ADD_WIDTH + self._AGENT_BTN_WIDTH + 2 * self._ADD_MARGIN)
        return size

    def _add_rect(self) -> QRect:
        x = self.tabRect(self.count() - 1).right() + self._ADD_MARGIN if self.count() else self._ADD_MARGIN
        height = min(self._ADD_WIDTH, self.height() - 4)
        if height <= 0:
            return QRect()
        return QRect(x, (self.height() - height) // 2, self._ADD_WIDTH, height)

    def _agent_rect(self) -> QRect:
        add_rect = self._add_rect()
        x = add_rect.right() + self._ADD_MARGIN
        height = min(self._ADD_WIDTH, self.height() - 4)
        if height <= 0:
            return QRect()
        return QRect(x, (self.height() - height) // 2, self._AGENT_BTN_WIDTH, height)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        rect = self._add_rect()
        if rect.isEmpty():
            return
        tokens = get_current_theme_tokens()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Draw "+" button
        background = tokens.get(
            "sys_color_primary_soft" if self._hover_add else "sys_color_surface",
            "#5b9bf8" if self._hover_add else "#0c0e12",
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(self._add_rect(), 8, 8)
        painter.setPen(
            QPen(
                QColor(
                    tokens.get(
                        "sys_color_text_highlight" if self._hover_add else "sys_color_text_muted",
                        "#8db8fb" if self._hover_add else "#687385",
                    )
                )
            )
        )
        center = self._add_rect().center()
        arm = 5
        painter.drawLine(
            QPoint(center.x() - arm, center.y()), QPoint(center.x() + arm, center.y())
        )
        painter.drawLine(
            QPoint(center.x(), center.y() - arm), QPoint(center.x(), center.y() + arm)
        )

        # Draw Agent toggle button
        agent_rect = self._agent_rect()
        if not agent_rect.isEmpty():
            bg_color = tokens.get(
                "sys_color_primary_soft" if self._hover_agent else "sys_color_surface",
                "#5b9bf8" if self._hover_agent else "#0c0e12",
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(bg_color))
            painter.drawRoundedRect(agent_rect, 8, 8)
            painter.setPen(
                QPen(
                    QColor(
                        tokens.get(
                            "sys_color_text_highlight" if self._hover_agent else "sys_color_text_main",
                            "#ffffff" if self._hover_agent else "#eaf7f7",
                        )
                    )
                )
            )
            text = "Hide Agent" if self._agent_visible else "Show Agent"
            painter.drawText(agent_rect, Qt.AlignmentFlag.AlignCenter, text)

        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._add_rect().contains(
            event.position().toPoint()
        ):
            self.addRequested.emit()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._agent_rect().contains(
            event.position().toPoint()
        ):
            self._agent_visible = not self._agent_visible
            self.agentToggled.emit(self._agent_visible)
            self.update(self._agent_rect())
            return
        self._drag_index = -1
        self._drag_origin = None
        if event.button() == Qt.MouseButton.LeftButton:
            index = self.tabAt(event.position().toPoint())
            if index >= 0:
                self._drag_index = index
                self._drag_origin = event.globalPosition().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        add_rect = self._add_rect()
        hovered = add_rect.contains(event.position().toPoint())
        if hovered != self._hover_add:
            self._hover_add = hovered
            self.update(add_rect)

        agent_rect = self._agent_rect()
        agent_hovered = agent_rect.contains(event.position().toPoint())
        if agent_hovered != self._hover_agent:
            self._hover_agent = agent_hovered
            self.update(agent_rect)

        if (
            not self._detaching
            and self._drag_index >= 0
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            local = self.mapFromGlobal(event.globalPosition().toPoint())
            if (
                local.y() < -_TEAR_OFF_MARGIN
                or local.y() > self.height() + _TEAR_OFF_MARGIN
            ):
                # Dragged out of the tab strip: open it in its own window.
                self._detaching = True
                self.tabDetachRequested.emit(self._drag_index)
                self._drag_index = -1
                return
            target = self.tabAt(event.position().toPoint())
            if target >= 0 and target != self._drag_index:
                self.moveTab(self._drag_index, target)
                self._drag_index = target
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_index = -1
        self._drag_origin = None
        self._detaching = False
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_add:
            self._hover_add = False
            self.update(self._add_rect())
        if self._hover_agent:
            self._hover_agent = False
            self.update(self._agent_rect())
        super().leaveEvent(event)


class DetachedTabWindow(QWidget):
    """A tab opened into its own top-level window."""

    closed = Signal()
    attachRequested = Signal()

    def __init__(self, title: str, kind: str):
        # No parent: a parented QWidget is drawn *inside* its parent instead of
        # becoming a draggable window of its own.
        super().__init__(None, Qt.WindowType.Window)
        self.setWindowTitle(title or _KIND_LABELS.get(kind, kind))
        self.setWindowIcon(get_icon(_KIND_ICONS[kind]))
        self.setWindowModality(Qt.WindowModality.NonModal)
        # The workspace handles close itself (to remember the tab), so Qt must
        # not delete the window out from under it.
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setMinimumSize(QSize(420, 320))
        self.resize(900, 640)
        self._docking = False
        self._page: Optional[QWidget] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        header = QHBoxLayout()
        header.setContentsMargins(8, 4, 8, 4)
        self.title_label = QLabel(self.windowTitle())
        self.title_label.setObjectName("detachedTitle")
        header.addWidget(self.title_label, stretch=1)

        attach_button = QPushButton("Attach to main window")
        attach_button.setIcon(get_icon("sidebar_collapse"))
        attach_button.setToolTip("Move this tab back into the main window")
        attach_button.clicked.connect(self.attachRequested)
        header.addWidget(attach_button)
        root.addLayout(header)

    def set_page(self, widget: QWidget) -> None:
        if self._page is not None:
            self.layout().removeWidget(self._page)
        self._page = widget
        widget.setParent(self)
        self.layout().addWidget(widget, stretch=1)
        widget.show()

    def take_page(self) -> Optional[QWidget]:
        page = self._page
        self._page = None
        if page is not None:
            self.layout().removeWidget(page)
        return page

    def set_title(self, title: str) -> None:
        self.setWindowTitle(title)
        self.title_label.setText(title)

    def closeEvent(self, event) -> None:
        event.accept()
        if not self._docking:
            self.closed.emit()


class _PlaceholderPage(QWidget):
    """Lightweight stand-in for a restored tab that has not been opened yet.

    Restoring every saved tab used to construct all of its widgets at start-up
    (a ten-tab layout cost most of a second). A placeholder occupies the tab
    and is replaced by the real page the first time the tab is activated.
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.pending_theme_tokens: Optional[dict] = None

    is_placeholder = True

    def refresh_theme(self, tokens: dict | None = None) -> None:
        # Remember the palette; ``TabWorkspace`` applies it when the real page
        # is built.
        self.pending_theme_tokens = tokens

    def shutdown(self) -> None:
        pass

    def shutdown_threads(self) -> None:
        pass

    def worker_stopped(self) -> bool:
        return True


@dataclass
class TabRecord:
    """One tab: its feature kind, page widget and (for chats) thread id."""

    kind: str
    widget: QWidget
    thread_id: str = ""
    title: str = ""
    wired: bool = False
    detached: bool = False
    window: Optional[DetachedTabWindow] = None
    placeholder: bool = False
    pending_tokens: Optional[dict] = None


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
        self._detached: dict[DetachedTabWindow, TabRecord] = {}
        self._retired_widgets: list[QWidget] = []
        self._recently_closed: list[dict] = []
        self._restoring = False

        self.tabs = QTabWidget()
        self.tabs.setObjectName("mainTabs")
        # Do not keep a second Python wrapper for the bar: QTabWidget owns it,
        # and a stale wrapper can be freed after QApplication at shutdown.
        self.tabs.setTabBar(TabBar())
        self.tabs.setTabsClosable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.setMovable(False)  # TabBar handles reorder and tear-off itself.
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideRight)
        self.tabs.tabBar().setExpanding(False)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(self._on_current_changed)

        bar = self._tab_bar
        bar.addRequested.connect(self.new_agent_tab)
        bar.tabDetachRequested.connect(self.detach_tab)
        bar.tabMoved.connect(lambda *_: self.save_session())
        bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        bar.customContextMenuRequested.connect(self._show_tab_context_menu)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.tabs)

    # ----- tab access -----

    @property
    def _tab_bar(self) -> TabBar:
        return self.tabs.tabBar()

    def count(self) -> int:
        return self.tabs.count()

    def current_index(self) -> int:
        return self.tabs.currentIndex()

    def _record_at(self, index: int) -> Optional[TabRecord]:
        if index < 0 or index >= self.tabs.count():
            return None
        record = self._tab_bar.tabData(index)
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
        """Every open Agent page, in tab order, including detached windows.

        Excludes placeholder pages that have not been materialized yet.
        """
        panels = [
            r.widget
            for _, r in self._iter_records()
            if r.kind == AGENT and not r.placeholder
        ]
        panels.extend(
            r.widget for r in self._detached.values() if r.kind == AGENT and not r.placeholder
        )
        return panels

    def active_chat_panel(self) -> Optional[QWidget]:
        record = self._record_at(self.tabs.currentIndex())
        return record.widget if record is not None and record.kind == AGENT else None

    def get_page(self, kind: str) -> Optional[QWidget]:
        """The single cached non-chat page for ``kind``, if it exists."""
        return self._pages.get(kind)

    def all_pages(self) -> list[QWidget]:
        pages = [self.tabs.widget(i) for i in range(self.tabs.count())]
        pages.extend(r.widget for r in self._detached.values())
        return pages

    # ----- opening / closing -----

    @staticmethod
    def _tab_text(record: TabRecord) -> str:
        title = (record.title or "").strip()
        if not title:
            return _KIND_LABELS.get(record.kind, record.kind)
        if len(title) > _TITLE_LIMIT:
            return title[: _TITLE_LIMIT - 1].rstrip() + "…"
        return title

    def _add_page(
        self, record: TabRecord, *, select: bool = True, lazy: bool = False
    ) -> int:
        if lazy:
            placeholder = _PlaceholderPage()
            record.widget = placeholder
            record.placeholder = True
            record.wired = False
            if record.kind != AGENT:
                # ``open_or_focus`` looks feature pages up by kind; point it at
                # the placeholder so focusing the tab materialises it instead
                # of opening a duplicate.
                self._pages[record.kind] = placeholder
        index = self.tabs.addTab(
            record.widget, get_icon(_KIND_ICONS[record.kind]), self._tab_text(record)
        )
        # Replace Qt's default (unthemed, red-on-selected) close button with the
        # same qtawesome xmark icon the rest of the app uses.
        self._tab_bar.setTabButton(
            index,
            QTabBar.ButtonPosition.RightSide,
            _TabCloseButton(self, record.widget),
        )
        self._tab_bar.setTabData(index, record)
        if select:
            self.tabs.setCurrentIndex(index)
        if not record.placeholder:
            self._wire_page(record)
        # _wire_page may have learned the panel's thread/title; reflect it.
        self.tabs.setTabText(index, self._tab_text(record))
        self.tab_created.emit(record.kind, record.widget)
        self.save_session()
        return index

    def _materialize(self, index: int) -> Optional[TabRecord]:
        """Replace a lazy tab's placeholder with its real page, once."""
        record = self._record_at(index)
        if record is None or not record.placeholder:
            return record

        thread_id = record.thread_id if record.kind == AGENT else ""
        widget = self._factory(record.kind, thread_id)
        if record.kind != AGENT:
            self._pages[record.kind] = widget

        old = self.tabs.widget(index)
        title = self.tabs.tabText(index)
        icon = self.tabs.tabIcon(index)
        tooltip = self.tabs.tabToolTip(index)
        was_current = self.tabs.currentIndex() == index
        blocked = self.tabs.blockSignals(True)
        self.tabs.removeTab(index)
        self.tabs.insertTab(index, widget, icon, title)
        self.tabs.setTabToolTip(index, tooltip)
        if was_current:
            self.tabs.setCurrentIndex(index)
        self.tabs.blockSignals(blocked)

        record.widget = widget
        record.placeholder = False
        record.wired = False
        # insertTab() regenerates Qt's default close button; put the themed
        # one back so a materialized tab matches every other tab.
        self._tab_bar.setTabButton(
            index,
            QTabBar.ButtonPosition.RightSide,
            _TabCloseButton(self, widget),
        )
        self._tab_bar.setTabData(index, record)
        self._wire_page(record)
        self.tabs.setTabText(index, self._tab_text(record))
        if old is not None:
            old.deleteLater()

        tokens = record.pending_tokens
        if tokens is None and isinstance(old, _PlaceholderPage):
            tokens = old.pending_theme_tokens
        if tokens is not None and hasattr(widget, "refresh_theme"):
            widget.refresh_theme(tokens)
        record.pending_tokens = None
        self.tab_created.emit(record.kind, widget)
        return record

    def _wire_page(self, record: TabRecord) -> None:
        if record.kind != AGENT or record.wired:
            return
        record.wired = True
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
        """No-op: Agent tabs are forbidden; Agent lives exclusively in the dock."""
        return None

    def open_or_focus(
        self, kind: str, *, settings_tab: Optional[int] = None
    ) -> QWidget:
        """Focus a feature's tab, opening it once if it is not open yet."""
        if kind != AGENT and kind in self._pages:
            widget = self._pages[kind]
            for window, record in self._detached.items():
                if record.widget is widget:
                    self.attach_window(window)
                    break
            index = self._index_of_widget(widget)
            if index >= 0:
                self.tabs.setCurrentIndex(index)
                record = self._materialize(index)
                if record is not None:
                    widget = record.widget
            elif _index_of(self._detached.values(), widget) is None:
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

    def close_page(self, kind: str) -> None:
        """Close an open feature tab by kind, if present."""
        widget = self._pages.get(kind)
        if widget is None:
            return
        index = self._index_of_widget(widget)
        if index >= 0:
            self.close_tab(index)

    def close_tab(self, index: int) -> None:
        record = self._record_at(index)
        if record is None:
            return
        self.tabs.removeTab(index)
        self._close_record(record)
        self.save_session()

    def _close_record(self, record: TabRecord, *, remember: bool = True) -> None:
        widget = record.widget
        # A closed tab that was never opened has no state worth reusing; drop
        # the placeholder so reopening builds the real page.
        if record.placeholder and record.kind != AGENT:
            if self._pages.get(record.kind) is widget:
                self._pages.pop(record.kind, None)
        if record.kind == AGENT:
            # Stop a reply and flush pending outcomes: removing a tab does not
            # deliver a closeEvent to the panel.
            if hasattr(widget, "shutdown"):
                widget.shutdown()
        else:
            widget.hide()
            if hasattr(widget, "shutdown_threads"):
                widget.shutdown_threads()
        if remember:
            self._remember_closed(record)
        if record.kind == AGENT:
            stopped = True
            if hasattr(widget, "worker_stopped"):
                try:
                    stopped = bool(widget.worker_stopped())
                except Exception:
                    stopped = False
            if stopped:
                widget.deleteLater()
            else:
                # A reply worker outlived shutdown and may still touch the
                # panel; reparent (so a closing DetachedTabWindow cannot
                # destroy it) and retain a Python reference until exit.
                if widget.parent() is not self.tabs:
                    widget.setParent(self.tabs)
                widget.hide()
                if widget not in self._retired_widgets:
                    self._retired_widgets.append(widget)
        self.tab_closed.emit(record.kind, widget)

    def _remember_closed(self, record: TabRecord) -> None:
        self._recently_closed.append(
            {
                "kind": record.kind,
                "thread_id": record.thread_id,
                "title": record.title or _KIND_LABELS.get(record.kind, record.kind),
            }
        )
        self._recently_closed = self._recently_closed[-_RECENT_LIMIT:]

    def _reopen_snapshot(self, entry: dict) -> None:
        kind = entry.get("kind")
        # Agent tabs are forbidden; they belong exclusively in the dock.
        if kind in _KIND_LABELS and kind != AGENT:
            self.open_or_focus(kind)

    # ----- tear-off windows -----

    def detach_tab(self, index: int) -> None:
        """Move a tab into its own window so it can be used side by side."""
        record = self._materialize(index)
        if record is None or record.window is not None:
            return
        window = DetachedTabWindow(self._tab_text(record), record.kind)
        window.attachRequested.connect(partial(self.attach_window, window))
        window.closed.connect(partial(self._on_detached_closed, record, window))
        record.window = window
        record.detached = True
        self._detached[window] = record
        self.tabs.removeTab(index)
        window.set_page(record.widget)

        # Offset from the main window so the two are visible side by side
        # instead of stacking on top of each other.
        main_window = self.window()
        if main_window is not None:
            window.move(main_window.x() + 60, main_window.y() + 60)
        window.show()
        window.raise_()
        window.activateWindow()
        self.save_session()

    def attach_window(self, window: Optional[DetachedTabWindow]) -> None:
        """Dock a detached window's page back into the main tab bar."""
        if window is None:
            return
        record = self._detached.pop(window, None)
        if record is None:
            return
        window.take_page()
        window._docking = True
        window.hide()
        window.deleteLater()
        record.window = None
        record.detached = False
        self._add_page(record)

    def _on_detached_closed(
        self, record: TabRecord, window: DetachedTabWindow
    ) -> None:
        if window._docking:
            return
        self._detached.pop(window, None)
        record.window = None
        record.detached = False
        # Take the page out of the window before it is destroyed. Agent pages
        # are deleted by ``_close_record`` anyway; the cached feature pages
        # (Tasks, Goals, Intel, Activity, Settings) must survive so the next
        # ``open_or_focus`` can reuse them instead of touching a dead C++
        # object.
        page = window.take_page()
        self._close_record(record)
        if page is not None and record.kind != AGENT:
            page.setParent(self.tabs)
            page.hide()
        window.deleteLater()
        self.save_session()

    def next_tab(self, step: int = 1) -> None:
        if self.tabs.count() < 2:
            return
        self.tabs.setCurrentIndex(
            (self.tabs.currentIndex() + step) % self.tabs.count()
        )

    # ----- session -----

    def save_session(self) -> None:
        # Restoring inserts many tabs in one pass; skip the intermediate writes
        # and save once at the end.
        if self._restoring:
            return
        records = [record for _, record in self._iter_records()]
        records.extend(self._detached.values())
        session = [
            {
                "kind": record.kind,
                "thread_id": record.thread_id,
                "title": record.title,
                "detached": record.detached,
            }
            for record in records
        ]
        save_tab_session(session, self.tabs.currentIndex())

    def restore_session(self, *, restore: bool, default_kind: str = ACTIVITY) -> None:
        """Rebuild the saved tabs, or open a single default tab.

        Must be called on an empty workspace. ``default_kind`` lets the v1
        split-pane shell open Activity (rather than Agent) on a fresh launch.
        Agent tabs are NEVER restored as workspace tabs—they live exclusively
        in the persistent right dock.
        """
        if not restore:
            self.open_or_focus(default_kind)
            return

        session = load_tab_session()
        # Filter out Agent tabs from saved session—they live exclusively in the dock
        filtered_tabs = [entry for entry in session["tabs"] if entry["kind"] != AGENT]
        session = {**session, "tabs": filtered_tabs}

        # Insert every tab with signals blocked so only the tab that actually
        # ends up active is built. Use a placeholder for the rest; they are
        # materialised on first activation.
        blocked = self.tabs.blockSignals(True)
        self._restoring = True
        try:
            for entry in session["tabs"]:
                try:
                    self._restore_entry(
                        entry, detached=bool(entry.get("detached"))
                    )
                except Exception:
                    logger.warning("could not restore tab %r", entry, exc_info=True)
        finally:
            self._restoring = False
            self.tabs.blockSignals(blocked)

        if not self.tabs.count() and not self._detached:
            self.open_or_focus(default_kind)
        elif self.tabs.count():
            active = min(session["active"], self.tabs.count() - 1)
            # This triggers ``_on_current_changed``, which builds the one page
            # the Player will see first.
            self.tabs.setCurrentIndex(active)
            self._materialize(self.tabs.currentIndex())
        self.save_session()

    def _restore_entry(self, entry: dict, *, detached: bool = False) -> None:
        from system_sl.chatbot.memory import get_conversation

        kind = entry["kind"]
        # Agent tabs are NEVER restored as workspace tabs—they live exclusively in the dock
        if kind == AGENT:
            return
        title = str(entry.get("title") or "")
        if detached:
            widget = self._factory(kind, "")
            self._pages[kind] = widget
        else:
            widget = _PlaceholderPage()
        record = TabRecord(kind, widget, title=title)
        # Detached tabs are visible in their own windows, so build them now.
        index = self._add_page(record, select=False, lazy=not detached)
        if detached:
            self.detach_tab(index)

    def shutdown_all(self) -> None:
        """Stop all page work and save the layout for the next launch."""
        records = [record for _, record in self._iter_records()]
        records.extend(self._detached.values())
        widgets = [record.widget for record in records]
        widgets.extend(self._pages.values())
        seen: set[int] = set()
        for widget in widgets:
            if widget is None or id(widget) in seen:
                continue
            seen.add(id(widget))
            if hasattr(widget, "shutdown"):
                widget.shutdown()
            if hasattr(widget, "shutdown_threads"):
                widget.shutdown_threads()
        self.save_session()
        # Close detached top-level windows after the layout is saved. Suppress
        # their close signal so we do not mutate the saved session while the
        # application is quitting.
        for window in list(self._detached):
            window._docking = True
            window.close()
            window.deleteLater()

    # ----- context menu -----

    def _show_tab_context_menu(self, position: QPoint) -> None:
        self._build_tab_context_menu(position).exec(
            self._tab_bar.mapToGlobal(position)
        )

    def _build_tab_context_menu(self, position: QPoint) -> QMenu:
        """Build the right-click menu; kept separate so it can be inspected."""
        index = self._tab_bar.tabAt(position)
        menu = QMenu(self)
        menu.addAction(get_icon("add"), "New Agent Tab\tCtrl+T", self.new_agent_tab)
        if index >= 0:
            menu.addAction(
                "Open in New Window", lambda: self.detach_tab(index)
            )
            menu.addAction(
                get_icon("close"), "Close Tab\tCtrl+W", lambda: self.close_tab(index)
            )
            if self.tabs.count() > 2:
                menu.addAction(
                    "Close Other Tabs", lambda: self._close_other_tabs(index)
                )
            if index < self.tabs.count() - 1:
                menu.addAction(
                    "Close Tabs to the Right",
                    lambda: self._close_tabs_right(index),
                )
        if self._detached:
            attached = menu.addMenu("Reattach window")
            for window, record in self._detached.items():
                attached.addAction(
                    self._tab_text(record), partial(self.attach_window, window)
                )
        if self._recently_closed:
            recent = menu.addMenu("Reopen closed tab")
            for entry in reversed(self._recently_closed):
                label = entry.get("title") or _KIND_LABELS.get(entry["kind"], "")
                recent.addAction(
                    get_icon(_KIND_ICONS.get(entry["kind"], "model")),
                    label[:_TITLE_LIMIT],
                    partial(self._reopen_snapshot, entry),
                )
        menu.addSeparator()
        menu.addAction("Next Tab\tCtrl+Tab", lambda: self.next_tab(1))
        menu.addAction("Previous Tab\tCtrl+Shift+Tab", lambda: self.next_tab(-1))
        return menu

    def _close_other_tabs(self, keep_index: int) -> None:
        for index in reversed(range(self.tabs.count())):
            if index != keep_index:
                self.close_tab(index)

    def _close_tabs_right(self, index: int) -> None:
        for position in reversed(range(index + 1, self.tabs.count())):
            self.close_tab(position)

    # ----- internal slots -----

    def _on_current_changed(self, index: int) -> None:
        record = self._record_at(index)
        if record is None:
            return
        if record.placeholder:
            record = self._materialize(index)
            if record is None:
                return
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
        elif record.window is not None:
            record.window.set_title(self._tab_text(record))
        self.save_session()

    def _on_thread_changed(self, record: TabRecord, thread_id: str) -> None:
        record.thread_id = thread_id
        record.title = ""
        index = self._index_of_widget(record.widget)
        if index >= 0:
            self.tabs.setTabText(index, self._tab_text(record))
        elif record.window is not None:
            record.window.set_title(self._tab_text(record))
        self.save_session()


def _index_of(values, target: QWidget) -> Optional[TabRecord]:
    """Find the record owning ``target`` among ``values``."""
    for record in values:
        if record.widget is target:
            return record
    return None
