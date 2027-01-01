"""Notepads, quadrant overrides, notification due/snooze, knowledge folder+chats."""

import os
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

import system_sl.core.goals as goals_mod  # noqa: E402
import system_sl.core.tasks as tasks  # noqa: E402
import system_sl.chatbot.system as system_mod  # noqa: E402


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "TASKS_FILE_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(tasks, "TASK_ORDER_FILE_PATH", str(tmp_path / "task_order.json"))
    monkeypatch.setattr(
        tasks, "COMPLETED_TASKS_FILE_PATH", str(tmp_path / "completed_tasks.json")
    )
    monkeypatch.setattr(tasks, "TASKS_LOCK_PATH", str(tmp_path / "tasks.lock"))
    monkeypatch.setattr(goals_mod, "GOALS_FILE_PATH", str(tmp_path / "goals.json"))
    monkeypatch.setattr(goals_mod, "GOALS_LOCK_PATH", str(tmp_path / "tasks.lock"))
    return tmp_path


def _only_task():
    loaded = tasks.load_tasks()
    assert len(loaded) == 1
    return loaded[0]


# ── Task / goal notepads ─────────────────────────────────────────────────────


def test_task_notes_round_trip(isolated):
    tasks.add_tasks("general", "Write essay", notes="Chapter 3 first\n- cite sources")
    task = _only_task()
    assert task["notes"] == "Chapter 3 first\n- cite sources"
    assert task["description"] == ""  # notes stay out of the matching text

    tasks.edit_task(None, "Write essay", task_id=task["id"], notes="revised plan")
    assert _only_task()["notes"] == "revised plan"

    tasks.set_task_notes(task["id"], "")
    assert _only_task()["notes"] == ""


def test_task_notes_reject_oversize(isolated):
    with pytest.raises(ValueError):
        tasks.add_tasks("general", "Big", notes="x" * (tasks.MAX_NOTES_CHARS + 1))


def test_goal_notes_round_trip(isolated):
    goal = goals_mod.add_goal(
        "Learn Docker", 4, embedder=lambda _t: [1.0, 0.0], notes="start with compose"
    )
    assert goal.notes == "start with compose"
    loaded = goals_mod.load_goals()
    assert loaded[0].notes == "start with compose"
    # Notes must not re-embed the goal: updating notes alone keeps the vector.
    updated = goals_mod.update_goal(goal.id, notes="compose done", embedder=lambda _t: [9.0])
    assert updated.notes == "compose done"
    assert updated.vector == goal.vector


# ── Quadrant override ────────────────────────────────────────────────────────


def test_quadrant_override_wins_over_computed(isolated):
    from priority_engine import Quadrant

    from system_sl.core.priority_engine_new import _ranked_task_payload

    scored = SimpleNamespace(
        task_id="t1",
        title="T",
        rank=1,
        importance=0.1,
        urgency=0.1,
        priority=0.1,
        do_now_score=0.1,
        quadrant=Quadrant.Q4,
        imminent=False,
        fits_now=True,
        load=1.0,
        stalled_boost_applied=False,
    )
    base = {"id": "t1", "title": "T", "quadrant_override": "Q1"}
    payload = _ranked_task_payload(scored, base, {}, False)
    assert payload["quadrant"] == "Q1"
    assert payload["auto_quadrant"] == "Q4"
    assert payload["quadrant_override"] == "Q1"

    base["quadrant_override"] = "bogus"
    payload = _ranked_task_payload(scored, base, {}, False)
    assert payload["quadrant"] == "Q4"
    assert payload["quadrant_override"] is None


def test_set_task_quadrant_override_clearable(isolated):
    tasks.add_tasks("general", "Pin me")
    task = _only_task()
    tasks.set_task_quadrant_override(task["id"], "q2")
    assert _only_task()["quadrant_override"] == "Q2"
    tasks.set_task_quadrant_override(task["id"], None)
    assert _only_task()["quadrant_override"] is None
    with pytest.raises(ValueError):
        tasks.set_task_quadrant_override(task["id"], "Q9")


# ── Notification due / snooze ────────────────────────────────────────────────


def test_notification_due_rules():
    now = datetime(2026, 12, 31, 12, 0)
    assert tasks.is_task_notification_due({"title": "A"}, now=now)
    assert not tasks.is_task_notification_due(
        {"title": "A", "notification_snoozed": True}, now=now
    )
    assert not tasks.is_task_notification_due(
        {"title": "A", "snoozed_until": "2026-12-31T13:00"}, now=now
    )
    assert tasks.is_task_notification_due(
        {"title": "A", "snoozed_until": "2026-12-31T11:00"}, now=now
    )
    assert not tasks.is_task_notification_due(
        {"title": "A", "remind_at": "2026-12-31T13:00"}, now=now
    )
    assert tasks.is_task_notification_due(
        {"title": "A", "remind_at": "2026-12-31T11:00"}, now=now
    )
    # Already notified after the remind time: back to the hourly cadence.
    assert not tasks.is_task_notification_due(
        {
            "title": "A",
            "remind_at": "2026-12-31T11:00",
            "last_notified_at": "2026-12-31T11:30",
        },
        now=now,
        interval_minutes=60,
    )
    assert tasks.is_task_notification_due(
        {
            "title": "A",
            "last_notified_at": "2026-12-31T10:59",
        },
        now=now,
        interval_minutes=60,
    )


