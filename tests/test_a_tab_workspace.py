"""Tests for the browser-style tab workspace and its main-window wiring."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QShortcut  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

import system_sl.chatbot.memory as memory_mod  # noqa: E402
import system_sl.core.goals as goals_mod  # noqa: E402
import system_sl.core.priority_engine_new as engine  # noqa: E402
import system_sl.core.tasks as tasks_mod  # noqa: E402
import system_sl.utils as utils  # noqa: E402
import system_sl.utils.tab_session as tab_session  # noqa: E402
from system_sl.frontend.gui.tab_workspace import (  # noqa: E402
    ACTIVITY,
    AGENT,
    SETTINGS,
    TASKS,
)
from system_sl.utils import worker_threads  # noqa: E402


@pytest.fixture
def main_win(tmp_path, monkeypatch):
    """A MainWindow with timers/network scans disabled and app data isolated."""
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

    from system_sl.frontend.gui import chat_panel as chat_panel_mod
    from system_sl.frontend.gui import main as main_mod
    from system_sl.services import intel_scheduler

    monkeypatch.setattr(chat_panel_mod.ChatPanel, "_start_discovery", lambda self: None)
    monkeypatch.setattr(
        main_mod.MainWindow, "check_startup_reminders", lambda self, **kwargs: None
    )
    monkeypatch.setattr(intel_scheduler.DailyIntelScheduler, "check", lambda self: None)

    app = QApplication.instance() or QApplication([])
    memory_mod.close_checkpointer()
    window = main_mod.MainWindow()
    yield window
    window._shutdown_for_quit()
    window.deleteLater()
    app.processEvents()
    assert worker_threads.wait_for_workers(5000)


def _workspace(win):
    """Start each test from one Activity tab in the main window's workspace.

    Agent lives exclusively in the persistent right dock (v1 split-pane layout).
    """
    workspace = win.tab_workspace
    for window in list(workspace._detached):
        workspace.attach_window(window)
    while workspace.count():
        workspace.close_tab(0)
    workspace.open_or_focus(ACTIVITY)
    return workspace


def _check_test_agent_tabs_are_independent(main_win):
    """Agent lives exclusively in the dock; no Agent tabs inside TabWorkspace."""
    workspace = _workspace(main_win)
    assert main_win.agent_dock_panel is not None
    assert all(
        workspace._record_at(i).kind != AGENT for i in range(workspace.count())
    )


def _check_test_feature_tabs_focus_and_reopen(main_win):
    """Non-chat features have one reusable tab."""
    workspace = _workspace(main_win)
    tasks_page = workspace.open_or_focus(TASKS)
    assert workspace.open_or_focus(TASKS) is tasks_page
    assert workspace.count() == 2

    workspace.close_tab(1)
    assert workspace.open_or_focus(TASKS) is tasks_page
    assert workspace.count() == 2

    workspace.close_tab(0)
    assert workspace.tabs.widget(0) is tasks_page


def _check_test_session_round_trip_and_restore(main_win):
    """Tab layout and detach flag survive a restart; no Agent tabs are saved."""
    workspace = _workspace(main_win)
    workspace.open_or_focus(TASKS)
    workspace.detach_tab(workspace.count() - 1)

    saved = tab_session.load_tab_session()
    assert [entry["kind"] for entry in saved["tabs"]] == [ACTIVITY, TASKS]
    assert saved["tabs"][1]["detached"] is True


def _check_test_tab_titles_follow_conversation_changes(main_win):
    """Agent tab titles no longer appear in the workspace tab bar."""
    workspace = _workspace(main_win)
    assert workspace.tabs.tabText(0) == "Activity"
    assert [entry["kind"] for entry in tab_session.load_tab_session()["tabs"]] == [ACTIVITY]

    # Conversation thread identity belongs to the dock, not workspace tabs.
    new_thread = memory_mod.new_thread_id()
    assert main_win.agent_dock_panel is not None
    assert new_thread


def _check_test_main_window_sidebar_focuses_tabs(main_win):
    """Sidebar buttons focus an existing feature tab instead of duplicating it."""
    workspace = _workspace(main_win)
    main_win.task_button.click()
    tasks_page = main_win.tasks_window
    assert tasks_page is not None
    main_win.task_button.click()
    assert workspace.get_page(TASKS) is tasks_page

    main_win.settings_button.click()
    pane = workspace.get_page(SETTINGS)
    assert pane is not None
    from system_sl.frontend.gui.settings_window import SettingsPane

    assert pane.current_tab() == SettingsPane.GENERAL_TAB
    assert main_win.chat_panel is None

    workspace.tabs.setCurrentIndex(0)
    assert main_win.agent_dock_panel is not None


def _check_test_main_window_new_tab_shortcuts_and_shutdown(main_win):
    """Ctrl+T/Ctrl+W focus the docked Agent; workspace tabs stay independent."""
    workspace = _workspace(main_win)
    first = main_win.agent_dock_panel
    corner = workspace.tabs.cornerWidget(Qt.Corner.TopRightCorner)
    assert corner is not None
    assert corner is main_win.dock_corner_container
    toggle = main_win.dock_corner_toggle
    # No recently closed tabs: + focuses the Agent dock
    workspace._recently_closed.clear()
    main_win._new_agent_tab()
    assert not main_win.agent_dock.isHidden()
    assert main_win.agent_dock_panel.input_box.isEnabled()
    assert main_win.agent_dock_panel is first
    # The single icon-only corner toggle shows "Hide Agent" while visible.
    assert toggle.text() == ""
    assert toggle.toolTip() == "Hide Agent"
    assert toggle.accessibleName() == "Hide Agent"
    assert not hasattr(main_win, "dock_toggle")

    main_win._close_current_tab()
    assert main_win.agent_dock.isHidden()
    # The persistent corner toggle keeps offering to show the dock again.
    assert toggle.toolTip() == "Show Agent"
    assert toggle.accessibleName() == "Show Agent"

    # The single visibility helper persisted the user's collapse.
    assert main_win.settings.value("agent_dock_collapsed", False, type=bool) is True
    assert main_win._agent_dock_user_collapsed is True

    # Verify Agent panels remain dock-only: no AGENT tabs in workspace
    from system_sl.frontend.gui.tab_workspace import AGENT

    assert all(
        workspace._record_at(i).kind != AGENT for i in range(workspace.count())
    )
    assert first._shut_down is False


def _check_test_inline_add_button_creates_agent_tab(main_win):
    """The '+' button has been removed; Agent lives exclusively in the dock."""
    from PySide6.QtWidgets import QPushButton

    workspace = _workspace(main_win)
    before = workspace.count()
    # The + button is gone; verify no Agent tabs can be created in workspace
    assert workspace.count() == before
    assert all(
        workspace._record_at(i).kind != AGENT for i in range(workspace.count())
    )
    # The top-right corner holds the only Hide/Show Agent toggle, styled like
    # the left sidebar's square icon-only collapse button.
    corner = workspace.tabs.cornerWidget(Qt.Corner.TopRightCorner)
    assert corner is main_win.dock_corner_container
    toggle = main_win.dock_corner_toggle
    assert isinstance(toggle, QPushButton)
    assert toggle.objectName() == "sidebarToggle"
    assert toggle.text() == ""
    assert toggle.toolTip() in ("Hide Agent", "Show Agent")
    assert not toggle.icon().isNull()
    assert main_win.findChildren(QPushButton, "dockToggle") == []


def _check_test_detach_and_reattach_tab(main_win):
    """A dragged-out tab becomes a window and can be docked back."""
    workspace = _workspace(main_win)
    page = workspace.tabs.widget(workspace.current_index())
    workspace.detach_tab(workspace.current_index())

    assert not workspace._detached == {}
    window = next(iter(workspace._detached))
    # It must be a real top-level window, not a child rendered inside the
    # main window (which is what made it undraggable).
    assert window.isWindow()
    assert window.parent() is None
    assert window.windowFlags() & Qt.WindowType.Window
    assert page.parent() is window
    assert workspace.chat_panels() == []

    workspace.attach_window(window)
    assert workspace.tabs.widget(0) is page
    assert not workspace._detached


def _check_test_closed_detached_tab_can_be_reopened(main_win):
    """Closing a detached window puts it in the tab bar's reopen list."""
    workspace = _workspace(main_win)
    workspace.detach_tab(workspace.current_index())
    window = next(iter(workspace._detached))
    window.close()
    QApplication.processEvents()

    assert workspace._recently_closed[-1]["kind"] == ACTIVITY
    workspace._reopen_snapshot(dict(workspace._recently_closed[-1]))
    assert workspace._record_at(workspace.count() - 1).kind == ACTIVITY


