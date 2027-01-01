"""Desktop-motion regression: animations must never blank content or stick geometry.

Offscreen CI normally short-circuits motion, which previously hid a garbage
collection bug: a QGraphicsOpacityEffect stayed at 0.0 on tab panes and a
parallel width animation left the sidebar stuck mid-collapse. These tests force
the desktop motion path on and verify real rendered pixels.
"""

from __future__ import annotations

import gc
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect  # noqa: E402

import system_sl.chatbot.memory as memory_mod  # noqa: E402
import system_sl.core.goals as goals_mod  # noqa: E402
import system_sl.core.priority_engine_new as engine  # noqa: E402
import system_sl.core.tasks as tasks_mod  # noqa: E402
import system_sl.utils as utils  # noqa: E402
import system_sl.utils.tab_session as tab_session  # noqa: E402
from system_sl.frontend.gui import motion  # noqa: E402
from system_sl.utils import worker_threads  # noqa: E402


def _pump(cond, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def desktop_main_win(tmp_path, monkeypatch):
    """MainWindow with real animations enabled and app data isolated."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(motion, "motion_enabled", lambda *args, **kwargs: True)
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
    window._shutdown_for_quit()
    window.deleteLater()
    app.processEvents()
    assert worker_threads.wait_for_workers(5000)
    memory_mod.close_checkpointer()


def test_desktop_motion_never_blanks_content_or_sticks_sidebar(desktop_main_win):
    from PySide6.QtWidgets import QWidget

    win = desktop_main_win
    # Use a wide desktop window so the responsive shell leaves the sidebar
    # expanded; this test exercises the manual toggle animation itself.
    win.resize(1200, 800)
    assert _pump(lambda: not win._effective_sidebar_collapsed(), 2.0)

    # Force several tab switches so fade_in / animation lifetime is exercised.
    win.task_button.click()
    _pump(lambda: win.tab_workspace.current_index() >= 0)
    win.intel_button.click()
    _pump(lambda: win.tab_workspace.current_index() >= 0)
    win.settings_button.click()
    _pump(lambda: win.tab_workspace.current_index() >= 0)

    # Collapse the sidebar and let any running animation finish or time out.
    from system_sl.frontend.gui.main import RAIL_COLLAPSED_WIDTH as _rail

    win._toggle_sidebar()
    expected_width = _rail
    assert _pump(lambda: win._sidebar.width() == expected_width, 2.0), (
        win._sidebar.width(),
        expected_width,
    )
    gc.collect()
    _pump(lambda: True, 0.25)

    # (a) No leftover transparent opacity effect on any widget.
    stuck = [
        (w.objectName() or type(w).__name__, w.graphicsEffect().opacity())
        for w in win.findChildren(QWidget)
        if isinstance(w.graphicsEffect(), QGraphicsOpacityEffect)
        and w.graphicsEffect().opacity() < 1.0
    ]
    assert stuck == []

    # (b) Sidebar settled at exact collapsed rail width.
    assert win._sidebar.minimumWidth() == expected_width
    assert win._sidebar.maximumWidth() == expected_width
    assert 44 <= expected_width <= 60

    # (c) Main window grab renders real (non-blank) content, not a flat void.
    image = win.grab().toImage()
    samples = {
        image.pixelColor(x, y).name()
        for y in range(0, image.height(), 17)
        for x in range(0, image.width(), 17)
    }
    assert len(samples) > 8, len(samples)
    assert win.sidebar_toggle.isVisible()

    # Expand back and verify no stuck geometry either.
    win._toggle_sidebar()
    assert _pump(lambda: win._sidebar.maximumWidth() > expected_width + 50, 2.0)
    gc.collect()
    stuck_after = [
        w for w in win.findChildren(QWidget)
        if isinstance(w.graphicsEffect(), QGraphicsOpacityEffect)
        and w.graphicsEffect().opacity() < 1.0
    ]
    assert stuck_after == []


def test_responsive_shell_collapses_and_restores_panels(desktop_main_win, monkeypatch):
    from PySide6.QtCore import QEvent

    win = desktop_main_win
    win.resize(1200, 800)
    assert _pump(lambda: not win.agent_dock.isHidden(), 2.0)
    assert not win._effective_sidebar_collapsed()

    # Below the dock breakpoint the dock auto-collapses, sidebar stays open.
    win.resize(900, 800)
    assert _pump(lambda: win.agent_dock.isHidden(), 2.0)
    assert not win._effective_sidebar_collapsed()

    # Below the sidebar breakpoint both side panels are rails/hidden.
    win.resize(800, 800)
    assert _pump(lambda: win._effective_sidebar_collapsed(), 2.0)

    # Widening restores what the user had open.
    win.resize(1200, 800)
    assert _pump(lambda: not win.agent_dock.isHidden(), 2.0)
    assert _pump(lambda: not win._effective_sidebar_collapsed(), 2.0)

    # Geometry changes while minimised must not collapse the restored panels.
    monkeypatch.setattr(win, "isMinimized", lambda: True)
    win.resize(700, 500)
    QApplication.processEvents()
    assert not win.agent_dock.isHidden()
    assert not win._effective_sidebar_collapsed()

    monkeypatch.setattr(win, "isMinimized", lambda: False)
    QApplication.sendEvent(win, QEvent(QEvent.Type.WindowStateChange))
    assert _pump(lambda: win.agent_dock.isHidden(), 2.0)
    assert _pump(lambda: win._effective_sidebar_collapsed(), 2.0)
