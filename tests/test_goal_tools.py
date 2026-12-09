"""Unit tests for the goal tools exposed to the chat model.

The tools are exercised directly (no LLM) with the core persistence layer
monkeypatched, so no embedding model or real task/goal file is touched.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from goal_engine import Goal, Settings
from system_sl.chatbot import system as system_mod
from system_sl.chatbot import system_prompts


@pytest.fixture(autouse=True)
def _clean_turn_context():
    system_mod.clear_turn_context()
    yield
    system_mod.clear_turn_context()


def _goal(gid="g1", text="Learn Rust", impact=4, created=None):
    return Goal(
        id=gid,
        text=text,
        vector=[0.0],
        impact=impact,
        created_at=created or date.today(),
    )


def test_explicit_goal_request_creates_immediately(monkeypatch):
    goal = _goal()
    calls = []

    def fake_add(text, impact):
        calls.append((text, impact))
        return goal

    monkeypatch.setattr(system_mod, "core_add_goal", fake_add)
    system_mod.set_turn_context("add a goal to learn rust")

    result = system_mod.add_goal.invoke({"text": "Learn Rust", "impact": 4})

    assert result["status"] == "ok"
    assert result["goal"] == {"id": "g1", "text": "Learn Rust", "impact": 4}
    assert calls == [("Learn Rust", 4)]


def test_implicit_goal_request_is_only_proposed(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("core_add_goal must not be called")

    monkeypatch.setattr(system_mod, "core_add_goal", fail)
    proposals = []
    system_mod.set_turn_context("would a goal about rust help?", on_proposal=proposals.append)

    result = system_mod.add_goal.invoke({"text": "Learn Rust", "impact": 4})

    assert result["status"] == "pending_confirmation"
    assert proposals == [
        {"type": "goal", "action": "add", "text": "Learn Rust", "impact": 4}
    ]


def test_task_about_a_goal_does_not_count_as_adding_one():
    assert not system_mod.is_explicit_goal_request("add a task to my goal")
    assert system_mod.is_explicit_goal_request("create a goal called Learn Rust")


def test_update_goal_always_proposes_and_never_writes(monkeypatch):
    goal = _goal()
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: [goal])

    def fail(*_args, **_kwargs):
        raise AssertionError("core_update_goal must not be called")

    monkeypatch.setattr(system_mod, "core_update_goal", fail)
    proposals = []
    system_mod.set_turn_context("update my goal", on_proposal=proposals.append)

    result = system_mod.update_goal.invoke(
        {"goal": "Learn Rust", "text": "Master Rust", "impact": 5}
    )

    assert result["status"] == "pending_confirmation"
    assert proposals == [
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
    ]


def test_update_goal_accepts_an_exact_id(monkeypatch):
    goal = _goal(text="Learn Rust")
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: [goal])
    proposals = []
    system_mod.set_turn_context("update my goal", on_proposal=proposals.append)

    result = system_mod.update_goal.invoke(
        {"goal": "g1", "text": "Master Rust"}
    )

    assert result["status"] == "pending_confirmation"
    assert proposals[0]["goal_id"] == "g1"
    assert proposals[0]["new_text"] == "Master Rust"


def test_remove_goal_proposes_with_linked_task_count(monkeypatch):
    goal = _goal()
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: [goal])
    monkeypatch.setattr(
        system_mod,
        "core_load_tasks",
        lambda: [
            {"id": "t1", "goal_id": "g1"},
            {"id": "t2", "goal_id": "g1"},
            {"id": "t3", "goal_id": "other"},
        ],
    )

    proposals = []
    system_mod.set_turn_context("delete my goal", on_proposal=proposals.append)

    result = system_mod.remove_goal.invoke({"goal": "Learn Rust"})

    assert result["status"] == "pending_confirmation"
    assert proposals[0]["linked_task_count"] == 2
    assert proposals[0]["action"] == "delete"


def test_duplicate_goal_text_returns_a_load_goals_hint(monkeypatch):
    goals = [
        _goal(gid="g1", text="Learn Rust"),
        _goal(gid="g2", text="learn rust"),
    ]
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: goals)

    result = system_mod.remove_goal.invoke({"goal": "Learn Rust"})

    assert result["status"] == "error"
    assert result["error"] == "ambiguous"
    assert "load_goals()" in result["message"]
    assert "load_goals()" in result["hint"]
    assert "id" in result["hint"]


def test_missing_goal_returns_a_load_goals_hint(monkeypatch):
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: [])

    result = system_mod.update_goal.invoke(
        {"goal": "Missing", "text": "Still missing"}
    )

    assert result["status"] == "error"
    assert result["error"] == "not_found"
    assert "load_goals()" in result["hint"]


def test_snooze_goal_runs_directly(monkeypatch):
    goal = _goal()
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: [goal])
    calls = []

    def fake_snooze(goal_id, days):
        calls.append((goal_id, days))
        goal.snooze_until = date.today() + timedelta(days=days)
        return goal

    monkeypatch.setattr(system_mod, "core_snooze_goal", fake_snooze)
    system_mod.set_turn_context("snooze my goal")

    result = system_mod.snooze_goal.invoke({"goal": "Learn Rust", "days": 3})

    assert result["status"] == "ok"
    assert calls == [("g1", 3)]
    assert result["snoozed_until"] == goal.snooze_until.isoformat()


def test_snooze_goal_rejects_unbounded_days(monkeypatch):
    goal = _goal()
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: [goal])

    def fail(*_args, **_kwargs):
        raise AssertionError("core_snooze_goal must not be called")

    monkeypatch.setattr(system_mod, "core_snooze_goal", fail)
    system_mod.set_turn_context("snooze my goal")

    result = system_mod.snooze_goal.invoke(
        {"goal": "Learn Rust", "days": 10**9}
    )

    assert result["status"] == "error"
    assert result["error"] == "invalid"


def test_propose_goals_batch_always_pending_and_validates(monkeypatch):
    proposals = []
    system_mod.set_turn_context(
        "make goals from this document", on_proposal=proposals.append
    )

    result = system_mod.propose_goals_batch.invoke(
        {
            "goals": [
                {"text": "Learn Rust", "impact": 4},
                {"text": "", "impact": 3},
                {"text": "Learn Docker", "impact": 9},
                {"text": "Ship portfolio"},
            ]
        }
    )

    assert result["status"] == "pending_confirmation"
    assert proposals == [
        {
            "type": "goal_batch",
            "goals": [
                {"text": "Learn Rust", "impact": 4},
                {"text": "Ship portfolio", "impact": 3},
            ],
        }
    ]
    assert len(result["warnings"]) == 2


def test_propose_goals_batch_rejects_an_empty_list():
    result = system_mod.propose_goals_batch.invoke({"goals": []})
    assert result["status"] == "error"
    assert result["error"] == "invalid"


def test_load_goals_returns_health_and_ids(monkeypatch):
    goal = _goal(text="Learn Rust", impact=4)
    monkeypatch.setattr(system_mod, "core_load_goals", lambda: [goal])
    monkeypatch.setattr(system_mod, "load_goal_settings", lambda: Settings())
    monkeypatch.setattr(system_mod, "load_all_goal_tasks", lambda: [])

    result = system_mod.load_goals.invoke({})

    assert result["goals"] == [
        {
            "id": "g1",
            "text": "Learn Rust",
            "impact": 4,
            "state": "ON_TRACK",
            "pending_count": 0,
            "days_since_completion": 0,
            "snoozed_until": None,
        }
    ]


def test_goal_tools_are_registered_and_mentioned_in_the_prompt():
    names = {getattr(tool, "name", "") for tool in system_mod.SYSTEM_TOOLS}
    expected = {
        "load_goals",
        "add_goal",
        "update_goal",
        "remove_goal",
        "snooze_goal",
        "propose_goals_batch",
    }
    assert expected <= names
    for name in expected:
        assert name in system_prompts.SYSTEM_MENTOR_PROMPT