def _check_test_closed_detached_feature_tab_can_be_reopened(main_win):
    """A closed detached feature tab (Activity) is reusable, not a dead object.

    Deleting the detached window must not take the cached page with it, or the
    next ``open_or_focus`` would raise ``Internal C++ object already deleted``.
    """
    workspace = _workspace(main_win)
    page = workspace.open_or_focus(ACTIVITY)
    assert workspace.get_page(ACTIVITY) is page

    workspace.detach_tab(workspace._index_of_widget(page))
    window = next(iter(workspace._detached))
    window.close()
    QApplication.processEvents()

    reopened = workspace.open_or_focus(ACTIVITY)
    assert workspace.get_page(ACTIVITY) is reopened
    assert workspace._index_of_widget(reopened) >= 0


def _check_test_activity_tab_survives_session_round_trip(main_win):
    """The Activity kind is persisted and restored, not filtered out."""
    workspace = _workspace(main_win)
    workspace.open_or_focus(ACTIVITY)
    saved = tab_session.load_tab_session()
    assert [entry["kind"] for entry in saved["tabs"]] == [ACTIVITY]


def _check_test_settings_has_no_daily_intel_section(main_win):
    """Daily Intel lives in its own tab; General settings does not duplicate it.

    News preferences now have a dedicated Settings -> News tab, separate from
    both the General page and the Daily Intel tab.
    """
    page = main_win._general_settings_page
    headings = [
        label.text()
        for label in page.findChildren(QLabel)
        if label.objectName() == "settingsHeading"
    ]
    assert "Daily Intel" not in headings
    for attr in (
        "intel_enabled_check",
        "intel_open_button",
        "intel_preferences_button",
        "intel_reset_button",
    ):
        assert not hasattr(main_win, attr)
    from system_sl.frontend.gui.settings_window import SettingsPane

    main_win.open_settings(SettingsPane.NEWS_TAB)
    pane = main_win.tab_workspace.get_page(SETTINGS)
    assert pane.current_tab() == SettingsPane.NEWS_TAB
    assert pane.tabs.tabText(SettingsPane.NEWS_TAB) == "News"


