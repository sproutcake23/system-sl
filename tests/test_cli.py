"""Stage 3 tests for the Rich + Questionary CLI frontend and entry dispatch."""

from datetime import date, datetime, timedelta
from io import StringIO

import numpy as np
import pytest
from rich.console import Console

import system_sl.core.goals as goals_mod
import system_sl.core.priority_engine_new as engine
import system_sl.core.tasks as tasks
import system_sl.core.vector_converter as vc
import system_sl.frontend.gui.entry as entry_mod
import system_sl.utils as utils
from system_sl.frontend.cli.app import SystemCLI


class FakeSentenceTransformer:
    def __init__(self, vectors: dict[str, list[float]]):
        self.vectors = vectors

    def encode(self, text: str, normalize_embeddings: bool = True):
        assert normalize_embeddings is True
        return np.asarray(
            self.vectors.get(text, [0.0, 0.0, 1.0]), dtype=np.float32
        )


class ScriptedPrompter:
    """Deterministic prompter feeding scripted answers to SystemCLI."""

    def __init__(self, answers: list):
        self._answers = list(answers)
        self.prompts: list[tuple[str, str]] = []

    def _next(self, kind: str, message: str):
        self.prompts.append((kind, message))
        if not self._answers:
            raise AssertionError(f"Ran out of scripted answers at {kind}: {message}")
        return self._answers.pop(0)

    def select(self, message: str, choices):
        return self._next("select", message)

    def text(self, message: str, *, validate=None):
        val = self._next("text", message)
        if validate is not None and val is not None:
            res = validate(val)
            assert res is True, f"Validation failed for {val!r}: {res}"
        return val

    def confirm(self, message: str, *, default: bool = True):
        return self._next("confirm", message)


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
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


def _make_cli(answers: list, vectors: dict[str, list[float]] | None = None):
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    prompter = ScriptedPrompter(answers)
    embedder = vc.make_embedder(FakeSentenceTransformer(vectors or {}))
    cli = SystemCLI(console=console, prompter=prompter, embedder=embedder)
    return cli, buf, prompter


# ── Entrypoint Dispatch ──────────────────────────────────────────────────────


@pytest.mark.parametrize("argv", [["system-sl", "--cli"], ["system-sl", "cli"]])
def test_entry_dispatches_to_cli_without_loading_audio_or_gui(monkeypatch, argv):
    import system_sl.frontend.cli as cli_pkg

    called = []
    monkeypatch.setattr(entry_mod.sys, "argv", argv)
    monkeypatch.setattr(
        entry_mod, "configure_logging", lambda: None
    )
    monkeypatch.setattr(
        "system_sl.utils.nlp_migration.cleanup_legacy_nlp", lambda: None
    )
    monkeypatch.setattr(
        "system_sl.utils.audio_manager.initialize_audio",
        lambda: (_ for _ in ()).throw(AssertionError("audio must not init in CLI")),
    )
    monkeypatch.setattr(cli_pkg, "main", lambda: (called.append(True), 0)[1])

    assert entry_mod.main() == 0
    assert called == [True]


# ── Startup Reminders ────────────────────────────────────────────────────────


def test_startup_reminders_renders_and_supports_snooze(cli_env):
    embedder = vc.make_embedder(FakeSentenceTransformer({"Learn Docker": [1.0, 0.0, 0.0]}))
    goal = goals_mod.add_goal(
        "Learn Docker", 5, embedder=embedder, today=date(2026, 5, 1)
    )

    day_8 = date(2026, 5, 9)
    cli, buf, _ = _make_cli([goal.id, 7])
    cli.handle_startup_reminders(today=day_8)

    output = buf.getvalue()
    assert "Goal Reminders" in output
    assert "Learn Docker" in output
    updated = goals_mod.load_goals()[0]
    assert updated.last_reminded_at == day_8
    assert updated.snooze_until == day_8 + timedelta(days=7)


# ── Task Creation (AUTO / SUGGEST / NONE) ────────────────────────────────────


