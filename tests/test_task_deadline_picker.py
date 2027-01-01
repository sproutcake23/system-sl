"""Task deadline picking: manual editor defaults, picker helpers, validation."""

import os
import sys
from datetime import datetime, time, timedelta

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import system_sl.core.tasks as tasks
from pathlib import Path


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "TASKS_FILE_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(tasks, "TASK_ORDER_FILE_PATH", str(tmp_path / "task_order.json"))
    monkeypatch.setattr(
        tasks, "COMPLETED_TASKS_FILE_PATH", str(tmp_path / "completed_tasks.json")
    )
    monkeypatch.setattr(tasks, "TASKS_LOCK_PATH", str(tmp_path / "tasks.lock"))


# --- core deadline validation -------------------------------------------------


def test_clean_deadline_accepts_date_and_datetime():
    assert tasks.clean_deadline_value("2026-12-20") == "2026-12-20"
    assert tasks.clean_deadline_value("2026-12-20T17:30") == "2026-12-20T17:30"
    assert tasks.clean_deadline_value(" 2026-12-20 ") == "2026-12-20"
    assert tasks.clean_deadline_value("") is None
    assert tasks.clean_deadline_value(None) is None


def test_clean_deadline_rejects_garbage():
    for bad in ("tomorrow", "2026-13-40", "20/12/2026", 20261220):
        with pytest.raises(ValueError):
            tasks.clean_deadline_value(bad)


def test_add_tasks_rejects_invalid_deadline(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        tasks.add_tasks("study", "Bad deadline task", deadline="next Friday")
    assert tasks.load_tasks() == []


def test_add_tasks_stores_datetime_deadline(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tasks.add_tasks("study", "Timed task", deadline="2026-12-20T17:30")
    assert tasks.load_tasks()[0]["deadline"] == "2026-12-20T17:30"


# --- manual editor (popup_windows) -------------------------------------------


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_optional_deadline_defaults_to_today_unchecked(qapp):
    from PySide6.QtCore import QDate

    from system_sl.frontend.gui.popup_windows import (
        _deadline_edit_value,
        _make_optional_deadline,
    )

    checkbox, edit = _make_optional_deadline()
    assert not checkbox.isChecked()
    assert not edit.isEnabled()
    assert edit.date() == QDate.currentDate()
    assert _deadline_edit_value(checkbox, edit) is None

    checkbox.setChecked(True)
    assert edit.isEnabled()
    assert _deadline_edit_value(checkbox, edit) == QDate.currentDate()


def test_optional_deadline_with_initial_date_is_checked(qapp):
    from PySide6.QtCore import QDate

    from system_sl.frontend.gui.popup_windows import _make_optional_deadline

    initial = QDate(2026, 12, 20)
    checkbox, edit = _make_optional_deadline(initial)
    assert checkbox.isChecked()
    assert edit.isEnabled()
    assert edit.date() == initial


# --- chatbot confirmation picker helpers --------------------------------------


def test_parse_proposal_deadline():
    from system_sl.frontend.gui.chat_panel import _parse_proposal_deadline

    assert _parse_proposal_deadline("2026-12-20") == datetime(2026, 12, 20, 23, 59)
    assert _parse_proposal_deadline("2026-12-20T17:30") == datetime(2026, 12, 20, 17, 30)
    assert _parse_proposal_deadline("2026-12-20 17:30") == datetime(2026, 12, 20, 17, 30)
    assert _parse_proposal_deadline(None) is None
    assert _parse_proposal_deadline("") is None
    assert _parse_proposal_deadline("garbage") is None


def test_picker_deadline_value():
    from system_sl.frontend.gui.chat_panel import _picker_deadline_value

    assert _picker_deadline_value(False, datetime(2026, 12, 20, 17, 30)) is None
    # Untouched 23:59 default saves as a plain date (end-of-day semantics).
    assert _picker_deadline_value(True, datetime(2026, 12, 20, 23, 59)) == "2026-12-20"
    assert (
        _picker_deadline_value(True, datetime(2026, 12, 20, 17, 30))
        == "2026-12-20T17:30"
    )
    assert _picker_deadline_value(True, datetime(2026, 12, 20, 0, 0)) == "2026-12-20T00:00"


# --- batch proposal deadline validation --------------------------------------


def test_batch_proposal_accepts_consistent_deadline_formats(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from system_sl.frontend.gui import popup_windows
    from system_sl.frontend.gui.popup_windows import BatchProposalDialog

    warnings = []
    monkeypatch.setattr(popup_windows, "load_tasks", lambda: [])
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_kw: warnings.append(_a))
    dialog = BatchProposalDialog(
        [
            {"title": "Plain date", "category": "study", "deadline": "2026-12-20"},
            {"title": "T separator", "category": "study", "deadline": "2026-12-20T17:30"},
            {"title": "Space separator", "category": "study", "deadline": "2026-12-20 17:30"},
        ],
    )
    confirmed = []
    dialog.confirmed.connect(confirmed.append)
    dialog._on_accept()
    assert warnings == []
    assert [task["deadline"] for task in confirmed[0]] == [
        "2026-12-20",
        "2026-12-20T17:30",
        "2026-12-20 17:30",
    ]
    dialog.deleteLater()


@pytest.mark.parametrize(
    "bad_deadline",
    ["2026-99-99", "2026-02-30", "2026-13-01T09:00", "20/12/2026", "tomorrow"],
)
def test_batch_proposal_rejects_impossible_or_malformed_deadlines(
    qapp, monkeypatch, bad_deadline
):
    from PySide6.QtWidgets import QMessageBox

    from system_sl.frontend.gui import popup_windows
    from system_sl.frontend.gui.popup_windows import BatchProposalDialog

    warnings = []
    monkeypatch.setattr(popup_windows, "load_tasks", lambda: [])
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *_a, **_kw: warnings.append(_a[-1])
    )
    dialog = BatchProposalDialog(
        [{"title": "Bad date", "category": "study", "deadline": bad_deadline}],
    )
    confirmed = []
    dialog.confirmed.connect(confirmed.append)
    dialog._on_accept()
    assert confirmed == []
    assert len(warnings) == 1
    assert bad_deadline in warnings[0]
    dialog.deleteLater()

# --- confirmation bar wiring (real panel, offscreen) --------------------------


@pytest.fixture()
def panel(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])

    sys.path.insert(0, str(Path(__file__).parent))
    from fake_chat_model import FakeChatModel

    from system_sl.chatbot import memory as memory_mod
    from system_sl.chatbot import system as system_mod
    from system_sl.frontend.gui import chat_panel as chat_panel_mod

    memory_mod.close_checkpointer()
    model = FakeChatModel(replies=[])

    def build_agent_for_model(_name, session_id="", config_override=None):
        from langchain.agents import create_agent

        agent = create_agent(
            model=model,
            tools=[],
            system_prompt="test",
            checkpointer=memory_mod.get_checkpointer(),
        )
        return agent, None

    monkeypatch.setattr(system_mod, "build_agent_for_model", build_agent_for_model)
    monkeypatch.setattr(chat_panel_mod.ChatPanel, "_start_discovery", lambda self: None)
    widget = chat_panel_mod.ChatPanel()
    yield widget, app, chat_panel_mod
    widget.deleteLater()
    app.processEvents()
    memory_mod.close_checkpointer()


