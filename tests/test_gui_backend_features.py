"""Tests for newly wired backend features in the PySide6 GUI."""

from __future__ import annotations

import os
from datetime import date, timedelta

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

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


def test_suggest_bar_confirm_and_dismiss_and_description(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow, _TaskRowDelegate

    vectors = {
        "Learn Docker": [1.0, 0.0, 0.0],
        "Docker network notes. Bridge setup": [0.45, float(np.sqrt(1 - 0.45**2)), 0.0],
        "Container tips": [0.42, float(np.sqrt(1 - 0.42**2)), 0.0],
    }
    embedder = vc.make_embedder(FakeSentenceTransformer(vectors))
    goal = goals_mod.add_goal(
        "Learn Docker", 5, embedder=embedder, today=date.today() - timedelta(days=10)
    )

    window = TasksWindow(embedder=embedder)
    window.show()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    # Context badge renders visible text alongside its icon.
    assert "GROWTH" in window.context_badge.text()

    # Add task with description -> SUGGEST match -> bar shown, still unlinked.
    window.notes_toggle_button.setChecked(True)
    window.title_input.setText("Docker network notes")
    window.description_input.setText("Bridge setup")
    window._on_add()
    assert _pump(
        lambda: getattr(window, "_pending_adds", 0) == 0
        and window._ranking_thread is None
        and not window._refresh_pending
    )

    assert not window.suggestion_bar.isHidden()
    assert "Learn Docker" in window.suggestion_label.text()
    stored = {t["title"]: t for t in tasks.load_tasks()}
    assert stored["Docker network notes"]["description"] == "Bridge setup"
    assert stored["Docker network notes"]["goal_id"] is None

    # Confirming persists goal_source="confirmed" and goal_match_score.
    window._on_confirm_suggestion()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)
    assert window.suggestion_bar.isHidden()
    stored = {t["title"]: t for t in tasks.load_tasks()}
    assert stored["Docker network notes"]["goal_id"] == goal.id
    assert stored["Docker network notes"]["goal_source"] == "confirmed"
    assert pytest.approx(stored["Docker network notes"]["goal_match_score"], abs=1e-4) == 0.45

    # Add another SUGGEST task and dismiss -> stays unlinked.
    window.title_input.setText("Container tips")
    window._on_add()
    assert _pump(
        lambda: getattr(window, "_pending_adds", 0) == 0
        and window._ranking_thread is None
        and not window._refresh_pending
    )
    assert not window.suggestion_bar.isHidden()
    window._on_dismiss_suggestion()
    assert window.suggestion_bar.isHidden()
    stored = {t["title"]: t for t in tasks.load_tasks()}
    assert stored["Container tips"]["goal_id"] is None

    # Payload exposes persisted suggestion for unlinked task + badges render it.
    ranked = {t["title"]: t for t in window._order}
    assert ranked["Container tips"]["suggested_goal_id"] == goal.id
    sug_badges = _TaskRowDelegate._build_badges(ranked["Container tips"])
    assert any(label.startswith("? ") and kind == "suggest" for label, kind in sug_badges)

    conf_badges = _TaskRowDelegate._build_badges(ranked["Docker network notes"])
    assert any(label.startswith("✓ ") and kind == "goal" for label, kind in conf_badges)
    assert any(label == "STALLED" for label, _ in conf_badges)

    # Selecting the confirmed task populates the inspector strip.
    window.matrix.set_selected_key(ranked["Docker network notes"]["id"])
    QApplication.processEvents()
    assert not window.details_bar.isHidden()
    assert "Goal: Learn Docker" in window.details_label.text()
    assert "Why " in window.details_label.text()

    # Header button reflects remaining SUGGEST tasks.
    assert not window.review_suggested_button.isHidden()
    assert window.review_suggested_button.text() == "Suggested (1)"

    # Add a second goal and manually match a SUGGEST task to that DIFFERENT goal inline.
    other_goal = goals_mod.add_goal("Learn Kubernetes", 4, embedder=embedder)
    window._dismissed_suggestions.clear()
    window.matrix.set_selected_key(ranked["Container tips"]["id"])
    QApplication.processEvents()
    assert not window.suggestion_bar.isHidden()
    idx_other = window.suggestion_goal_combo.findData(other_goal.id)
    assert idx_other >= 0
    window.suggestion_goal_combo.setCurrentIndex(idx_other)
    window._on_manual_match_suggestion()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    stored = {t["title"]: t for t in tasks.load_tasks()}
    assert stored["Container tips"]["goal_id"] == other_goal.id
    assert stored["Container tips"]["goal_source"] == "manual"
    assert window.review_suggested_button.isHidden()
    manual_badges = _TaskRowDelegate._build_badges(
        {t["title"]: t for t in window._order}["Container tips"]
    )
    assert any(label.startswith("★ ") and kind == "goal" for label, kind in manual_badges)

    window.shutdown(timeout_ms=2000)
    window.close()
    window.deleteLater()


