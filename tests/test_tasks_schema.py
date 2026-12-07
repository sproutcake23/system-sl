"""Task schema, validation, safe legacy migration, and completion history tests."""

import json

import pytest

import system_sl.core.tasks as tasks


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "TASKS_FILE_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(tasks, "TASK_ORDER_FILE_PATH", str(tmp_path / "task_order.json"))
    monkeypatch.setattr(
        tasks, "COMPLETED_TASKS_FILE_PATH", str(tmp_path / "completed_tasks.json")
    )
    monkeypatch.setattr(tasks, "TASKS_LOCK_PATH", str(tmp_path / "tasks.lock"))


def _stored_task(tmp_path):
    return json.loads((tmp_path / "tasks.json").read_text())[0]


# ── add_tasks ────────────────────────────────────────────────────────────────


def test_add_without_new_fields_stores_safe_defaults(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)

    tasks.add_tasks("study", "Read a paper")

    task = tasks.load_tasks()[0]
    assert task["description"] == ""
    assert task["cognitive_weight"] == "medium"
    assert task["vector"] is None
    assert task["goal_id"] is None
    assert task["goal_match_score"] is None
    assert task["goal_source"] == "none"


def test_add_with_cognitive_weight_and_goal_fields_stores_them(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)

    tasks.add_tasks(
        "study",
        "Read a paper",
        cognitive_weight="heavy",
        description="Deep dive",
        goal_id="g1",
        goal_match_score=0.62,
        goal_source="auto",
        vector=[1.0, 0.0],
    )

    task = tasks.load_tasks()[0]
    assert task["cognitive_weight"] == "heavy"
    assert task["description"] == "Deep dive"
    assert task["goal_id"] == "g1"
    assert task["goal_match_score"] == pytest.approx(0.62)
    assert task["goal_source"] == "auto"
    assert task["vector"] == [1.0, 0.0]


@pytest.mark.parametrize(
    ("raw_weight", "expected"),
    [
        (1, "light"),
        (2, "medium"),
        (3, "heavy"),
        ("LIGHT", "light"),
        (" Medium ", "medium"),
        ("heavy", "heavy"),
    ],
)
def test_cognitive_weight_accepts_int_and_strings(
    tmp_path, monkeypatch, raw_weight, expected
):
    _isolate(tmp_path, monkeypatch)

    tasks.add_tasks("study", "Task A", cognitive_weight=raw_weight)

    assert tasks.load_tasks()[0]["cognitive_weight"] == expected


# ── edit_task ────────────────────────────────────────────────────────────────


