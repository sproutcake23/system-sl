"""Tests for the clean task rows, full composer, and post-ranking breakdown."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QSpinBox, QWidget, QVBoxLayout  # noqa: E402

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
        return np.asarray(self.vectors.get(text, [0.0, 0.0, 1.0]), dtype=np.float32)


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
    monkeypatch.setattr(engine, "PRIORITIZE_FILE_PATH", str(tmp_path / "prioritize.json"))
    monkeypatch.setattr(utils, "get_tasks_file_path", lambda name: str(tmp_path / name))
    QApplication.instance() or QApplication([])
    yield tmp_path
    assert worker_threads.wait_for_workers(5000)
    _pump(lambda: not worker_threads._live, 2.0)


def test_composer_controls_have_visible_width(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow

    embedder = vc.make_embedder(FakeSentenceTransformer({"Learn Docker": [1.0, 0.0, 0.0]}))
    goal = goals_mod.add_goal("Learn Docker", 4, embedder=embedder)
    window = TasksWindow(embedder=embedder)
    window.resize(1200, 700)
    window.show()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)
    QApplication.processEvents()

    assert window.title_input.parent() is window.bottom_bar
    assert window.weight_combo.width() > 0
    assert window.goal_combo.width() > 0
    assert window.deadline_check.isVisible()
    assert window.deadline_edit.width() > 0
    # Both composer rows must be installed in the bar; an unparented layout
    # silently collapses the bar and pushes its controls off-screen.
    assert window.bottom_bar.layout().indexOf(window.bar_layout) >= 0
    assert window.title_input.isVisible()
    assert window.weight_combo.isVisible()
    assert window.notes_toggle_button.text() == "Description"
    assert window.goal_combo.findData("__auto__") >= 0
    assert window.goal_combo.findData(None) >= 0
    assert window.goal_combo.findData(goal.id) >= 0

    # Ticking Deadline enables the picker; ticking Time adds HH:MM.
    window.deadline_check.setChecked(True)
    assert window.deadline_edit.isEnabled()
    assert window.deadline_edit.displayFormat() == "yyyy-MM-dd"
    window.deadline_time_check.setChecked(True)
    assert window.deadline_edit.displayFormat() == "yyyy-MM-dd HH:mm"

    # Narrow bars move the option controls to a second row instead of collapsing.
    window._set_bar_compact(True)
    QApplication.processEvents()
    assert window.weight_combo.width() > 0
    assert window.deadline_edit.width() > 0
    window.shutdown(timeout_ms=2000)
    window.close()


def test_matrix_compacts_when_narrow_and_restores_when_widened(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow

    embedder = vc.make_embedder(FakeSentenceTransformer({}))
    host = QWidget()
    layout = QVBoxLayout(host)
    window = TasksWindow(embedder=embedder, parent=host)
    layout.addWidget(window)
    host.resize(1200, 700)
    host.show()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)
    QApplication.processEvents()
    assert window.axis_corner.width() == 112
    assert not window.x_axis_header.left_label.isHidden()

    host.resize(700, 600)
    _pump(lambda: window.axis_corner.width() == 84)
    assert window.y_axis_rail.width() == 84
    assert window.x_axis_header.left_label.isHidden()
    assert window.x_axis_header.right_label.isHidden()

    host.resize(1200, 700)
    _pump(lambda: window.axis_corner.width() == 112)
    assert not window.x_axis_header.left_label.isHidden()
    window.shutdown(timeout_ms=2000)
    host.close()


def test_composer_manual_goal_and_timed_deadline(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow

    embedder = vc.make_embedder(FakeSentenceTransformer({"Learn Docker": [1.0, 0.0, 0.0]}))
    goal = goals_mod.add_goal("Learn Docker", 4, embedder=embedder)
    window = TasksWindow(embedder=embedder)
    window.resize(1200, 700)
    window.show()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    # Manual goal link + timed deadline.
    window.title_input.setText("Ship release notes")
    window.goal_combo.setCurrentIndex(window.goal_combo.findData(goal.id))
    window.deadline_check.setChecked(True)
    window.deadline_time_check.setChecked(True)
    due = datetime.now().replace(second=0, microsecond=0) + timedelta(hours=4)
    from PySide6.QtCore import QDateTime

    window.deadline_edit.setDateTime(QDateTime(due))
    window._on_add()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    stored = {t["title"]: t for t in tasks.load_tasks()}["Ship release notes"]
    assert stored["goal_id"] == goal.id
    assert stored["goal_source"] == "manual"
    assert stored["deadline"] == due.strftime("%Y-%m-%d %H:%M")

    # Explicit "No goal" stays unlinked even when auto-match would link it.
    window.title_input.setText("Learn Docker")
    window.goal_combo.setCurrentIndex(window.goal_combo.findData(None))
    window.deadline_check.setChecked(False)
    window._on_add()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)
    stored = {t["title"]: t for t in tasks.load_tasks()}["Learn Docker"]
    assert stored["goal_id"] is None
    assert stored["goal_source"] == "manual"
    assert stored["deadline"] is None

    window.shutdown(timeout_ms=2000)
    window.close()


def test_breakdown_covers_goal_and_priority_inputs(gui_env):
    from system_sl.frontend.gui.popup_windows import TasksWindow

    vectors = {
        "Learn Docker": [1.0, 0.0, 0.0],
        "Learn Docker. Container basics": [1.0, 0.0, 0.0],
    }
    embedder = vc.make_embedder(FakeSentenceTransformer(vectors))
    goals_mod.add_goal(
        "Learn Docker",
        5,
        embedder=embedder,
        today=date.today() - timedelta(days=10),
    )
    window = TasksWindow(embedder=embedder)
    window.show()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    window.title_input.setText("Learn Docker")
    window.description_input.setText("Container basics")
    window.notes_toggle_button.setChecked(True)
    window.weight_combo.setCurrentIndex(window.weight_combo.findData("heavy"))
    window._on_add()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    ranked = {t["title"]: t for t in window._order}["Learn Docker"]
    breakdown = window._task_breakdown(ranked)
    for token in ("Goal: Learn Docker", "Why "):
        assert token in breakdown, token
    for removed in ("Priority:", "Inputs:", "Due:", "description:"):
        assert removed not in breakdown, removed

    # Visible inspector answers only goal + why, in plain language.
    from PySide6.QtWidgets import QLabel

    window._render_task_details(ranked)
    chip_texts = [
        label.text() for label in window.details_content.findChildren(QLabel)
    ]
    assert chip_texts[:2] == ["Goal", "Learn Docker"], chip_texts
    assert "Why" not in chip_texts
    assert len(chip_texts) == 4, chip_texts
    for raw_prefix in (
        "Priority:", "Inputs:", "Due:", "no deadline, weight",
        "Impact", "Alignment", "Do now", "Confirmed", "match",
    ):
        assert not any(t.startswith(raw_prefix) for t in chip_texts), raw_prefix

    # No G/category/arrow decorations remain in the row delegate.
    from system_sl.frontend.gui import popup_windows as pw

    assert not hasattr(pw, "_CATEGORY_ROLE")
    assert not hasattr(pw, "_WEIGHT_ROLE")
    assert "editorEvent" not in pw._TaskRowDelegate.__dict__
    assert not hasattr(pw._TaskRowDelegate(pw.QListWidget()), "_goal_rects")

    window.shutdown(timeout_ms=2000)
    window.close()


def test_context_menu_converts_task_to_goal(gui_env, monkeypatch):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QAction

    from system_sl.frontend.gui import popup_windows as pw
    from system_sl.frontend.gui.popup_windows import TasksWindow, _ROW_KIND_ROLE

    captured: list[list[QAction]] = []

    class _FakeMenu:
        def __init__(self, parent=None):
            self._actions: list[QAction] = []
            self._parent = parent

        def addAction(self, icon, text):
            action = QAction(text, self._parent)
            self._actions.append(action)
            return action

        def actions(self):
            return list(self._actions)

        def exec(self, pos=None):
            captured.append(list(self._actions))
            return None

    monkeypatch.setattr(pw, "QMenu", _FakeMenu)
    embedder = vc.make_embedder(FakeSentenceTransformer({}))
    tasks.add_tasks("general", "Learn Rust", cognitive_weight="light")
    window = TasksWindow(embedder=embedder)
    window.show()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)

    list_widget = next(
        panel.list for panel in window.matrix.panels().values() if panel.list.count()
    )
    item = list_widget.item(0)
    assert item.data(_ROW_KIND_ROLE) == "task"
    window._show_task_context_menu(QPoint(4, 4), list_widget)
    assert len(captured) == 1
    action = captured[0][0]
    assert action.text() == "Convert to goal"
    action.trigger()
    _pump(lambda: window._ranking_thread is None and not window._refresh_pending)
    assert any(g.text == "Learn Rust" for g in goals_mod.load_goals())
    window.shutdown(timeout_ms=2000)
    window.close()


def test_spinbox_and_tab_arrow_styling():
    from system_sl.frontend.gui.theme import _chevron_icon_uri, get_stylesheet

    sheet = get_stylesheet()
    assert "QSpinBox::up-arrow" in sheet
    assert "QSpinBox::down-arrow" in sheet
    assert "QDoubleSpinBox::up-arrow" in sheet
    assert "QDoubleSpinBox::down-arrow" in sheet
    assert "QDateEdit::down-arrow" in sheet
    assert "padding: 9px 20px 9px 14px" in sheet
    assert _chevron_icon_uri("#ffffff", up=True).startswith("url(")
    assert _chevron_icon_uri("#ffffff", up=False).startswith("url(")

    # A themed spinbox actually paints its arrow subcontrols (non-zero rects).
    app = QApplication.instance() or QApplication([])
    from system_sl.frontend.gui.theme import apply_theme, get_current_theme_tokens

    apply_theme(app, get_current_theme_tokens())
    host = QWidget()
    layout = QVBoxLayout(host)
    spin = QSpinBox()
    layout.addWidget(spin)
    host.show()
    app.processEvents()
    from PySide6.QtWidgets import QStyle, QStyleOptionSpinBox

    opt = QStyleOptionSpinBox()
    spin.initStyleOption(opt)
    style = spin.style()
    up = style.subControlRect(
        QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxUp, spin
    )
    down = style.subControlRect(
        QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxDown, spin
    )
    assert up.width() > 0 and up.height() > 0
    assert down.width() > 0 and down.height() > 0
    host.close()


def test_tab_bar_size_hint_covers_corner_row():
    from system_sl.frontend.gui.main import MainWindow, SIDEBAR_BUTTON_SIZE

    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    app.processEvents()
    bar = window.tab_workspace.tabs.tabBar()
    assert bar.minimumHeight() == SIDEBAR_BUTTON_SIZE
    assert bar.sizeHint().height() >= bar.minimumHeight()
    page = window.tab_workspace.tabs.widget(window.tab_workspace.tabs.currentIndex())
    if page is not None:
        assert page.mapTo(window.tab_workspace.tabs, page.rect().topLeft()).y() >= bar.height()
    window.close()