def test_task_snooze_and_remind_persistence(isolated):
    tasks.add_tasks("general", "Call mom")
    task = _only_task()
    until = datetime.now() + timedelta(hours=2)
    snoozed = tasks.snooze_task(task["id"], until)
    assert snoozed["notification_snoozed"] is False
    assert snoozed["snoozed_until"]
    assert not tasks.is_task_notification_due(_only_task())

    tasks.clear_task_snooze(task["id"])
    assert tasks.is_task_notification_due(_only_task())

    tasks.snooze_task(task["id"], None)  # indefinite mute
    assert _only_task()["notification_snoozed"] is True
    assert not tasks.is_task_notification_due(_only_task())

    tasks.edit_task(
        None, "Call mom", task_id=task["id"], remind_at="2999-01-01T09:00"
    )
    stored = _only_task()
    assert stored["remind_at"] == "2999-01-01T09:00"
    assert stored["notification_snoozed"] is False  # picking a time unmutes


def test_silent_notification_has_no_sound(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from system_sl.utils import notifications_ui

    QApplication.instance() or QApplication([])
    calls = []
    monkeypatch.setattr(notifications_ui, "play_sound", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(notifications_ui, "get_current_sound", lambda: "dummy.wav")

    window = notifications_ui.SystemNotification()
    window.display_message([{"id": "1", "title": "Quiet"}], silent=True)
    assert calls == []
    window.display_message([{"id": "1", "title": "Loud"}], silent=False)
    assert len(calls) == 1

    # Snooze from the popup: callback gets a ~1h future time, row is removed.
    snoozed = []
    window.set_snooze_callback(lambda k, t, u: snoozed.append((k, t, u)))
    window.task_rows[0].setChecked(True)
    before = datetime.now()
    window._snooze_selected(hours=1)
    assert snoozed and snoozed[0][0] == "1"
    assert snoozed[0][2] > before + timedelta(minutes=59)
    assert window.task_rows == []
    window.close()


# ── Knowledge folder confinement ─────────────────────────────────────────────


def test_knowledge_files_confined(tmp_path):
    from system_sl.knowledge.files import (
        KnowledgePathError,
        apply_knowledge_edit,
        apply_knowledge_write,
        list_knowledge_files,
        read_knowledge_file,
        resolve_knowledge_path,
    )

    root = tmp_path / "knowledge"
    apply_knowledge_write("notes/a.md", "hello world", root=root)
    assert read_knowledge_file("notes/a.md", root=root)["content"] == "hello world"
    apply_knowledge_edit("notes/a.md", "world", "there", root=root)
    assert read_knowledge_file("notes/a.md", root=root)["content"] == "hello there"
    assert [f["path"] for f in list_knowledge_files("", root=root)] == ["notes/a.md"]

    for bad in ("../evil.md", "/etc/passwd.md", "notes/x.py", ".hidden.md", "notes/../../e.md"):
        with pytest.raises(KnowledgePathError):
            resolve_knowledge_path(bad, root=root)

    with pytest.raises(KnowledgePathError):  # ambiguous edit target
        apply_knowledge_edit("notes/a.md", "does-not-exist", "x", root=root)


def test_folder_tools_gate_and_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("SYSTEM_SL_KNOWLEDGE_DIR", str(tmp_path / "knowledge"))
    monkeypatch.setattr(
        system_mod,
        "load_config",
        lambda **k: SimpleNamespace(knowledge_folder_enabled=False),
    )
    disabled = system_mod.write_knowledge_file.invoke({"path": "a.md", "content": "x"})
    assert disabled["error"] == "disabled"

    monkeypatch.setattr(
        system_mod,
        "load_config",
        lambda **k: SimpleNamespace(knowledge_folder_enabled=True),
    )
    result = system_mod.write_knowledge_file.invoke({"path": "notes/b.md", "content": "hi"})
    assert result["status"] == "pending_confirmation"
    assert not (tmp_path / "knowledge" / "notes" / "b.md").exists()  # not written yet

    escape = system_mod.write_knowledge_file.invoke({"path": "../evil.md", "content": "x"})
    assert escape["error"] == "invalid_path"


# ── Daily chat summaries ─────────────────────────────────────────────────────


def test_process_chats_writes_daily_file_and_index(tmp_path):
    from langchain_core.messages import AIMessage, HumanMessage

    from system_sl.knowledge.pipeline import process_chats

    root = tmp_path / "knowledge"
    now = datetime(2026, 12, 31, 9, 0).astimezone()
    yesterday = (now - timedelta(days=1))
    conversations = [
        {"id": "c1", "title": "Study plan", "updated": yesterday.isoformat()},
        {"id": "c2", "title": "Old chat", "updated": (now - timedelta(days=5)).isoformat()},
    ]
    messages = {
        "c1": [
            HumanMessage(content="make a study plan for physics"),
            AIMessage(content="Plan: chapters 1-3 this week."),
        ],
        "c2": [HumanMessage(content="ancient")],
    }
    body = (
        "## Summary\nPlanned physics study.\n## Decisions and progress\n"
        "- Agreed chapters 1-3.\n## Tasks and goals mentioned\n- Physics prep.\n"
        "## Open threads\n- Nothing left open.\n"
    )
    result = process_chats(
        knowledge_dir=root,
        conversations=conversations,
        messages_fn=lambda i: messages[i],
        llm_invoke=lambda _prompt: body,
        now=now,
    )
    assert result["written"] is True
    assert result["conversations"] == 1
    day_file = root / "chats" / f"{result['day']}.md"
    assert day_file.is_file()
    assert "physics" in day_file.read_text(encoding="utf-8")
    index = (root / "index.md").read_text(encoding="utf-8")
    assert "## Daily Chats" in index
    assert f"chats/{result['day']}.md" in index

    again = process_chats(
        knowledge_dir=root,
        conversations=conversations,
        messages_fn=lambda i: messages[i],
        llm_invoke=lambda _prompt: body,
        now=now,
    )
    assert again["written"] is False
    assert again["skipped"] == 1