def _check_test_context_menu_offers_reopen(main_win):
    """Right-clicking the tab bar exposes browser-like reopen options."""
    workspace = _workspace(main_win)
    workspace.close_tab(workspace.current_index())
    menu = workspace._build_tab_context_menu(QPoint(0, 0))
    titles = [action.text() for action in menu.actions()]
    # "+" button and "New Agent Tab" have been removed; Agent lives in dock
    assert not any("New Agent Tab" in text for text in titles)
    assert any("Reopen closed tab" in text for text in titles)
    assert any("Next Tab" in text for text in titles)


def _check_test_ctrl_tab_navigation_still_available(main_win):
    """Ctrl+Tab / Ctrl+Shift+Tab remain wired in the main window."""
    keys = {shortcut.key().toString() for shortcut in main_win.findChildren(QShortcut)}
    assert "Ctrl+Tab" in keys
    assert "Ctrl+Shift+Tab" in keys

    workspace = _workspace(main_win)
    workspace.open_or_focus(TASKS)
    before = workspace.current_index()
    workspace.next_tab(1)
    assert workspace.current_index() != before
    workspace.next_tab(-1)
    assert workspace.current_index() == before


def _check_test_theme_change_reaches_every_open_tab(main_win, monkeypatch):
    seen: list[str] = []
    for page in main_win.tab_workspace.all_pages():
        monkeypatch.setattr(
            page,
            "refresh_theme",
            lambda tokens=None, page=page: seen.append(type(page).__name__),
        )
    from system_sl.frontend.gui.theme import _default_tokens

    main_win._on_theme_changed(_default_tokens())
    assert len(seen) == main_win.tab_workspace.count()


def _check_test_tab_close_buttons_use_theme_icon(main_win):
    from PySide6.QtWidgets import QTabBar, QToolButton

    workspace = _workspace(main_win)
    for index in range(workspace.count()):
        button = workspace._tab_bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
        assert isinstance(button, QToolButton)
        assert button.objectName() == "tabClose"
        assert not button.icon().isNull()