def test_confirm_bar_deadline_picker_roundtrip(panel, monkeypatch):
    widget, app, chat_panel_mod = panel
    added = []

    def fake_add_tasks(category, title, deadline=None):
        added.append((category, title, deadline))

    monkeypatch.setattr(chat_panel_mod, "add_tasks", fake_add_tasks)
    monkeypatch.setattr(chat_panel_mod, "load_tasks", lambda: [])

    # Model proposed a timed deadline: picker pre-checked and pre-filled.
    # Use a date in the future so this test does not expire with the calendar
    # (the confirm bar rejects deadlines that are already in the past).
    future_date = (datetime.now() + timedelta(days=2)).date().isoformat()
    future_deadline = f"{future_date}T17:30"
    widget._pending_proposals.append(
        {
            "title": "Write report",
            "category": "work",
            "deadline": future_deadline,
            "_session": None,
        }
    )
    widget._show_next_proposal()
    app.processEvents()
    assert not widget.confirm_deadline_check.isHidden()  # panel itself is not shown in tests
    assert widget.confirm_deadline_check.isChecked()
    assert widget.confirm_deadline_edit.dateTime().toPython() == datetime.fromisoformat(
        future_deadline
    )
    assert f"deadline {future_date} 17:30" in widget.confirm_label.text()

    widget._on_confirm_yes()
    assert added == [("work", "Write report", future_deadline)]

    # No deadline mentioned: picker unchecked, defaults to today 23:59.
    widget._pending_proposals.append(
        {"title": "Call mom", "category": "life", "deadline": None, "_session": None}
    )
    widget._show_next_proposal()
    app.processEvents()
    assert not widget.confirm_deadline_check.isChecked()
    assert widget.confirm_deadline_edit.dateTime().toPython() == datetime.combine(
        datetime.now().date(), time(23, 59)
    )

    # Ticking the box with the default saves a plain date.
    widget.confirm_deadline_check.setChecked(True)
    widget._on_confirm_yes()
    today = datetime.now().date().isoformat()
    assert added[-1] == ("life", "Call mom", today)