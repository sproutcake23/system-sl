"""Stage 4 tests for PySide6 GUI integration with goal_engine and priority_engine."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import system_sl.core.goals as goals_mod  # noqa: E402
import system_sl.core.priority_engine_new as engine  # noqa: E402
import system_sl.core.tasks as tasks  # noqa: E402
import system_sl.core.vector_converter as vc  # noqa: E402
import system_sl.utils as utils  # noqa: E402
from system_sl.utils import worker_threads  # noqa: E402


class FakeSentenceTransformer:
    def __init__(self, vectors: dict[str, list[float]]):
        self.vectors = vectors

    def encode(self, text: str, normalize_embeddings: bool = True):
        assert normalize_embeddings is True
        return np.asarray(
            self.vectors.get(text, [0.0, 0.0, 1.0]), dtype=np.float32
        )


def _pump(cond, timeout_s: float = 3.0) -> bool:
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
def gui_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tasks, "TASKS_FILE_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(tasks, "TASK_ORDER_FILE_PATH", str(tmp_path / "task_order.json"))
    monkeypatch.setattr(
        tasks, "COMPLETED_TASKS_FILE_PATH", str(tmp_path / "completed_tasks.json")
    )
    monkeypatch.setattr(tasks, "TASKS_LOCK_PATH", str(tmp_path / "tasks.lock"))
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
    monkeypatch.setattr(goals_mod, "GOALS_LOCK_PATH", str(tmp_path / "tasks.lock"))
    monkeypatch.setattr(
        engine, "PRIORITIZE_FILE_PATH", str(tmp_path / "prioritize.json")
    )
    monkeypatch.setattr(
        utils, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )
    QApplication.instance() or QApplication([])
    yield tmp_path
    assert worker_threads.wait_for_workers(5000)
    _pump(lambda: not worker_threads._live, 2.0)


def test_stage2_shims_are_removed():
    import importlib

    for mod_name in (
        "system_sl.core.ranking_config",
        "system_sl.core.importance",
    ):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(mod_name)

    assert not hasattr(tasks, "load_display_order")
    assert not hasattr(tasks, "save_manual_order")
    assert not hasattr(tasks, "load_manual_order")


def _matrix_rows(window):
    """Yield ``(quadrant, item)`` for every task row rendered in the matrix."""
    for quadrant, panel in window.matrix.panels().items():
        rows = panel.list
        for index in range(rows.count()):
            yield quadrant, rows.item(index)


def test_tasks_window_add_and_strict_ranking(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow, _RANK_ROLE

    vectors = {
        "Learn Docker": [1.0, 0.0, 0.0],
        "Build Dockerfile": [0.55, float(np.sqrt(1 - 0.55**2)), 0.0],
        "Docker network notes": [0.49, float(np.sqrt(1 - 0.49**2)), 0.0],
        "Pay electric bill": [0.1, float(np.sqrt(1 - 0.1**2)), 0.0],
    }
    embedder = vc.make_embedder(FakeSentenceTransformer(vectors))
    goal = goals_mod.add_goal(
        "Learn Docker", 5, embedder=embedder, today=date.today() - timedelta(days=10)
    )

    window = TasksWindow(embedder=embedder)
    window.show()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    # 1. AUTO match -> linked automatically, reported in the status line
    window.title_input.setText("Build Dockerfile")
    idx_heavy = window.weight_combo.findData("heavy")
    window.weight_combo.setCurrentIndex(idx_heavy)
    window._on_add()
    assert _pump(lambda: getattr(window, "_pending_adds", 0) == 0)
    assert "auto-linked to goal: Learn Docker" in window.status_label.text()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    # 2. SUGGEST match -> surfaced in the status line, task stays unlinked
    window.title_input.setText("Docker network notes")
    idx_light = window.weight_combo.findData("light")
    window.weight_combo.setCurrentIndex(idx_light)
    window._on_add()
    assert _pump(lambda: getattr(window, "_pending_adds", 0) == 0)
    assert "suggested goal: Learn Docker" in window.status_label.text()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    stored = {t["title"]: t for t in tasks.load_tasks()}
    assert stored["Build Dockerfile"]["goal_id"] == goal.id
    assert stored["Build Dockerfile"]["goal_source"] == "auto"
    assert stored["Docker network notes"]["goal_id"] is None

    # 3. Add imminent task (due in 2h, low alignment -> Q3 but IMMINENT -> #1)
    tasks.add_tasks(
        "general",
        "Pay electric bill",
        deadline=(datetime.now() + timedelta(hours=2)).isoformat(),
        cognitive_weight="light",
    )
    window._refresh_list()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    # Toggle Low-Energy ON
    window._on_toggle_low_energy()
    assert goals_mod.is_low_energy_active() is True
    assert "Low-Energy: ON" in window.low_energy_button.text()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    # Strict rank_tasks() order: the imminent task takes #1 regardless of
    # quadrant, and do-now scores descend from there.
    titles_in_order = [t["title"] for t in window._order]
    assert titles_in_order[0] == "Pay electric bill"
    by_title = {t["title"]: t for t in window._order}
    assert by_title["Pay electric bill"]["imminent"] is True
    do_now = [t["do_now_score"] for t in window._order]
    assert do_now == sorted(do_now, reverse=True)

    # Low-energy lowers the heavy task's fit factor, but its goal alignment +
    # stalled boost still outrank the unlinked light task.
    assert by_title["Build Dockerfile"]["fits_now"] is False
    assert by_title["Docker network notes"]["fits_now"] is True
    assert "heavy for low-energy" in by_title["Build Dockerfile"]["reason"]
    assert titles_in_order.index("Build Dockerfile") < titles_in_order.index(
        "Docker network notes"
    )

    row_texts = {}
    for _quadrant, item in _matrix_rows(window):
        row_texts[item.text()] = item
    assert set(row_texts) == {t["title"] for t in window._order}
    # The context badge renders as icon + coloured text, so its label lives in
    # the tooltip rather than in QLabel.text().
    assert any(
        name in window.context_badge.toolTip()
        for name in ("GROWTH", "PRESSURE", "RECOVERY")
    )

    # Every ranked task is rendered exactly once, in its quadrant panel, with
    # its rank and reason (shown as the row tooltip) intact.
    assert sorted(t["rank"] for t in window._order) == list(
        range(1, len(window._order) + 1)
    )
    for quadrant, item in _matrix_rows(window):
        task = next(t for t in window._order if t["title"] == item.text())
        assert quadrant == task["quadrant"]
        assert item.data(_RANK_ROLE) == task["rank"]
        assert item.toolTip() == task["reason"]

    window.shutdown(timeout_ms=2000)
    window.close()
    window.deleteLater()


def test_low_energy_off_has_no_redundant_status_line(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow

    embedder = vc.make_embedder(FakeSentenceTransformer({}))
    goals_mod.set_low_energy(True)
    window = TasksWindow(embedder=embedder)
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    window._set_status("Low-Energy Mode ON (4h) — prioritizing lighter tasks.")
    window._on_toggle_low_energy()  # ON -> OFF
    assert goals_mod.is_low_energy_active() is False
    assert "full strength restored" not in window.status_label.text()
    assert "Low-Energy Mode ON" not in window.status_label.text()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    window.shutdown(timeout_ms=2000)
    window.close()
    window.deleteLater()


def test_tasks_window_manual_goal_link_and_unlink(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow

    embedder = vc.make_embedder(
        FakeSentenceTransformer({"Learn Docker": [1.0, 0.0, 0.0]})
    )
    goal = goals_mod.add_goal("Learn Docker", 4, embedder=embedder)
    tasks.add_tasks("study", "Write notes", cognitive_weight="light")
    task_id = tasks.load_tasks()[0]["id"]

    tasks.set_task_goal(task_id, goal.id)
    assert tasks.load_tasks()[0]["goal_id"] == goal.id
    assert tasks.load_tasks()[0]["goal_source"] == "manual"

    window = TasksWindow(embedder=embedder)
    window.show()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)
    rows = {item.text(): item for _quadrant, item in _matrix_rows(window)}
    assert "goal: Learn Docker" in rows["Write notes"].toolTip()

    tasks.set_task_goal(task_id, None)
    assert tasks.load_tasks()[0]["goal_id"] is None
    assert tasks.load_tasks()[0]["goal_source"] == "manual"
    window.shutdown(timeout_ms=2000)
    window.close()
    window.deleteLater()


def test_goals_manager_window_crud_and_live_states(gui_env):
    from system_sl.frontend.gui.popup_windows import GoalsManagerWindow

    embedder = vc.make_embedder(
        FakeSentenceTransformer({"Learn Rust": [1.0, 0.0, 0.0]})
    )
    window = GoalsManagerWindow(embedder=embedder)

    window.goal_input.setText("Learn Rust")
    idx_5 = window.impact_combo.findData(5)
    window.impact_combo.setCurrentIndex(idx_5)
    window._on_add_goal()
    assert _pump(
        lambda: getattr(window, "_pending_goal_ops", 0) == 0
        and not getattr(window, "_goals_refreshing", False)
    )

    goals = goals_mod.load_goals()
    assert len(goals) == 1
    assert goals[0].text == "Learn Rust"
    assert goals[0].impact == 5
    assert window.goals_table.rowCount() == 1
    assert window.goals_table.item(0, 2).text() == "ON TRACK"

    # Simulate 10 days later with a pending task -> STALLED
    tasks.add_tasks("study", "Read Rust book", goal_id=goals[0].id, goal_source="manual")
    window.refresh_goals(today=date.today() + timedelta(days=10))
    assert _pump(lambda: not getattr(window, "_goals_refreshing", False))
    assert window.goals_table.item(0, 2).text() == "STALLED"
    assert window.goals_table.item(0, 3).text() == "1"

    # Delete goal unlinks task
    window.delete_goal_by_id(goals[0].id)
    assert _pump(lambda: not getattr(window, "_goals_refreshing", False))
    assert goals_mod.load_goals() == []
    assert tasks.load_tasks()[0]["goal_id"] is None
    window.deleteLater()


def test_main_window_startup_reminders_and_snooze(gui_env):
    from system_sl.frontend.gui.main import MainWindow
    from system_sl.frontend.gui.toast import NotificationToast

    embedder = vc.make_embedder(
        FakeSentenceTransformer({"Ship MVP": [1.0, 0.0, 0.0]})
    )
    old_day = date(2026, 5, 1)
    goals_mod.add_goal("Ship MVP", 5, embedder=embedder, today=old_day)

    main_win = MainWindow()
    main_win.show()
    day_8 = date(2026, 5, 9)
    # Non-blocking: schedules the reminder check and centers its card in the app.
    assert main_win.check_startup_reminders(today=day_8) is None
    assert _pump(lambda: bool(main_win.findChildren(NotificationToast)))
    toast = main_win.findChildren(NotificationToast)[-1]
    assert "Ship MVP" in toast.message_label.text()
    assert toast.action_button is not None
    assert toast.action_button.text() == "Manage Goals"
    assert abs(toast.x() + toast.width() / 2 - main_win.width() / 2) <= 1
    assert abs(toast.y() + toast.height() / 2 - main_win.height() / 2) <= 1

    updated = goals_mod.load_goals()[0]
    assert updated.last_reminded_at in (day_8, date.today())

    # Rate-limited: second check on next day shows no extra toast.
    before_count = len(main_win.findChildren(NotificationToast))
    assert (
        main_win.check_startup_reminders(
            today=updated.last_reminded_at + timedelta(days=1)
        )
        is None
    )
    assert _pump(
        lambda: len(main_win.findChildren(NotificationToast)) == before_count,
        timeout_s=0.3,
    )

    toast.dismiss()
    main_win._shutdown_for_quit()
    main_win.deleteLater()


def test_motion_short_circuits_offscreen(gui_env, monkeypatch):
    from PySide6.QtWidgets import QLabel

    from system_sl.frontend.gui import motion

    assert motion.motion_enabled() is False
    widget = QLabel("Sidebar")
    finished = []
    result = motion.animate_property(widget, b"maximumWidth", 64, on_finished=lambda: finished.append(True))
    assert result is None
    assert widget.maximumWidth() == 64
    assert finished == [True]

    width_finished = []
    assert motion.animate_width(widget, 120, on_finished=lambda: width_finished.append(True)) is None
    assert widget.minimumWidth() == 120 and widget.maximumWidth() == 120
    assert width_finished == [True]

    motion.fade_in(widget)
    assert widget.graphicsEffect() is None

    # Reduced-motion setting disables motion even outside offscreen CI.
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setenv("SYSTEM_SL_REDUCE_MOTION", "1")
    assert motion.motion_enabled() is False


def test_animate_width_fallback_does_not_touch_deleted_group(gui_env, monkeypatch, capfd):
    """A finished/cancelled width animation must not leave its fallback armed.

    Regression: animate_width's safety timer fired ~150ms after the
    QParallelAnimationGroup had already been deleted (DeleteWhenStopped)
    and raised ``RuntimeError: ... already deleted`` from its slot.
    """
    import time

    from PySide6.QtWidgets import QWidget

    from system_sl.frontend.gui import motion

    monkeypatch.setattr(motion, "motion_enabled", lambda settings=None: True)

    widget = QWidget()
    widget.resize(200, 100)
    widget.show()
    QApplication.processEvents()

    def _pump_ms(ms: int) -> None:
        deadline = time.monotonic() + ms / 1000
        while time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        QApplication.processEvents()

    motion.animate_width(widget, 64)
    _pump_ms(600)
    assert widget.minimumWidth() == 64
    assert widget.maximumWidth() == 64

    # A superseding animation cancels the first; neither fallback may fire
    # against a deleted group afterwards.
    motion.animate_width(widget, 120)
    motion.animate_width(widget, 80)
    _pump_ms(600)
    assert widget.minimumWidth() == 80
    assert widget.maximumWidth() == 80

    captured = capfd.readouterr()
    # Scope to this regression: other tests' async callbacks can legitimately
    # log unrelated deleted-object noise while we pump the event loop.
    assert "QParallelAnimationGroup) already deleted" not in captured.err
    assert "motion.py" not in captured.err

    widget.deleteLater()
    QApplication.processEvents()


def test_task_row_delegate_paints_offscreen(gui_env):
    """Painting a populated task row must not raise (flag/deadline/chip/G paths).

    Regression: the priority flag used ``drawPolygon`` with varargs points,
    which PySide6 rejects; in the live event loop Qt swallows the exception
    into a printed traceback and the rest of the row never paints.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QImage, QPainter
    from PySide6.QtWidgets import QListWidget, QListWidgetItem, QStyleOptionViewItem

    from system_sl.frontend.gui import popup_windows as pw

    deadline = (date.today() + timedelta(days=1)).isoformat()
    for weight in ("heavy", "medium", "light"):
        view = QListWidget()
        delegate = pw._TaskRowDelegate(view, rank_chip_width=18)
        view.setItemDelegate(delegate)

        item = QListWidgetItem("Write the report")
        item.setData(Qt.ItemDataRole.UserRole, "task-1")
        item.setData(pw._ROW_KIND_ROLE, "task")
        item.setData(pw._RANK_ROLE, 1)
        item.setData(pw._LOCAL_RANK_ROLE, 1)
        item.setData(pw._INTENSITY_ROLE, 0.8)
        item.setData(
            pw._TASK_META_ROLE,
            {
                "goal_name": "Ship v2",
                "goal_source": "confirmed",
                "cognitive_weight": weight,
                "deadline": deadline,
                "quadrant": "Q1",
            },
        )
        item.setData(pw._CATEGORY_ROLE, "work")
        item.setData(pw._DEADLINE_ROLE, deadline)
        item.setData(pw._WEIGHT_ROLE, weight)
        item.setData(pw._DONE_ROLE, False)
        view.addItem(item)

        image = QImage(340, 28, QImage.Format.Format_ARGB32)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        try:
            option = QStyleOptionViewItem()
            option.rect = image.rect()
            option.widget = view
            delegate.paint(painter, option, view.indexFromItem(item))
        finally:
            painter.end()

        painted = sum(
            1
            for y in range(image.height())
            for x in range(image.width())
            if image.pixelColor(x, y).alpha() > 0
        )
        assert painted > 100, f"row did not paint for weight={weight}"
        view.deleteLater()