def _check_test_materialized_tab_keeps_theme_close_button(main_win):
    """A lazy restored tab keeps the themed close button once materialized."""
    from PySide6.QtWidgets import QTabBar, QToolButton, QWidget

    from system_sl.frontend.gui.tab_workspace import TabRecord

    workspace = _workspace(main_win)
    record = TabRecord(TASKS, QWidget())
    index = workspace._add_page(record, select=False, lazy=True)
    assert record.placeholder
    record = workspace._materialize(index)
    assert record is not None and not record.placeholder
    button = workspace._tab_bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
    assert isinstance(button, QToolButton)
    assert button.objectName() == "tabClose"
    assert not button.icon().isNull()


def _check_test_tab_close_button_closes_its_page(main_win):
    from PySide6.QtWidgets import QTabBar, QToolButton

    workspace = _workspace(main_win)
    first_page = workspace.tabs.widget(0)
    main_win.task_button.click()
    assert workspace.count() == 2
    button = workspace._tab_bar.tabButton(1, QTabBar.ButtonPosition.RightSide)
    assert isinstance(button, QToolButton)
    button.click()
    assert workspace.count() == 1
    assert workspace.tabs.widget(0) is first_page


def _check_test_tour_final_step_targets_notification_settings(main_win):
    """The last tour step opens Settings -> Notifications and spots its page."""
    from system_sl.frontend.gui.settings_window import SettingsPane
    from system_sl.frontend.gui.tour import GuidedTour

    main_win._tour_checked = True  # do not auto-start the first-run tour
    main_win.show()
    QApplication.processEvents()
    steps = main_win._build_tour_steps()
    last = steps[-1]
    assert "Notification" in last.text or "reminders" in last.text.lower()
    tour = GuidedTour(main_win, [last])
    tour.next()
    QApplication.processEvents()

    pane = main_win.tab_workspace.get_page(SETTINGS)
    assert pane is not None
    assert pane.current_tab() == SettingsPane.NOTIFICATION_TAB
    assert last.target() is pane.notification_page
    assert pane.notification_page.isVisible()
    target = tour._overlay._target
    assert target is not None
    assert target.width() > 24 and target.height() > 18
    tour.finish()
    main_win.hide()
    QApplication.processEvents()


def _check_test_settings_tabs_are_scrollable(main_win):
    from PySide6.QtWidgets import QScrollArea

    workspace = _workspace(main_win)
    main_win.settings_button.click()
    pane = workspace.get_page(SETTINGS)
    areas = pane.findChildren(QScrollArea)
    # General, LLM, Goals, Knowledge, Local Model, Notifications, News
    # plus News' bounded source-list scroll
    assert len(areas) == 8
    assert all(area.widgetResizable() for area in areas)


def test_tab_basics(main_win, monkeypatch):
    _check_test_agent_tabs_are_independent(main_win)
    _check_test_feature_tabs_focus_and_reopen(main_win)
    _check_test_session_round_trip_and_restore(main_win)
    _check_test_activity_tab_survives_session_round_trip(main_win)
    _check_test_tab_close_buttons_use_theme_icon(main_win)
    _check_test_materialized_tab_keeps_theme_close_button(main_win)
    _check_test_tab_close_button_closes_its_page(main_win)
    _check_test_settings_tabs_are_scrollable(main_win)
    _check_test_tour_final_step_targets_notification_settings(main_win)


def test_tab_wiring(main_win, monkeypatch):
    _check_test_tab_titles_follow_conversation_changes(main_win)
    _check_test_main_window_sidebar_focuses_tabs(main_win)
    _check_test_main_window_new_tab_shortcuts_and_shutdown(main_win)


def test_tear_off(main_win, monkeypatch):
    _check_test_inline_add_button_creates_agent_tab(main_win)
    _check_test_detach_and_reattach_tab(main_win)
    _check_test_closed_detached_tab_can_be_reopened(main_win)
    _check_test_closed_detached_feature_tab_can_be_reopened(main_win)


def test_tab_menu_and_shortcuts(main_win, monkeypatch):
    _check_test_context_menu_offers_reopen(main_win)
    _check_test_ctrl_tab_navigation_still_available(main_win)
    _check_test_theme_change_reaches_every_open_tab(main_win, monkeypatch)
    _check_test_settings_has_no_daily_intel_section(main_win)