def test_edit_updates_new_schema_fields_and_clears_goal(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tasks.add_tasks(
        "study",
        "Read a paper",
        cognitive_weight="light",
        goal_id="g1",
        goal_match_score=0.55,
        goal_source="auto",
    )
    task_id = tasks.load_tasks()[0]["id"]

    tasks.edit_task(
        None,
        "Read a paper",
        task_id=task_id,
        cognitive_weight="heavy",
        description="Updated notes",
        goal_id="g2",
        goal_source="manual",
    )
    updated = tasks.load_tasks()[0]
    assert updated["cognitive_weight"] == "heavy"
    assert updated["description"] == "Updated notes"
    assert updated["goal_id"] == "g2"
    assert updated["goal_source"] == "manual"

    tasks.edit_task(None, "Read a paper", task_id=task_id, clear_goal=True)
    cleared = tasks.load_tasks()[0]
    assert cleared["goal_id"] is None
    assert cleared["goal_match_score"] is None
    assert cleared["goal_source"] == "none"


def test_edit_none_leaves_fields_unchanged(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tasks.add_tasks(
        "study",
        "Read a paper",
        cognitive_weight="heavy",
        goal_id="g1",
        goal_match_score=0.58,
        goal_source="confirmed",
    )
    task_id = tasks.load_tasks()[0]["id"]

    tasks.edit_task(None, "Read a paper (renamed)", task_id=task_id)

    task = tasks.load_tasks()[0]
    assert task["cognitive_weight"] == "heavy"
    assert task["goal_id"] == "g1"
    assert task["goal_match_score"] == pytest.approx(0.58)
    assert task["goal_source"] == "confirmed"


# ── migration & completion ───────────────────────────────────────────────────


def test_legacy_task_migration_adds_defaults_and_preserves_source_id(
    tmp_path, monkeypatch
):
    _isolate(tmp_path, monkeypatch)
    old_task = {
        "id": "fixed-id",
        "title": "Old task",
        "created_at": "2026-01-01T00:00:00",
        "deadline": None,
        "category": "study",
        "source_id": "google-42",
        "importance": 4,
        "importance_source": "user",
    }
    tasks.save_tasks([old_task])

    loaded = tasks.load_tasks()

    assert loaded[0]["source_id"] == "google-42"
    assert loaded[0]["cognitive_weight"] == "medium"
    assert loaded[0]["description"] == ""
    assert loaded[0]["vector"] is None
    assert loaded[0]["goal_id"] is None
    assert loaded[0]["goal_match_score"] is None
    assert loaded[0]["goal_source"] == "none"
    assert _stored_task(tmp_path)["cognitive_weight"] == "medium"


def test_legacy_dict_format_migrates_to_flat_list_with_defaults(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    (tmp_path / "tasks.json").write_text(
        json.dumps(
            {
                "study": [
                    {"title": "Old dict task", "deadline": None, "category": "study"}
                ]
            }
        )
    )

    loaded = tasks.load_tasks()

    assert isinstance(loaded, list)
    assert loaded[0]["title"] == "Old dict task"
    assert loaded[0]["cognitive_weight"] == "medium"
    assert loaded[0]["goal_source"] == "none"


def test_migration_is_idempotent_and_does_not_rewrite_unchanged_file(
    tmp_path, monkeypatch
):
    _isolate(tmp_path, monkeypatch)
    tasks.save_tasks(
        [{"id": "fixed-id", "title": "Old task", "category": "study"}]
    )
    first = tasks.load_tasks()
    first_on_disk = (tmp_path / "tasks.json").read_text()

    def fail_save(_tasks):
        raise AssertionError("load_tasks rewrote an already-migrated file")

    monkeypatch.setattr(tasks, "save_tasks", fail_save)

    assert tasks.load_tasks() == first
    assert (tmp_path / "tasks.json").read_text() == first_on_disk


def test_mark_task_completed_preserves_goal_id_and_metadata(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tasks.add_tasks(
        "study",
        "Build Docker container",
        cognitive_weight="heavy",
        goal_id="goal-docker",
        goal_match_score=0.71,
        goal_source="auto",
    )
    task_id = tasks.load_tasks()[0]["id"]

    tasks.mark_task_completed(task_id=task_id)

    completed = tasks.load_completed_tasks()
    assert len(completed) == 1
    assert completed[0]["id"] == task_id
    assert completed[0]["goal_id"] == "goal-docker"
    assert completed[0]["goal_source"] == "auto"
    assert completed[0]["goal_match_score"] == pytest.approx(0.71)
    assert completed[0]["cognitive_weight"] == "heavy"


# ── validation ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("weight", [0, 4, "extreme", True, False, None])
def test_invalid_cognitive_weight_is_rejected(tmp_path, monkeypatch, weight):
    _isolate(tmp_path, monkeypatch)

    with pytest.raises(ValueError):
        tasks.add_tasks("study", "Read a paper", cognitive_weight=weight)


def test_invalid_goal_source_is_rejected(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)

    with pytest.raises(ValueError):
        tasks.add_tasks("study", "Read a paper", goal_source="guess")


def test_edit_rejects_invalid_values_without_changing_task(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    tasks.add_tasks("study", "Read a paper", cognitive_weight="light")
    task_id = tasks.load_tasks()[0]["id"]

    with pytest.raises(ValueError):
        tasks.edit_task(
            None, "Read a paper", task_id=task_id, cognitive_weight="invalid"
        )
    with pytest.raises(ValueError):
        tasks.edit_task(None, "Read a paper", task_id=task_id, goal_source="guess")

    task = tasks.load_tasks()[0]
    assert task["cognitive_weight"] == "light"
    assert task["goal_source"] == "none"