def test_goals_manager_extra_columns_and_check_reminders(gui_env):
    from system_sl.frontend.gui.popup_windows import GoalsManagerWindow

    embedder = vc.make_embedder(
        FakeSentenceTransformer({"Learn Rust": [1.0, 0.0, 0.0]})
    )
    goal = goals_mod.add_goal("Learn Rust", 4, embedder=embedder, today=date.today())
    goals_mod.update_goal(goal.id, plan_window_days=3, progress_window_days=14)

    window = GoalsManagerWindow(embedder=embedder)
    assert _pump(lambda: not getattr(window, "_goals_refreshing", False))
    assert window.goals_table.columnCount() == 8
    assert window.goals_table.item(0, 5).text().endswith("d ago")
    assert window.goals_table.item(0, 6).text() == "3d / 14d"

    window._on_check_reminders()
    assert "No goals need neglect reminders" in window.status_label.text()
    window.deleteLater()


def test_engine_settings_page_save_validate_and_reset(gui_env):
    from goal_engine import Settings as GoalSettings
    from priority_engine import PrioritySettings
    from system_sl.frontend.gui.settings_window import SettingsPane

    pane = SettingsPane(QWidget())
    assert pane.ENGINE_TAB == 2
    assert pane.tabs.tabText(pane.ENGINE_TAB) == "Goals"

    saved_events = []
    pane.engine_saved.connect(lambda: saved_events.append(True))

    page = pane.engine_page
    page.t_low_spin.setValue(0.28)
    page.t_high_spin.setValue(0.42)
    page.t_ref_spin.setValue(0.60)
    page.baseline_imp_spin.setValue(0.20)
    page.tau_spin.setValue(4.0)
    page.matrix_style_combo.setCurrentIndex(1)  # top_below
    page._on_save()

    assert saved_events == [True]
    gs = GoalSettings.load(goals_mod.GOAL_SETTINGS_FILE_PATH)
    assert gs.t_low == pytest.approx(0.28)
    assert gs.t_high == pytest.approx(0.42)
    assert gs.t_ref == pytest.approx(0.60)
    ps = PrioritySettings.load(goals_mod.PRIORITY_SETTINGS_FILE_PATH)
    assert ps.baseline_importance == pytest.approx(0.20)
    assert ps.urgency_tau_days == pytest.approx(4.0)
    assert (
        QSettings("system-sl", "AppConfig").value("matrix_layout_style")
        == "top_below"
    )

    # Validation rejects t_low >= t_high without saving.
    page.t_low_spin.setValue(0.55)
    page.t_high_spin.setValue(0.45)
    page._on_save()
    assert "Could not save settings" in page.status_label.text()
    assert GoalSettings.load(goals_mod.GOAL_SETTINGS_FILE_PATH).t_low == pytest.approx(0.28)

    # Reset loads library defaults.
    page._on_reset_defaults()
    assert page.baseline_imp_spin.value() == pytest.approx(PrioritySettings().baseline_importance)
    assert page.t_low_spin.value() == pytest.approx(GoalSettings().t_low)

    pane.shutdown_threads()
    pane.deleteLater()