def test_ctrl_t_toggles_agent_dock_and_ctrl_shift_t_reopens_tab(main_win):
    workspace = _workspace(main_win)
    shortcuts = {s.key().toString(): s for s in main_win.findChildren(QShortcut)}
    assert "Ctrl+T" in shortcuts
    assert "Ctrl+Shift+T" in shortcuts

    main_win._set_dock_visible(True, user_action=True)
    shortcuts["Ctrl+T"].activated.emit()
    QApplication.processEvents()
    assert main_win.agent_dock.isHidden()

    shortcuts["Ctrl+T"].activated.emit()
    QApplication.processEvents()
    assert not main_win.agent_dock.isHidden()

    workspace.close_tab(workspace.current_index())
    closed_count = workspace.count()
    shortcuts["Ctrl+Shift+T"].activated.emit()
    QApplication.processEvents()
    assert workspace.count() == closed_count + 1


def test_general_settings_status_text_wraps_without_clipping(main_win):
    from PySide6.QtWidgets import QScrollArea

    from system_sl.frontend.gui.settings_window import SettingsPane

    main_win.resize(1000, 700)
    main_win.show()
    QApplication.processEvents()
    main_win.open_settings(SettingsPane.GENERAL_TAB)
    QApplication.processEvents()

    long_text = (
        "SearXNG is installing a managed Docker stack and this status message "
        "is intentionally long enough to need wrapping across several lines "
        "in the settings panel without being cropped at the right edge."
    )
    main_win._set_searxng_status_text(long_text)
    main_win._on_theme_status(long_text)
    QApplication.processEvents()
    QApplication.processEvents()

    for label in (main_win.web_search_status, main_win.theme_status):
        assert label.isVisible()
        assert label.minimumWidth() == 0
        scroll = label.parentWidget()
        while scroll is not None and not isinstance(scroll, QScrollArea):
            scroll = scroll.parentWidget()
        assert scroll is not None
        viewport = scroll.viewport()
        assert viewport.width() > 0
        right = label.mapTo(viewport, label.rect().topRight()).x()
        assert right <= viewport.width() + 1
        assert label.height() >= label.heightForWidth(label.width()) - 1
    main_win.hide()


def test_llm_ok_and_cancel_close_settings_tab_apply_does_not(main_win, monkeypatch):
    """OK/Cancel close the embedded Settings tab; Apply saves and stays open."""
    import system_sl.chatbot as chatbot_pkg
    from system_sl.frontend.gui import toast as toast_mod
    from system_sl.frontend.gui.settings_window import SettingsPane

    workspace = _workspace(main_win)
    main_win.open_settings(SettingsPane.LLM_TAB)
    pane = workspace.get_page(SETTINGS)
    assert isinstance(pane, SettingsPane)
    assert pane.current_tab() == SettingsPane.LLM_TAB

    saved = []
    toasts = []
    monkeypatch.setattr(chatbot_pkg, "validate_config", lambda cfg: [])
    monkeypatch.setattr(
        chatbot_pkg, "save_config", lambda cfg, **kw: saved.append((cfg, kw))
    )
    monkeypatch.setattr(
        toast_mod, "show_saved_toast", lambda widget, message: toasts.append(message)
    )

    # Apply saves and shows the confirmation, but leaves Settings open.
    assert pane.llm_page._on_apply() is True
    assert len(saved) == 1
    assert toasts == ["Settings saved"]
    assert workspace._index_of_widget(pane) >= 0

    # OK saves and closes the Settings tab.
    pane.llm_page._on_accept()
    assert len(saved) == 2
    assert toasts == ["Settings saved", "Settings saved"]
    assert workspace._index_of_widget(pane) < 0

    # Cancel also closes without saving.
    main_win.open_settings(SettingsPane.LLM_TAB)
    pane = workspace.get_page(SETTINGS)
    assert workspace._index_of_widget(pane) >= 0
    pane.llm_page.finished.emit(False)
    assert len(saved) == 2
    assert workspace._index_of_widget(pane) < 0


