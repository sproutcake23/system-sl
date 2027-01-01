"""P4 visual regression gate across all four theme modes.

Uses offscreen ``grab().toImage()`` renders to verify that every primary view,
the docked Agent, the checkbox tick, sidebar geometry and tab close buttons
render cleanly under Default, Dark, Light and Dynamic (wallust) palettes.
"""

from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("SYSTEM_SL_NO_TOUR", "1")

from PySide6.QtWidgets import QApplication, QCheckBox, QTabBar  # noqa: E402

import system_sl.chatbot.memory as memory_mod  # noqa: E402
import system_sl.core.goals as goals_mod  # noqa: E402
import system_sl.core.priority_engine_new as engine  # noqa: E402
import system_sl.core.tasks as tasks_mod  # noqa: E402
import system_sl.utils as utils  # noqa: E402
import system_sl.utils.tab_session as tab_session  # noqa: E402
from system_sl.utils import worker_threads  # noqa: E402


def _pump(cond, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _image_variance(image) -> int:
    return len(
        {
            image.pixelColor(x, y).name()
            for y in range(0, image.height(), 17)
            for x in range(0, image.width(), 17)
        }
    )


@pytest.fixture
def visual_main_win(tmp_path, monkeypatch):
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
    monkeypatch.setattr(engine, "PRIORITIZE_FILE_PATH", str(tmp_path / "prioritize.json"))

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
    window.show()
    _pump(lambda: window.isVisible(), 1.0)
    yield window
    from system_sl.frontend.gui.theme import apply_theme, get_tokens_for_mode

    apply_theme(app, get_tokens_for_mode("default"))
    window._shutdown_for_quit()
    window.deleteLater()
    app.processEvents()
    assert worker_threads.wait_for_workers(5000)
    memory_mod.close_checkpointer()


def _mode_tokens(mode: str) -> dict:
    from system_sl.frontend.gui.theme import derive_tokens, get_tokens_for_mode
    from system_sl.utils import wallust_theme as wt

    if mode == "dynamic":
        palette = {key: "#101418" for key in wt.PALETTE_KEYS}
        palette.update(
            {f"color{i}": "#ff2d95" for i in range(1, 7)}, foreground="#ff2d95"
        )
        return derive_tokens(wt.palette_to_tokens(palette))
    return derive_tokens(get_tokens_for_mode(mode))


@pytest.mark.parametrize("mode", ["default", "dark", "light", "dynamic"])
def test_four_mode_visual_regression_gate(visual_main_win, mode):
    from PySide6.QtGui import QColor

    from system_sl.frontend.gui.main import RAIL_COLLAPSED_WIDTH
    from system_sl.frontend.gui.tab_workspace import ACTIVITY, GOALS, INTEL, TASKS
    from system_sl.frontend.gui.theme import apply_theme, get_stylesheet

    win = visual_main_win
    app = QApplication.instance()
    # Wide enough for the split pane; explicitly ensure the dock is expanded
    # so its rendered pixels can be inspected regardless of prior test state.
    win.resize(1200, 800)
    app.processEvents()
    if win.agent_dock.isHidden():
        win._new_agent_tab()
    app.processEvents()
    assert not win.agent_dock.isHidden()
    tokens = _mode_tokens(mode)
    apply_theme(app, tokens)
    win._on_theme_changed(tokens)
    app.processEvents()

    # (a) Checkbox tick renders a tick, not a solid primary fill.
    def grab_checkbox(checked: bool):
        box = QCheckBox("Task")
        box.setChecked(checked)
        box.resize(120, 30)
        box.show()
        app.processEvents()
        image = box.grab().toImage()
        box.deleteLater()
        app.processEvents()
        return image

    unchecked, checked = grab_checkbox(False), grab_checkbox(True)
    diff = sum(
        1
        for y in range(unchecked.height())
        for x in range(unchecked.width())
        if unchecked.pixelColor(x, y).name() != checked.pixelColor(x, y).name()
    )
    assert diff > 40, (mode, "checkbox tick missing")
    primary = QColor(tokens["sys_color_primary"]).name().lower()
    primary_px = sum(
        1
        for y in range(checked.height())
        for x in range(26)
        if checked.pixelColor(x, y).name().lower() == primary
    )
    assert primary_px < 250, (mode, "checkbox filled instead of ticked")

    # (b) Non-blank pixel variance on every primary view and the docked Agent.
    for kind in (ACTIVITY, TASKS, INTEL, GOALS):
        win.tab_workspace.open_or_focus(kind)
        app.processEvents()
        assert _image_variance(win.grab().toImage()) >= 6, (mode, kind)
    assert _image_variance(win.agent_dock_panel.grab().toImage()) >= 5, (
        mode,
        "docked agent",
    )

    # (c) Collapsed sidebar matches expected rail width (~42px).
    if not win.sidebar_collapsed:
        win._toggle_sidebar()
    expected = RAIL_COLLAPSED_WIDTH
    assert 44 <= expected <= 60
    assert _pump(lambda: win._sidebar.width() == expected, 2.0), (
        mode,
        win._sidebar.width(),
        expected,
    )
    assert win._sidebar.minimumWidth() == expected
    assert win._sidebar.maximumWidth() == expected

    # (d) Active tab close button has themed transparent chrome, not Qt red/grey.
    stylesheet = get_stylesheet(tokens)
    assert "QTabBar::close-button" in stylesheet
    assert "image: url(" in stylesheet.split("QTabBar::close-button {", 1)[1].split("}", 1)[0]
    index = win.tab_workspace.current_index()
    button = win.tab_workspace._tab_bar.tabButton(
        index, QTabBar.ButtonPosition.RightSide
    )
    assert button is not None
    image = button.grab().toImage()
    total = image.width() * image.height()
    transparent = sum(
        1
        for y in range(image.height())
        for x in range(image.width())
        if image.pixelColor(x, y).alpha() < 128
    )
    red_chrome = sum(
        1
        for y in range(image.height())
        for x in range(image.width())
        if (
            image.pixelColor(x, y).red() > 180
            and image.pixelColor(x, y).green() < 80
            and image.pixelColor(x, y).blue() < 80
        )
    )
    assert transparent > total * 0.3, (mode, transparent, total)
    assert red_chrome < total * 0.1, (mode, red_chrome, total)


def test_sidebar_toggle_shares_the_icon_column(visual_main_win):
    from PySide6.QtWidgets import QStyle, QStyleOptionButton

    from system_sl.frontend.gui.main import RAIL_COLLAPSED_WIDTH

    win = visual_main_win

    def contents_rect(button):
        option = QStyleOptionButton()
        option.initFrom(button)
        return button.style().subElementRect(
            QStyle.SubElement.SE_PushButtonContents, option, button
        )

    for collapsed in (False, True):
        if win.sidebar_collapsed != collapsed:
            win._toggle_sidebar()
            _pump(
                lambda: win._sidebar.width()
                == (RAIL_COLLAPSED_WIDTH if collapsed else 196),
                2.0,
            )
        toggle = win.sidebar_toggle
        toggle_center = toggle.x() + contents_rect(toggle).center().x()
        for button in (win.task_button, win.intel_button, win.theme_quick_btn):
            contents = contents_rect(button)
            icon_center = button.x() + contents.left() + button.iconSize().width() / 2
            assert abs(icon_center - toggle_center) <= 1, (collapsed, button.objectName())
            assert button.height() == toggle.height()


def test_switching_dark_to_light_restyles_the_tasks_page(visual_main_win, monkeypatch):
    from system_sl.frontend.gui.tab_workspace import SETTINGS, TASKS

    win = visual_main_win
    app = QApplication.instance()
    win.resize(1200, 800)
    win.tab_workspace.open_or_focus(TASKS)
    app.processEvents()
    page = win.tab_workspace.get_page(TASKS)

    def matrix_pixel():
        app.processEvents()
        point = page.matrix.mapTo(win, page.matrix.rect().center())
        return win.grab().toImage().pixelColor(point.x(), point.y())

    win.theme_manager.set_mode("dark", persist=False)
    assert _pump(lambda: matrix_pixel().lightness() < 40, 2.0), matrix_pixel().name()

    # Simulate an earlier theme target failing: the rest of the pages must
    # still repaint, and Tasks must not stay black on a Light shell.
    monkeypatch.setattr(
        win._corner_overlay,
        "refresh_theme",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("broken target")),
    )
    win.theme_manager.set_mode("light", persist=False)
    assert _pump(lambda: matrix_pixel().lightness() > 200, 2.0), matrix_pixel().name()
    assert "#f7f7f9" in page.axis_frame.styleSheet()

    # A page whose generation is behind retries on show even if it missed the
    # theme-change signal entirely.
    win.theme_manager.set_mode("dark", persist=False)
    page._applied_theme_generation = -1
    win.tab_workspace.open_or_focus(SETTINGS)
    win.tab_workspace.open_or_focus(TASKS)
    app.processEvents()
    assert page._applied_theme_generation > 0
    assert "#121418" in page.axis_frame.styleSheet()
