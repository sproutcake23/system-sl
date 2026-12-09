"""Goal confirmation UI in the real chat panel (offscreen Qt).

Goal writes must never run on the GUI thread (the first embed can load
MiniLM), and no goal may be written before the Player confirms. These tests
drive the real confirmation bar and the batch dialog with a fake core layer.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from goal_engine import Goal  # noqa: E402


class _Session:
    """Capture what the panel tells the conversation about goal changes."""

    def __init__(self):
        self.added: list = []
        self.updated: list = []
        self.removed: list = []
        self.declined: list = []
        self.failed: list = []

    def record_goal_confirmation(
        self,
        *,
        added=(),
        updated=(),
        removed=(),
        declined=(),
        failed=(),
    ):
        self.added.extend(added)
        self.updated.extend(updated)
        self.removed.extend(removed)
        self.declined.extend(declined)
        self.failed.extend(failed)
        return True


def _goal(text: str, impact: int = 3, gid: str = "g1") -> Goal:
    return Goal(
        id=gid,
        text=text,
        vector=[0.0],
        impact=impact,
        created_at=date.today(),
    )


def _pump(app, cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])

    import system_sl.core.goals as goals_mod
    import system_sl.frontend.gui.chat_panel as chat_panel_mod

    # Keep every goal read/write inside the test's temporary HOME.
    for attr in (
        "GOALS_FILE_PATH",
        "GOAL_SETTINGS_FILE_PATH",
        "PRIORITY_SETTINGS_FILE_PATH",
        "PRIORITY_STATE_FILE_PATH",
        "GOALS_LOCK_PATH",
    ):
        monkeypatch.setattr(goals_mod, attr, str(tmp_path / attr.lower()))

    monkeypatch.setattr(chat_panel_mod, "load_goals", lambda: [])
    monkeypatch.setattr(chat_panel_mod.ChatPanel, "_start_discovery", lambda self: None)

    widget = chat_panel_mod.ChatPanel()
    widget._current_model = "fake-model"
    yield widget, app
    widget.shutdown()
    widget.deleteLater()
    app.processEvents()


def test_goal_add_proposal_writes_off_the_gui_thread(panel, monkeypatch):
    import system_sl.frontend.gui.chat_panel as chat_panel_mod

    widget, app = panel
    calls: list = []
    changed: list = []

    def slow_add(text, impact):
        calls.append((text, impact))
        time.sleep(0.35)  # stand in for a cold MiniLM load
        return _goal(text, impact)

    monkeypatch.setattr(chat_panel_mod, "core_add_goal", slow_add)
    widget.goals_changed.connect(lambda: changed.append(True))

    widget._on_proposal(
        {"type": "goal", "action": "add", "text": "Learn Rust", "impact": 4}
    )

    assert 'Create goal "Learn Rust" (impact 4/5)?' in widget.confirm_label.text()
    assert widget._current_proposal is not None
    assert calls == []

    started = time.monotonic()
    widget._on_confirm_yes()
    elapsed = time.monotonic() - started

    assert elapsed < 0.25, "confirming blocked the GUI on the goal write"
    assert not widget.confirm_yes.isEnabled()
    assert calls == [], "the write must happen on the worker"

    assert _pump(app, lambda: widget._goal_write_thread is None)
    assert calls == [("Learn Rust", 4)]
    assert changed
    assert widget.confirm_yes.isEnabled()
    assert any("Added goal" in (m.text or "") for m in widget._messages)


def test_goal_update_proposal_never_writes_before_confirmation(panel, monkeypatch):
    import system_sl.frontend.gui.chat_panel as chat_panel_mod

    widget, app = panel
    session = _Session()
    widget._session = session
    calls: list = []

    def fake_update(goal_id, *, text=None, impact=None):
        calls.append((goal_id, text, impact))
        return _goal(text, impact, gid=goal_id)

    monkeypatch.setattr(chat_panel_mod, "core_update_goal", fake_update)

    widget._on_proposal(
        {
            "type": "goal",
            "action": "update",
            "goal_id": "g1",
            "old_text": "Learn Rust",
            "new_text": "Master Rust",
            "old_impact": 4,
            "new_impact": 5,
            "text": "Learn Rust",
        }
    )

    assert 'Change goal "Learn Rust" to "Master Rust"' in widget.confirm_label.text()
    assert calls == [], "an update must not write before the Player confirms"

    widget._on_confirm_yes()
    assert _pump(app, lambda: widget._goal_write_thread is None)

    assert calls == [("g1", "Master Rust", 5)]
    assert session.updated == [("Learn Rust", "Master Rust")]


def test_goal_delete_proposal_mentions_linked_tasks(panel, monkeypatch):
    import system_sl.frontend.gui.chat_panel as chat_panel_mod

    widget, app = panel
    session = _Session()
    widget._session = session
    calls: list = []

    def fake_remove(goal_id):
        calls.append(goal_id)
        return _goal("Learn Rust", gid=goal_id)

    monkeypatch.setattr(chat_panel_mod, "core_remove_goal", fake_remove)

    widget._on_proposal(
        {
            "type": "goal",
            "action": "delete",
            "goal_id": "g1",
            "text": "Learn Rust",
            "impact": 4,
            "linked_task_count": 2,
        }
    )

    assert 'Delete goal "Learn Rust"' in widget.confirm_label.text()
    assert "unlinks 2 active tasks" in widget.confirm_label.text()
    assert calls == []

    widget._on_confirm_yes()
    assert _pump(app, lambda: widget._goal_write_thread is None)

    assert calls == ["g1"]
    assert session.removed == ["Learn Rust"]


def test_declining_a_goal_proposal_never_writes(panel, monkeypatch):
    import system_sl.frontend.gui.chat_panel as chat_panel_mod

    widget, _app = panel
    session = _Session()
    widget._session = session

    def fail(*_args, **_kwargs):
        raise AssertionError("a declined goal must not be written")

    monkeypatch.setattr(chat_panel_mod, "core_add_goal", fail)

    widget._on_proposal(
        {"type": "goal", "action": "add", "text": "Learn Rust", "impact": 4}
    )
    widget._on_confirm_no()

    assert widget._current_proposal is None
    assert session.declined == ["Learn Rust"]
    assert session.added == []


def test_goal_batch_proposal_opens_the_dialog_not_the_bar(panel, monkeypatch):
    widget, _app = panel
    seen: list = []
    monkeypatch.setattr(
        widget,
        "_show_goal_batch_dialog",
        lambda proposal, session: seen.append(proposal),
    )

    widget._on_proposal(
        {"type": "goal_batch", "goals": [{"text": "Learn Rust", "impact": 4}]}
    )

    assert seen == [
        {"type": "goal_batch", "goals": [{"text": "Learn Rust", "impact": 4}]}
    ]
    assert widget._pending_proposals == []
    assert widget.confirm_bar.isHidden()


def test_goal_batch_dialog_collects_selection(panel):
    from PySide6.QtCore import Qt

    from system_sl.frontend.gui.popup_windows import GoalBatchProposalDialog

    _widget, _app = panel
    dialog = GoalBatchProposalDialog(
        [
            {"text": "Learn Rust", "impact": 4},
            {"text": "Learn Docker", "impact": 3},
        ],
        existing_texts={"learn docker"},
    )

    # The duplicate row is highlighted for the Player.
    assert dialog._duplicate_rows == [1]

    dialog.table.item(1, 0).setCheckState(Qt.Unchecked)
    dialog.table.item(0, 2).setText("5")

    selected = dialog.get_selected_goals()
    assert selected == [
        (
            0,
            {"text": "Learn Rust", "impact": 5, "source_index": 0},
        )
    ]

    emitted: list = []
    dialog.confirmed.connect(emitted.append)
    dialog._on_accept()

    assert emitted == [[{"text": "Learn Rust", "impact": 5, "source_index": 0}]]
    dialog.deleteLater()


def test_goal_batch_confirmation_writes_on_worker_and_records_skips(panel, monkeypatch):
    import system_sl.frontend.gui.chat_panel as chat_panel_mod

    widget, app = panel
    session = _Session()
    widget._session = session
    calls: list = []
    changed: list = []

    def fake_add(text, impact):
        calls.append((text, impact))
        return _goal(text, impact)

    monkeypatch.setattr(chat_panel_mod, "core_add_goal", fake_add)
    widget.goals_changed.connect(lambda: changed.append(True))

    all_goals = [
        {"text": "Learn Rust", "impact": 4},
        {"text": "Learn Docker", "impact": 3},
    ]
    selected = [{"text": "Learn Rust", "impact": 4, "source_index": 0}]

    widget._on_goal_batch_confirmed(selected, all_goals, session=session)
    assert _pump(app, lambda: widget._goal_write_thread is None)

    assert calls == [("Learn Rust", 4)]
    assert session.added == [("Learn Rust", 4)]
    assert session.declined == ["Learn Docker"]
    assert changed


def test_goal_batch_cancel_records_every_goal_as_declined(panel):
    widget, _app = panel
    session = _Session()
    widget._session = session

    widget._on_goal_batch_cancelled(
        [{"text": "Learn Rust", "impact": 4}, {"text": "Learn Docker", "impact": 3}],
        session=session,
    )

    assert session.declined == ["Learn Rust", "Learn Docker"]
    assert session.added == []


def test_goal_batch_confirmed_during_a_write_is_queued_not_dropped(panel, monkeypatch):
    import system_sl.frontend.gui.chat_panel as chat_panel_mod

    widget, app = panel
    session = _Session()
    widget._session = session
    calls: list = []

    def slow_first_add(text, impact):
        calls.append((text, impact))
        if len(calls) == 1:
            time.sleep(0.35)  # stand in for a cold MiniLM load
        return _goal(text, impact)

    monkeypatch.setattr(chat_panel_mod, "core_add_goal", slow_first_add)

    # Start a single-goal write from the confirmation bar.
    widget._on_proposal(
        {"type": "goal", "action": "add", "text": "Learn Rust", "impact": 4}
    )
    widget._on_confirm_yes()
    assert widget._goal_write_thread is not None

    # Confirm a batch from the (non-modal) dialog while it is still saving.
    all_goals = [
        {"text": "Learn Go", "impact": 3},
        {"text": "Learn Docker", "impact": 3},
    ]
    selected = [{"text": "Learn Go", "impact": 3, "source_index": 0}]
    widget._on_goal_batch_confirmed(selected, all_goals, session=session)

    # Queued, not failed synchronously: nothing recorded yet, no placeholder
    # result for the selected goals.
    assert session.added == []
    assert widget._pending_goal_writes

    assert _pump(
        app,
        lambda: widget._goal_write_thread is None
        and not widget._pending_goal_writes,
    )

    assert calls == [("Learn Rust", 4), ("Learn Go", 3)]
    assert session.added == [("Learn Rust", 4), ("Learn Go", 3)]
    assert session.declined == ["Learn Docker"]
    assert not any(
        "(untitled)" in (m.text or "") for m in widget._messages
    )


def test_goal_tool_activity_refreshes_goal_windows(panel):
    widget, _app = panel
    changed: list = []
    widget.goals_changed.connect(lambda: changed.append(True))

    widget._on_tool_activity("add_goal", "end", "")
    assert changed

    widget._on_tool_activity("load_tasks", "end", "")
    assert len(changed) == 1, "reading tasks must not refresh the goals"