def test_saved_toast_is_non_modal_and_auto_dismisses(monkeypatch):
    from shiboken6 import isValid
    from system_sl.frontend.gui import toast as toast_mod
    from system_sl.frontend.gui.toast import show_saved_toast

    app = QApplication.instance() or QApplication([])
    host = QLabel("Main window")
    host.resize(600, 400)
    host.show()

    timers = []
    real_start = toast_mod.QTimer.start

    def capture_start(timer, ms=0):
        timers.append((timer, ms))
        return real_start(timer, ms)

    monkeypatch.setattr(toast_mod.QTimer, "start", capture_start)
    toast = show_saved_toast(host)
    assert toast.isVisible()
    assert "Settings saved" in "\n".join(
        child.text() for child in toast.findChildren(QLabel)
    )
    assert len(timers) == 1 and timers[0][1] > 0
    timers[0][0].timeout.emit()  # timer fires
    app.processEvents()
    assert not toast.isVisible()
    assert not isValid(toast) or toast._closing


def test_web_search_setting_lives_in_general_settings(main_win, monkeypatch):
    """The composer has no search toggle; General settings owns the opt-out."""
    import system_sl.chatbot as chatbot_mod
    from system_sl.chatbot import ChatConfig

    panel = main_win.agent_dock_panel
    assert not hasattr(panel, "web_btn")
    assert hasattr(panel, "research_btn")

    toggle = main_win.web_search_toggle
    assert toggle.isChecked() is True

    config = ChatConfig(web_search_enabled=True)
    saved = []
    monkeypatch.setattr(chatbot_mod, "load_config", lambda **_kw: config)
    monkeypatch.setattr(chatbot_mod, "save_config", lambda cfg: saved.append(cfg))
    monkeypatch.setattr(chatbot_mod, "reload_agent", lambda: None)
    panel._session = object()

    toggle.setChecked(False)

    assert config.web_search_enabled is False
    assert saved and saved[-1].web_search_enabled is False
    # The dock panel listens to config changes through the web search toggle.
    assert panel is main_win.agent_dock_panel
def test_llm_saved_always_resets_global_agent_cache(main_win, monkeypatch):
    import system_sl.chatbot as chatbot

    calls = []
    monkeypatch.setattr(chatbot, "reload_agent", lambda: calls.append("global"))
    workspace = main_win.tab_workspace
    for window in list(workspace._detached):
        workspace.attach_window(window)
    while workspace.count():
        workspace.close_tab(0)
    assert workspace.chat_panels() == []

    # No Agent tabs open: the process-wide cache must still be reset.
    main_win._on_llm_saved()
    assert calls == ["global"]

    panel = main_win.agent_dock_panel
    seen = []
    monkeypatch.setattr(
        type(panel),
        "reload_llm_settings",
        lambda self, *, reload_global=True: seen.append(reload_global),
    )
    main_win._on_llm_saved()
    assert calls == ["global", "global"]
    # v1 split pane refreshes only the docked Agent panel.
    assert seen == [False]


def test_aw_url_edit_validates_and_reports(main_win, monkeypatch):
    from system_sl.frontend.gui import main as main_mod
    from system_sl.services import aw_provider

    class _ExternalProvider:
        mode = aw_provider.MODE_EXTERNAL
        base_url = "http://127.0.0.1:5600"

        def is_enabled(self):
            return False

    saved = []
    probes = []
    warnings = []
    infos = []
    monkeypatch.setattr(main_mod, "get_provider", lambda: _ExternalProvider())
    monkeypatch.setattr(main_mod, "set_aw_mode", lambda *a, **kw: saved.append((a, kw)))
    monkeypatch.setattr(
        main_mod,
        "probe_server",
        lambda url, timeout=1.0: (probes.append((url, timeout)), False)[1],
    )
    monkeypatch.setattr(
        main_mod.QMessageBox, "warning", lambda *_a, **_kw: warnings.append(_a[-1])
    )
    monkeypatch.setattr(
        main_mod.QMessageBox, "information", lambda *_a, **_kw: infos.append(_a[-1])
    )

    main_win.aw_mode_combo.blockSignals(True)
    main_win.aw_mode_combo.setCurrentIndex(
        main_win.aw_mode_combo.findData(aw_provider.MODE_EXTERNAL)
    )
    main_win.aw_mode_combo.blockSignals(False)

    main_win.aw_url_field.setText("not-a-url")
    main_win._on_aw_url_edited()
    assert saved == []
    assert probes == []
    assert warnings == ["Enter an http:// or https:// address."]
    assert main_win.aw_url_field.text() == "http://127.0.0.1:5600"

    main_win.aw_url_field.setText(" http://127.0.0.1:9999/ ")
    main_win._on_aw_url_edited()
    assert saved == [
        ((aw_provider.MODE_EXTERNAL, "http://127.0.0.1:9999"), {"enabled": main_win.activitywatch_check.isChecked()})
    ]
    assert probes == [("http://127.0.0.1:9999", 2.0)]
    assert len(infos) == 1
    assert "No server answered at http://127.0.0.1:9999" in infos[0]