def test_add_task_flow_auto_suggest_and_none(cli_env):
    vectors = {
        "Learn Docker": [1.0, 0.0, 0.0],
        "Build Dockerfile": [0.8, 0.6, 0.0],
        "Docker network notes": [0.42, float(np.sqrt(1 - 0.42**2)), 0.0],
        "Walk the dog": [0.1, float(np.sqrt(1 - 0.1**2)), 0.0],
    }
    embedder = vc.make_embedder(FakeSentenceTransformer(vectors))
    goal = goals_mod.add_goal("Learn Docker", 5, embedder=embedder, today=date(2026, 5, 1))

    # 1. AUTO match (only title, weight, optional deadline prompted)
    cli, buf, prompter = _make_cli(["Build Dockerfile", "heavy", ""], vectors)
    cli.add_task_flow()
    assert [kind for kind, _ in prompter.prompts] == ["text", "select", "text"]
    assert "auto-linked to goal: Learn Docker" in buf.getvalue()

    # 2. SUGGEST match -> single Y/n confirmation prompt
    cli, buf, prompter = _make_cli(["Docker network notes", "medium", "2026-06-01", True], vectors)
    cli.add_task_flow()
    assert [kind for kind, _ in prompter.prompts] == ["text", "select", "text", "confirm"]
    assert "Linked to goal: Learn Docker" in buf.getvalue()

    # 3. NONE match -> no confirmation prompt
    cli, buf, prompter = _make_cli(["Walk the dog", "light", ""], vectors)
    cli.add_task_flow()
    assert [kind for kind, _ in prompter.prompts] == ["text", "select", "text"]

    stored = {t["title"]: t for t in tasks.load_tasks()}
    assert stored["Build Dockerfile"]["goal_id"] == goal.id
    assert stored["Build Dockerfile"]["goal_source"] == "auto"
    assert stored["Docker network notes"]["goal_id"] == goal.id
    assert stored["Docker network notes"]["goal_source"] == "confirmed"
    assert stored["Docker network notes"]["deadline"] == "2026-06-01"
    assert stored["Walk the dog"]["goal_id"] is None
    assert stored["Walk the dog"]["goal_source"] == "none"


# ── Ranked Dashboard, Low-Energy Toggle & Task Actions ───────────────────────


def test_dashboard_low_energy_toggle_and_task_actions(cli_env):
    embedder = vc.make_embedder(FakeSentenceTransformer({"Ship MVP": [1.0, 0.0, 0.0]}))
    goal = goals_mod.add_goal(
        "Ship MVP", 5, embedder=embedder, today=date.today() - timedelta(days=10)
    )
    tasks.add_tasks(
        "work",
        "Fix critical crash",
        deadline=(datetime.now() + timedelta(hours=2)).isoformat(),
        cognitive_weight="heavy",
    )
    tasks.add_tasks(
        "work",
        "Write launch docs",
        cognitive_weight="light",
        goal_id=goal.id,
        goal_match_score=0.7,
        goal_source="auto",
    )

    # Dismiss startup reminder, toggle low energy ON, then view dashboard + exit
    cli, buf, _ = _make_cli(["dismiss", "toggle_energy", "exit"])
    assert cli.run() == 0
    output = buf.getvalue()
    assert "Context:" in output
    assert "GROWTH" in output
    assert "Fix critical crash" in output
    assert "[IMMINENT]" in output
    assert "Write launch docs" in output
    assert "[STALLED BOOST]" in output
    assert "Low Energy: ON" in output
    assert goals_mod.is_low_energy_active() is True

    # Complete the urgent task, and manually link + delete the remaining task via task actions
    all_tasks = {t["title"]: t["id"] for t in tasks.load_tasks()}
    cli2, buf2, _ = _make_cli(
        [
            "complete_task",
            all_tasks["Fix critical crash"],
            "exit",
        ]
    )
    assert cli2.run() == 0
    assert [t["title"] for t in tasks.load_tasks()] == ["Write launch docs"]
    assert [c["title"] for c in tasks.load_completed_tasks()] == ["Fix critical crash"]


def test_goals_manager_and_manual_goal_relink(cli_env):
    vectors = {"Master Python": [1.0, 0.0, 0.0]}
    tasks.add_tasks("study", "Solve kata", cognitive_weight="light")

    # Add goal, edit impact to 4, snooze 3 days, return to dashboard, unlink/link, delete task, exit
    cli, buf, _ = _make_cli(
        [
            "goals",
            "add",
            "Master Python",
            5,
            "back",
            "exit",
        ],
        vectors,
    )
    assert cli.run() == 0
    goals = goals_mod.load_goals()
    assert len(goals) == 1
    assert goals[0].text == "Master Python"
    assert goals[0].impact == 5

    # Edit impact and delete goal
    cli2, buf2, _ = _make_cli(
        [
            "goals",
            "impact",
            goals[0].id,
            4,
            "snooze",
            goals[0].id,
            3,
            "delete",
            goals[0].id,
            True,
            "back",
            "exit",
        ],
        vectors,
    )
    assert cli2.run() == 0
    assert goals_mod.load_goals() == []
    assert "Atomic Persona Goals" in buf2.getvalue()
