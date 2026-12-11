"""Tests for the browser-style tab workspace and its main-window wiring."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import system_sl.chatbot.memory as memory_mod  # noqa: E402
import system_sl.core.goals as goals_mod  # noqa: E402
import system_sl.core.priority_engine_new as engine  # noqa: E402
import system_sl.core.tasks as tasks_mod  # noqa: E402
import system_sl.utils as utils  # noqa: E402
import system_sl.utils.tab_session as tab_session  # noqa: E402
from system_sl.frontend.gui.tab_workspace import (  # noqa: E402
    AGENT,
    SETTINGS,
    TASKS,
    TabWorkspace,
)
from system_sl.utils import worker_threads  # noqa: E402


class FakePanel(QWidget):
    """A lightweight stand-in for a feature page."""

    conversation_titled = Signal(str)
    thread_changed = Signal(str)

    def __init__(self, thread_id: str = ""):
        super().__init__()
        self.thread_id = thread_id
        self._thread_id = thread_id
        self.busy = False
        self.shutdown_calls = 0

    def is_busy(self) -> bool:
        return self.busy

    def shutdown(self) -> None:
        self.shutdown_calls += 1


def _pump(cond, timeout_s: float = 2.0) -> bool:
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def workspace_env(tmp_path, monkeypatch):
    """Isolate conversation index, tab session and app data in a temp dir."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for module in (tab_session, memory_mod, utils):
        monkeypatch.setattr(
            module, "get_tasks_file_path", lambda name, root=tmp_path: str(root / name)
        )
    monkeypatch.setattr(tasks_mod, "TASKS_FILE_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(
        tasks_mod, "TASK_ORDER_FILE_PATH", str(tmp_path / "task_order.json")
    )
    monkeypatch.setattr(
        tasks_mod, "COMPLETED_TASKS_FILE_PATH", str(tmp_path / "completed.json")
    )
    monkeypatch.setattr(tasks_mod, "TASKS_LOCK_PATH", str(tmp_path / "tasks.lock"))
    monkeypatch.setattr(goals_mod, "GOALS_FILE_PATH", str(tmp_path / "goals.json"))
    monkeypatch.setattr(
        goals_mod, "GOAL_SETTINGS_FILE_PATH", str(tmp_path / "goal_settings.json")
    )
    monkeypatch.setattr(
        goals_mod,
        "PRIORITY_SETTINGS_FILE_PATH",
        str(tmp_path / "priority_settings.json"),
    )
    monkeypatch.setattr(
        goals_mod, "PRIORITY_STATE_FILE_PATH", str(tmp_path / "priority_state.json")
    )
    monkeypatch.setattr(goals_mod, "GOALS_LOCK_PATH", str(tmp_path / "goals.lock"))
    monkeypatch.setattr(
        engine, "PRIORITIZE_FILE_PATH", str(tmp_path / "prioritize.json")
    )
    memory_mod.close_checkpointer()
    app = QApplication.instance() or QApplication([])

    def factory(kind, thread_id=""):
        return FakePanel(thread_id or memory_mod.new_thread_id())

    yield app, factory, tmp_path
    memory_mod.close_checkpointer()


@pytest.fixture
def main_win(workspace_env, monkeypatch):
    """A MainWindow with timers/network scans disabled and tabs isolated."""
    app, _factory, _tmp = workspace_env
    from system_sl.frontend.gui import chat_panel as chat_panel_mod
    from system_sl.frontend.gui import main as main_mod
    from system_sl.services import intel_scheduler

    monkeypatch.setattr(chat_panel_mod.ChatPanel, "_start_discovery", lambda self: None)
    monkeypatch.setattr(
        main_mod.MainWindow, "check_startup_reminders", lambda self, **kwargs: None
    )
    monkeypatch.setattr(intel_scheduler.DailyIntelScheduler, "check", lambda self: None)
    window = main_mod.MainWindow()
    yield window
    window._shutdown_for_quit()
    window.deleteLater()
    app.processEvents()
    assert worker_threads.wait_for_workers(5000)
    _pump(lambda: not worker_threads._live)


def test_agent_tabs_are_independent(workspace_env):
    """Each Agent tab owns its thread and can be focused by thread id."""
    app, factory, _ = workspace_env
    workspace = TabWorkspace(factory)
    first = workspace.new_agent_tab()
    second = workspace.new_agent_tab()

    assert workspace.count() == 2
    assert first.thread_id != second.thread_id
    assert workspace.chat_panels() == [first, second]
    assert workspace.active_chat_panel() is second
    assert workspace.new_agent_tab(first.thread_id) is first
    assert workspace.count() == 2

    workspace.deleteLater()
    app.processEvents()