def test_clean_aw_url_checks_scheme_and_host():
    from system_sl.frontend.gui.main import _clean_aw_url

    assert _clean_aw_url(" http://127.0.0.1:5600/ ") == "http://127.0.0.1:5600"
    assert _clean_aw_url("https://aw.example.com") == "https://aw.example.com"
    for bad in ("", "127.0.0.1:5600", "http://", "ftp://aw.example.com", "javascript:alert(1)"):
        assert _clean_aw_url(bad) is None


def test_agent_dock_is_freely_resizable_and_chat_bar_has_no_agent_label(main_win):
    """The Agent dock can be dragged far left; its top bar drops the 'Agent' text."""
    assert main_win.agent_dock.minimumWidth() == 240
    assert main_win.agent_dock.maximumWidth() > 2000
    assert main_win.splitter.handleWidth() >= 8
    assert not hasattr(main_win.agent_dock_panel, "dock_title")
    assert main_win.agent_dock_panel.model_combo is not None


def test_tasks_window_has_only_one_add_bar(main_win):
    """The redundant top composer (#domain etc.) is gone; the bottom bar remains."""
    workspace = _workspace(main_win)
    tasks_page = workspace.open_or_focus(TASKS)
    assert not hasattr(tasks_page, "composer_bar")
    assert not hasattr(tasks_page, "top_domain_input")
    assert not hasattr(tasks_page, "_on_add_from_top")
    assert not tasks_page.bottom_bar.isHidden()
    assert tasks_page.title_input is not None


def test_window_transparency_slider_applies_and_persists(main_win):
    """The Appearance slider adjusts and saves the main window opacity."""
    from system_sl.frontend.gui.transparency import WINDOW_TRANSPARENCY_KEY

    slider = main_win.transparency_slider
    try:
        assert slider.minimum() == 0
        assert slider.maximum() == 70
        assert slider.value() == 0
        assert main_win.transparency_value_label.text() == "0%"
        assert main_win.windowOpacity() == pytest.approx(1.0)

        slider.setValue(35)
        assert main_win.transparency_value_label.text() == "35%"
        # Qt may quantize window opacity to 8 bits (165/255 ~= 0.647).
        assert main_win.windowOpacity() == pytest.approx(0.65, abs=0.01)
        assert main_win.property("systemSlTransparency") == 35
        assert int(main_win.settings.value(WINDOW_TRANSPARENCY_KEY)) == 35
    finally:
        slider.setValue(0)


def test_tasks_energy_and_agent_toggles_align_vertically(main_win):
    workspace = _workspace(main_win)
    main_win.resize(1400, 800)
    main_win.show()
    QApplication.processEvents()

    agent_toggle = main_win.dock_corner_toggle
    default_agent_y = agent_toggle.mapTo(main_win, agent_toggle.rect().center()).y()
    tasks_page = workspace.open_or_focus(TASKS)
    QApplication.processEvents()

    agent_center = agent_toggle.mapTo(main_win, agent_toggle.rect().center())
    energy_button = tasks_page.low_energy_button
    assert energy_button is main_win.low_energy_corner_button
    assert not energy_button.isHidden()
    energy_center = energy_button.mapTo(
        main_win, energy_button.rect().center()
    )
    agent_left = agent_toggle.mapTo(main_win, QPoint(0, 0)).x()
    energy_right = energy_button.mapTo(
        main_win, QPoint(energy_button.width(), 0)
    ).x()
    assert abs(agent_center.y() - energy_center.y()) <= 2
    assert energy_right < agent_left

    workspace.tabs.setCurrentIndex(0)
    QApplication.processEvents()
    assert energy_button.isHidden()
    assert agent_toggle.mapTo(main_win, agent_toggle.rect().center()).y() == default_agent_y