def test_quadrant_headers_next_up_why_here_and_badges(gui_env):
    from datetime import datetime
    from system_sl.frontend.gui.popup_windows import (
        TasksWindow,
        _LOCAL_RANK_ROLE,
        _RANK_ROLE,
        _TaskRowDelegate,
        _why_here_reason,
    )

    embedder = vc.make_embedder(
        FakeSentenceTransformer(
            {
                "Finish capstone": [1.0, 0.0, 0.0],
                "Write thesis": [0.95, float(np.sqrt(1 - 0.95**2)), 0.0],
                "Related notes": [0.42, float(np.sqrt(1 - 0.42**2)), 0.0],
                "Pay bill": [0.0, 1.0, 0.0],
            }
        )
    )
    goals_mod.add_goal(
        "Finish capstone", 5, embedder=embedder, today=date.today() - timedelta(days=10)
    )
    tasks.create_task_with_goal_match("Write thesis", "heavy", embedder=embedder)
    tasks.create_task_with_goal_match("Related notes", "light", embedder=embedder)
    tasks.add_tasks(
        "life",
        "Pay bill",
        deadline=(datetime.now() + timedelta(hours=4)).isoformat(),
        cognitive_weight="light",
    )

    window = TasksWindow(embedder=embedder)
    window.show()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    panels = window.matrix.panels()
    assert panels["Q1"].title_label.text() == "DO NOW · FOCUS"
    assert panels["Q2"].title_label.text() == "PLAN AHEAD"
    assert panels["Q3"].title_label.text() == "URGENT · LOW IMPACT"
    assert panels["Q4"].title_label.text() == "BACKLOG / NOISE"
    assert "STALLED" in panels["Q1"].summary_label.text()
    assert "DUE" in panels["Q3"].summary_label.text()
    assert "PENDING GOAL" in panels["Q4"].summary_label.text()

    # Global focus queue strip shows #1, #2, #3.
    assert not window.next_up_bar.isHidden()
    assert len(window._next_up_buttons) == 3
    assert "#1 " in window._next_up_buttons[0].text()

    # Per-quadrant local ranks restart at 1 while _RANK_ROLE keeps global rank.
    q3_item = panels["Q3"].list.item(0)
    assert q3_item.data(_LOCAL_RANK_ROLE) == 1
    assert q3_item.data(_RANK_ROLE) == 2

    # Inspector prints concise "Why ...:" explanation.
    window._next_up_buttons[1].click()
    QApplication.processEvents()
    assert "Why URGENT · LOW IMPACT: Due soon, no linked goal (low I)" in window.details_label.text()

    # Badges include CORE GOAL and PENDING GOAL.
    ranked = {t["title"]: t for t in window._order}
    core_badges = _TaskRowDelegate._build_badges(ranked["Write thesis"])
    assert any(label == "CORE GOAL" for label, _ in core_badges)
    sug_badges = _TaskRowDelegate._build_badges(ranked["Related notes"])
    assert any(label == "PENDING GOAL" for label, _ in sug_badges)
    assert _why_here_reason(ranked["Related notes"]).startswith("Why BACKLOG: Pending goal match")

    window.shutdown(timeout_ms=2000)
    window.close()
    window.deleteLater()