def test_feature_tabs_focus_and_reopen(workspace_env):
    """Non-chat features have one reusable tab; closing an Agent stops it."""
    app, factory, _ = workspace_env
    workspace = TabWorkspace(factory)
    workspace.new_agent_tab()

    tasks_page = workspace.open_or_focus(TASKS)
    assert workspace.open_or_focus(TASKS) is tasks_page
    assert workspace.count() == 2

    workspace.close_tab(1)
    assert workspace.get_page(TASKS) is tasks_page
    assert workspace.open_or_focus(TASKS) is tasks_page
    assert workspace.count() == 2

    panel = workspace.tabs.widget(0)
    workspace.close_tab(0)
    assert panel.shutdown_calls == 1
    assert workspace.tabs.currentWidget() is tasks_page
    assert workspace.active_chat_panel() is None

    workspace.deleteLater()
    app.processEvents()


def test_session_round_trip_and_restore_disabled(workspace_env):
    """Tab layout, chat thread and active index survive a restart."""
    app, factory, _ = workspace_env
    workspace = TabWorkspace(factory)
    agent = workspace.new_agent_tab()
    memory_mod.ensure_conversation(agent.thread_id, title="Plan the launch")
    agent.conversation_titled.emit("Plan the launch")
    workspace.open_or_focus(TASKS)
    workspace.open_or_focus(SETTINGS)
    workspace.tabs.setCurrentIndex(1)

    saved = tab_session.load_tab_session()
    assert [entry["kind"] for entry in saved["tabs"]] == [AGENT, TASKS, SETTINGS]
    assert saved["active"] == 1

    restored = TabWorkspace(factory)
    restored.restore_session(restore=True)
    assert restored.count() == 3
    assert restored.current_index() == 1
    record = restored._record_at(0)
    assert record.thread_id == agent.thread_id
    assert record.title == "Plan the launch"
    assert restored.tabs.tabText(0) == "Plan the launch"

    fresh = TabWorkspace(factory)
    fresh.restore_session(restore=False)
    assert fresh.count() == 1
    assert fresh._record_at(0).kind == AGENT

    for widget in (workspace, restored, fresh):
        widget.deleteLater()
    app.processEvents()


def test_tab_titles_follow_conversation_changes(workspace_env):
    """New chats and titles update the tab bar and the saved session."""
    app, factory, _ = workspace_env
    workspace = TabWorkspace(factory)
    agent = workspace.new_agent_tab()
    agent.conversation_titled.emit("Compare budgets")
    assert workspace.tabs.tabText(0) == "Compare budgets"
    assert tab_session.load_tab_session()["tabs"][0]["title"] == "Compare budgets"

    new_thread = memory_mod.new_thread_id()
    agent.thread_changed.emit(new_thread)
    assert workspace._record_at(0).thread_id == new_thread
    assert workspace.tabs.tabText(0) == "Agent"
    assert tab_session.load_tab_session()["tabs"][0]["thread_id"] == new_thread

    workspace.deleteLater()
    app.processEvents()


def test_main_window_sidebar_focuses_tabs(main_win):
    """Sidebar buttons focus an existing feature tab instead of duplicating it."""
    assert main_win.tab_workspace.count() == 1
    assert main_win.chat_panel is not None

    main_win.task_button.click()
    tasks_page = main_win.tasks_window
    assert tasks_page is not None
    assert main_win.tab_workspace.current_index() == 1
    main_win.task_button.click()
    assert main_win.tab_workspace.count() == 2
    assert main_win.tasks_window is tasks_page

    main_win.settings_button.click()
    pane = main_win.tab_workspace.get_page(SETTINGS)
    assert pane is not None
    from system_sl.frontend.gui.settings_window import SettingsPane

    assert pane.current_tab() == SettingsPane.GENERAL_TAB
    assert main_win.chat_panel is None

    main_win.tab_workspace.tabs.setCurrentIndex(0)
    assert main_win.chat_panel is not None


def test_main_window_new_tab_shortcuts_and_shutdown(main_win):
    """Ctrl+T/Ctrl+W equivalents create and clean up independent chat tabs."""
    first = main_win.chat_panel
    main_win._new_agent_tab()
    second = main_win.chat_panel
    assert second is not first
    assert first._thread_id != second._thread_id

    main_win._close_current_tab()
    assert main_win.chat_panel is first
    assert second._shut_down is True


def test_theme_change_reaches_every_open_tab(main_win, monkeypatch):
    seen: list[str] = []
    for page in main_win.tab_workspace.all_pages():
        monkeypatch.setattr(
            page, "refresh_theme", lambda tokens=None, page=page: seen.append(type(page).__name__)
        )
    from system_sl.frontend.gui.theme import _default_tokens

    main_win._on_theme_changed(_default_tokens())
    assert len(seen) == main_win.tab_workspace.count()
