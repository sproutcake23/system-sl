"""Stage 2 integration tests for goal_engine + priority_engine backend wiring."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from goal_engine import GoalState, MatchOutcome
import system_sl.chatbot.dynamic_context as dynamic_context
import system_sl.core.goals as goals_mod
import system_sl.core.priority_engine_new as engine
import system_sl.core.tasks as tasks
import system_sl.core.vector_converter as vc
import system_sl.utils as utils


EXPECTED_TASK_FIELDS = {
    "id",
    "title",
    "category",
    "deadline",
    "created_at",
    "description",
    "notes",
    "quadrant_override",
    "auto_quadrant",
    "remind_at",
    "snoozed_until",
    "notification_snoozed",
    "last_notified_at",
    "cognitive_weight",
    "goal_id",
    "goal_source",
    "goal_match_score",
    "goal_name",
    "goal_impact",
    "goal_state",
    "alignment",
    "suggested_goal_id",
    "suggested_goal_name",
    "suggested_goal_score",
    "rank",
    "importance",
    "urgency",
    "priority",
    "do_now_score",
    "score",
    "quadrant",
    "imminent",
    "fit_factor",
    "fits_now",
    "load",
    "stalled_boost_applied",
    "reason",
}


class FakeSentenceTransformer:
    """Deterministic SentenceTransformer double (avoids downloading MiniLM)."""

    def __init__(self, vectors: dict[str, list[float]]):
        self.vectors = vectors
        self.calls: list[str] = []

    def encode(self, text: str, normalize_embeddings: bool = True):
        assert normalize_embeddings is True
        self.calls.append(text)
        if text in self.vectors:
            return np.asarray(self.vectors[text], dtype=np.float32)
        return np.asarray([0.0, 0.0, 1.0], dtype=np.float32)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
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
    return tmp_path


# ── MiniLM Embedder Wrapper & Goal Persistence ───────────────────────────────


def test_make_embedder_wraps_model_as_goal_engine_embedder():
    fake = FakeSentenceTransformer({"Learn Docker": [0.6, 0.8, 0.0]})
    embed_fn = vc.make_embedder(fake)

    vec = embed_fn("Learn Docker")
    assert isinstance(vec, list)
    assert all(isinstance(x, float) for x in vec)
    assert vec == pytest.approx([0.6, 0.8, 0.0])


def test_goals_start_empty_even_if_legacy_persona_exists(isolated):
    # Legacy persona.json must NOT be auto-migrated into goals.json.
    (isolated / "persona.json").write_text(
        json.dumps({"responses": [{"answer": "Python", "impact": 3}]}),
        encoding="utf-8",
    )

    assert goals_mod.load_goals() == []
    assert not (isolated / "goals.json").exists()


def test_goal_crud_and_snooze_persistence(isolated):
    embedder = vc.make_embedder(
        FakeSentenceTransformer(
            {
                "Learn Docker": [1.0, 0.0, 0.0],
                "Master Kubernetes": [0.0, 1.0, 0.0],
            }
        )
    )
    today = date(2026, 5, 1)

    goal = goals_mod.add_goal("Learn Docker", 5, embedder=embedder, today=today)
    loaded = goals_mod.load_goals()
    assert len(loaded) == 1
    assert loaded[0].id == goal.id
    assert loaded[0].impact == 5

    updated = goals_mod.update_goal(
        goal.id, text="Master Kubernetes", impact=4, embedder=embedder
    )
    assert updated.text == "Master Kubernetes"
    assert updated.vector == pytest.approx([0.0, 1.0, 0.0])
    assert updated.impact == 4

    snoozed = goals_mod.snooze_goal(goal.id, 3, today=today)
    assert snoozed.snooze_until == date(2026, 5, 4)

    # Deleting a goal clears stale links on active tasks.
    tasks.add_tasks("tech", "Deploy cluster", goal_id=goal.id, goal_source="manual")
    goals_mod.remove_goal(goal.id)
    assert goals_mod.load_goals() == []
    assert tasks.load_tasks()[0]["goal_id"] is None
    assert tasks.load_tasks()[0]["goal_source"] == "none"


# ── Task Creation & Goal Matching (AUTO / SUGGEST / NONE) ────────────────────


def test_create_task_with_goal_match_handles_auto_suggest_and_none(isolated):
    # Goal vector is [1, 0, 0]; t_low=0.35, t_high=0.50.
    # cos([1, 0, 0], [0.8, 0.6, 0]) = 0.8 >= 0.50 -> AUTO
    # cos([1, 0, 0], [0.42, 0.9075..., 0]) = 0.42 -> SUGGEST
    # cos([1, 0, 0], [0.1, 0.9949..., 0]) = 0.10 -> NONE
    fake = FakeSentenceTransformer(
        {
            "Learn Docker": [1.0, 0.0, 0.0],
            "Write Dockerfile": [0.8, 0.6, 0.0],
            "Container networking notes": [0.42, float(np.sqrt(1 - 0.42**2)), 0.0],
            "Buy groceries": [0.1, float(np.sqrt(1 - 0.1**2)), 0.0],
        }
    )
    embedder = vc.make_embedder(fake)
    goal = goals_mod.add_goal("Learn Docker", 5, embedder=embedder, today=date(2026, 5, 1))

    auto_task, auto_match = tasks.create_task_with_goal_match(
        "Write Dockerfile", "medium", embedder=embedder
    )
    assert auto_match.outcome is MatchOutcome.AUTO
    assert auto_task["goal_id"] == goal.id
    assert auto_task["goal_source"] == "auto"
    assert auto_task["vector"] is not None

    suggest_task, suggest_match = tasks.create_task_with_goal_match(
        "Container networking notes", "heavy", embedder=embedder
    )
    assert suggest_match.outcome is MatchOutcome.SUGGEST
    assert suggest_match.goal_id == goal.id
    # SUGGEST leaves task unlinked until 1-click confirmation.
    assert suggest_task["goal_id"] is None
    assert suggest_task["goal_source"] == "none"

    confirmed = tasks.confirm_task_goal(suggest_task["id"], suggest_match)
    assert confirmed["goal_id"] == goal.id
    assert confirmed["goal_source"] == "confirmed"

    none_task, none_match = tasks.create_task_with_goal_match(
        "Buy groceries", "light", embedder=embedder
    )
    assert none_match.outcome is MatchOutcome.NONE
    assert none_task["goal_id"] is None
    assert none_task["goal_source"] == "none"

    # Manual override still works.
    manual = tasks.set_task_goal(none_task["id"], goal.id)
    assert manual["goal_id"] == goal.id
    assert manual["goal_source"] == "manual"


# ── End-to-End Prioritization (goal_signals + rank_tasks + low_energy) ───────


def test_run_prioritization_wires_goal_signals_and_low_energy_toggle(isolated):
    embedder = vc.make_embedder(
        FakeSentenceTransformer({"Ship MVP": [1.0, 0.0, 0.0]})
    )
    now = datetime(2026, 5, 20, 12, 0, 0)
    # Goal created 10 days ago with no completions -> STALLED once pending task exists.
    goal = goals_mod.add_goal(
        "Ship MVP", 5, embedder=embedder, today=date(2026, 5, 10)
    )

    tasks.add_tasks(
        "work",
        "Urgent heavy bugfix",
        deadline=(now + timedelta(hours=3)).isoformat(),
        cognitive_weight="heavy",
    )
    tasks.add_tasks(
        "work",
        "Heavy goal milestone",
        cognitive_weight="heavy",
        goal_id=goal.id,
        goal_match_score=0.70,
        goal_source="auto",
    )
    tasks.add_tasks(
        "work",
        "Light goal doc",
        cognitive_weight="light",
        goal_id=goal.id,
        goal_match_score=0.70,
        goal_source="auto",
    )
    tasks.add_tasks(
        "personal",
        "Clean desk",
        cognitive_weight="light",
    )

    # Normal energy (unified scoring from #176): the two goal tasks tie at
    # do-now 0.80 with the stalled-goal boost, heavy breaks the tie first,
    # and both outrank the imminent non-goal bugfix.
    normal = engine.run_prioritization(display=False, now=now)
    assert normal["task_count"] == 4
    assert normal["context"] == "growth"
    assert normal["low_energy"] is False
    ranked = normal["all_tasks_ranked"]
    assert set(ranked[0]) == EXPECTED_TASK_FIELDS
    assert ranked[0]["title"] == "Heavy goal milestone"
    assert ranked[0]["imminent"] is False
    assert ranked[0]["quadrant"] == "Q1"
    assert ranked[0]["stalled_boost_applied"] is True
    imminent = next(t for t in ranked if t["title"] == "Urgent heavy bugfix")
    assert imminent["imminent"] is True
    assert imminent["quadrant"] == "Q3"
    assert any(t["stalled_boost_applied"] for t in ranked)

    # Turn on 4-hour low-energy toggle: the light goal task now beats the
    # heavy goal task (fit factor drops the heavy task's do-now score).
    goals_mod.set_low_energy(True, now=now)
    assert goals_mod.is_low_energy_active(now=now + timedelta(hours=1)) is True
    assert goals_mod.is_low_energy_active(now=now + timedelta(hours=5)) is False

    low = engine.run_prioritization(display=False, now=now + timedelta(minutes=30))
    assert low["low_energy"] is True
    low_titles = [t["title"] for t in low["all_tasks_ranked"]]
    assert low_titles[0] == "Light goal doc"
    assert low_titles.index("Light goal doc") < low_titles.index("Heavy goal milestone")

    on_disk = json.loads(Path(engine.PRIORITIZE_FILE_PATH).read_text())
    assert on_disk == low
    assert engine.get_quadrant(ranked[0]["id"]) == "Q1"
    assert "Light goal doc" in engine.get_task_summary_for_chat(top_n=1)

    # dynamic_context still resolves ranked tasks cleanly.
    top = dynamic_context.load_top_tasks(top_n=1)
    assert top[0]["title"] == "Light goal doc"
    assert dynamic_context._task_priority(top[0], dynamic_context._priority_index()) == "DO NOW · FOCUS"


def test_due_reminders_and_completion_reset(isolated, monkeypatch):
    embedder = vc.make_embedder(
        FakeSentenceTransformer({"Learn Rust": [1.0, 0.0, 0.0]})
    )
    created = date(2026, 5, 1)
    goal = goals_mod.add_goal("Learn Rust", 4, embedder=embedder, today=created)

    # 8 days later with no tasks -> EMPTY and due for reminder.
    day_8 = date(2026, 5, 9)
    due = goals_mod.get_due_reminders(today=day_8, mark_reminded=True)
    assert len(due) == 1
    assert due[0][0].id == goal.id
    assert due[0][1].state is GoalState.EMPTY

    # Rate-limited on the next day.
    assert goals_mod.get_due_reminders(today=date(2026, 5, 10)) == []

    # Add and complete a task linked to the goal -> resets progress timer to ON_TRACK.
    tasks.add_tasks(
        "study",
        "Finish Rust chapter 1",
        goal_id=goal.id,
        goal_source="manual",
    )
    task_id = tasks.load_tasks()[0]["id"]
    tasks.mark_task_completed(task_id=task_id)

    # Simulate checking on today's date (when mark_task_completed stamped completed_at).
    today_real = datetime.now().date()
    # Add a pending task too so planned_ok is True as well.
    tasks.add_tasks(
        "study",
        "Finish Rust chapter 2",
        goal_id=goal.id,
        goal_source="manual",
    )
    goals_mod.update_goal(goal.id, last_reminded_at=None)
    assert goals_mod.get_due_reminders(today=today_real) == []


def test_empty_ranking_has_expected_shape(isolated):
    payload = engine.empty_ranking("nothing to do")

    assert payload["task_count"] == 0
    assert payload["_reason"] == "nothing to do"
    assert set(payload["quadrants"]) == {"Q1", "Q2", "Q3", "Q4"}
    assert payload["quadrant_counts"] == {"Q1": 0, "Q2": 0, "Q3": 0, "Q4": 0}