def test_live_weighted_axes_subtitles_sorting_and_mode_banner(gui_env):
    from datetime import datetime
    from system_sl.frontend.gui.popup_windows import (
        TasksWindow,
        _INTENSITY_ROLE,
        _LOCAL_RANK_ROLE,
        _TASK_META_ROLE,
    )

    embedder = vc.make_embedder(
        FakeSentenceTransformer(
            {
                "Finish thesis": [1.0, 0.0, 0.0],
                "Draft chapter 1": [0.95, float(np.sqrt(1 - 0.95**2)), 0.0],
                "Draft chapter 2": [0.70, float(np.sqrt(1 - 0.70**2)), 0.0],
                "Draft chapter 3": [0.55, float(np.sqrt(1 - 0.55**2)), 0.0],
                "Errand A": [0.0, 1.0, 0.0],
                "Errand B": [0.0, 0.0, 1.0],
            }
        )
    )
    goals_mod.add_goal("Finish thesis", 5, embedder=embedder, today=date.today())
    tasks.create_task_with_goal_match("Draft chapter 1", "medium", embedder=embedder)
    tasks.create_task_with_goal_match("Draft chapter 2", "medium", embedder=embedder)
    tasks.create_task_with_goal_match("Draft chapter 3", "medium", embedder=embedder)
    tasks.add_tasks("life", "Errand A", cognitive_weight="light")
    tasks.add_tasks("life", "Errand B", cognitive_weight="light")

    window = TasksWindow(embedder=embedder)
    window.show()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    # Graph title header & action pills give instant visual identity.
    panels = window.matrix.panels()
    assert window.matrix_title_label.text() == "Priority Matrix"
    assert "Goals 60%" in window.weight_balance_label.text()
    assert "Urgency 40%" in window.weight_balance_label.text()
    assert panels["Q1"].action_pill.text() == "DO FIRST"
    assert panels["Q2"].action_pill.text() == "SCHEDULE"
    assert panels["Q3"].action_pill.text() == "QUICK / DELEGATE"
    assert panels["Q4"].action_pill.text() == "HOLD / DROP"

    # GROWTH mode: Y-axis (Importance 60%) leads over X-axis (Urgency 40%).
    assert "GROWTH MODE — Goals lead today (60% I · 40% U)" in window.context_badge.text()
    assert "URGENT · DUE SOON" in window.x_axis_header.left_label.text()
    assert "NOT URGENT · LATER" in window.x_axis_header.right_label.text()
    assert "TIME / URGENCY (40%)" in window.x_axis_header.center_label.text()
    assert window.x_axis_header.is_primary is False
    assert window.x_axis_header.toolTip()

    assert "High Importance" in window.y_axis_rail.top_label.text()
    assert "(60%)" in window.y_axis_rail.top_label.text()
    assert "Low Importance" in window.y_axis_rail.bottom_label.text()
    assert window.y_axis_rail.is_primary is True
    assert window.y_axis_rail.toolTip()

    # Plain-English subtitles on all 4 quadrants.
    panels = window.matrix.panels()
    assert "High importance & urgent" in panels["Q1"].subtitle_label.text()
    assert "High importance, flexible timing" in panels["Q2"].subtitle_label.text()
    assert "Time-sensitive, not tied to a goal" in panels["Q3"].subtitle_label.text()
    assert "Low urgency & unlinked" in panels["Q4"].subtitle_label.text()

    # Compact '?' help button present right next to the mode banner.
    assert window.how_ranking_works_button.text() == "?"

    # Strict non-increasing intra-quadrant do_now_score ordering + local ranks + intensity.
    for _q, panel in panels.items():
        scores = []
        for idx in range(panel.list.count()):
            item = panel.list.item(idx)
            assert item.data(_LOCAL_RANK_ROLE) == idx + 1
            intensity = item.data(_INTENSITY_ROLE)
            assert 0.0 < intensity <= 1.0
            meta = item.data(_TASK_META_ROLE)
            scores.append(float(meta["do_now_score"]))
        assert scores == sorted(scores, reverse=True)

    # Trigger PRESSURE mode with 2 due-soon tasks -> X-axis (Urgency 65%) leads.
    tasks.add_tasks(
        "life",
        "Submit form",
        deadline=(datetime.now() + timedelta(hours=3)).isoformat(),
        cognitive_weight="light",
    )
    tasks.add_tasks(
        "life",
        "Renew pass",
        deadline=(datetime.now() + timedelta(hours=5)).isoformat(),
        cognitive_weight="light",
    )
    window._refresh_list()
    assert _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    assert "PRESSURE MODE — Deadlines lead today (65% U · 35% I)" in window.context_badge.text()
    assert "TIME / URGENCY (65%)" in window.x_axis_header.center_label.text()
    assert window.x_axis_header.is_primary is True
    assert "(35%)" in window.y_axis_rail.top_label.text()
    assert window.y_axis_rail.is_primary is False

    # Re-check intra-quadrant non-increasing order in PRESSURE mode.
    for _q, panel in panels.items():
        scores = [
            float(panel.list.item(i).data(_TASK_META_ROLE)["do_now_score"])
            for i in range(panel.list.count())
        ]
        assert scores == sorted(scores, reverse=True)

    window.shutdown(timeout_ms=2000)
    window.close()
    window.deleteLater()


def test_matrix_always_shows_all_four_quadrants_in_fixed_grid(gui_env):
    from system_sl.frontend.gui.popup_windows import _MatrixContainer

    matrix = _MatrixContainer()
    matrix.show()
    QApplication.processEvents()

    # Even with only one quadrant active (or none), all four panels stay
    # visible in the same 2x2 positions; layout style preferences cannot
    # collapse or reflow the matrix.
    for active, style in (
        ([], "side_by_side"),
        (["Q1"], "side_by_side"),
        (["Q1", "Q4"], "top_below"),
        (["Q2", "Q3", "Q4"], "side_by_side"),
    ):
        matrix.relayout(active, style=style)
        QApplication.processEvents()
        for q in ("Q1", "Q2", "Q3", "Q4"):
            panel = matrix.panels()[q]
            assert not panel.isHidden()
            idx = matrix._layout.indexOf(panel)
            assert idx >= 0
            row, col, _rows, _cols = matrix._layout.getItemPosition(idx)
            expected = {
                "Q1": (0, 0),
                "Q2": (0, 1),
                "Q3": (1, 0),
                "Q4": (1, 1),
            }[q]
            assert (row, col) == expected

    matrix.close()
    matrix.deleteLater()
