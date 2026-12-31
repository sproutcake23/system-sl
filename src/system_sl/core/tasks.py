import html
import logging
import math
import random
import uuid
from datetime import date, datetime

from goal_engine import (
    COMPLETED,
    PENDING,
    Goal,
    GoalMatch,
    Settings as GoalSettings,
    Task as GoalTask,
    confirm_suggestion,
    process_new_task,
    set_goal_manually,
)
from goal_engine.models import GOAL_SOURCES, to_date
from priority_engine import CognitiveWeight, PriorityTask
from priority_engine.adapters import GoalSignal

from system_sl.utils import get_tasks_file_path, load_data, save_data
from system_sl.utils.atomic_json import LoadStatus
from system_sl.utils.file_lock import file_lock
from system_sl.utils.json_client import load_data_result

log = logging.getLogger(__name__)

TASKS_FILE_PATH = get_tasks_file_path("tasks.json")
TASK_ORDER_FILE_PATH = get_tasks_file_path("task_order.json")
COMPLETED_TASKS_FILE_PATH = get_tasks_file_path("completed_tasks.json")
# Shared advisory lock. The GUI, CLI, and --bg notifier mutate these files,
# so every read-modify-write sequence must hold this across processes.
TASKS_LOCK_PATH = get_tasks_file_path("tasks.lock")


class DataFileUnavailable(OSError):
    """A data file exists but could not be read, so it must not be rewritten."""


def _require_readable(path: str) -> None:
    """Refuse to rewrite ``path`` when its current contents could not be read."""
    result = load_data_result(path)
    if result.status is LoadStatus.UNREADABLE:
        raise DataFileUnavailable(
            f"Could not read {path} ({result.error}); not saving over it."
        )
    if result.status is LoadStatus.CORRUPT and result.corrupt_path is None:
        raise DataFileUnavailable(
            f"{path} is damaged and could not be moved aside; not saving over it."
        )


def sanitize_title(title: str) -> str:
    """Return a task title as the Player wrote it (trimmed, never HTML-escaped)."""
    if not isinstance(title, str):
        return ""
    return title.strip()


def _new_task_id() -> str:
    return uuid.uuid4().hex


_SCHEMA_DEFAULTS = {
    "description": "",
    "cognitive_weight": "medium",
    "vector": None,
    "goal_id": None,
    "goal_match_score": None,
    "goal_source": "none",
    # Free-form multi-line notepad (Striver-style). Kept separate from
    # ``description`` so long diary entries never pollute the embedding text
    # used for goal matching.
    "notes": "",
    # Manual Eisenhower override from dragging a task in the matrix:
    # "Q1".."Q4", or None to follow the computed quadrant.
    "quadrant_override": None,
    # Notification scheduling. ``remind_at`` is the user-picked next
    # reminder; ``notification_snoozed`` silences the task until it is
    # completed or manually unsnoozed.
    "remind_at": None,
    "snoozed_until": None,
    "notification_snoozed": False,
    "last_notified_at": None,
}

_UNSET = object()

QUADRANT_KEYS = ("Q1", "Q2", "Q3", "Q4")

MAX_NOTES_CHARS = 20000


def clean_deadline_value(deadline) -> str | None:
    """Normalize a deadline to ``YYYY-MM-DD`` or ISO ``YYYY-MM-DDTHH:MM``.

    ``None``/empty means no deadline. Anything else must parse as a date
    or datetime; garbage raises ``ValueError`` instead of being stored
    verbatim and silently ignored later by the priority engine.
    Timezone-aware datetimes are converted to naive local time (the
    storage format everywhere else is naive local ISO).
    """
    if deadline is None:
        return None
    if not isinstance(deadline, str):
        raise ValueError(
            f"Invalid deadline {deadline!r}: expected YYYY-MM-DD or YYYY-MM-DDTHH:MM"
        )
    text = deadline.strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            return date.fromisoformat(text).isoformat()
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"Invalid deadline {deadline!r}: expected YYYY-MM-DD or YYYY-MM-DDTHH:MM"
        ) from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    # Preserve the caller's separator: existing stored deadlines use a
    # space ("2026-12-01 09:30") and round-tripping must not rewrite them.
    separator = " " if len(text) > 10 and text[10] == " " else "T"
    return parsed.isoformat(sep=separator, timespec="minutes")


def _clean_cognitive_weight(value) -> str:
    """Validate and normalize cognitive_weight to 'light', 'medium', or 'heavy'."""
    parsed = CognitiveWeight.parse(value)
    return parsed.name.lower()


def _clean_description(description) -> str:
    if description is None:
        return ""
    if not isinstance(description, str):
        raise ValueError("description must be a string")
    return description.strip()


def _clean_notes(notes) -> str:
    """Validate the free-form notepad text (multi-line preserved)."""
    if notes is None:
        return ""
    if not isinstance(notes, str):
        raise ValueError("notes must be a string")
    cleaned = notes.strip()
    if len(cleaned) > MAX_NOTES_CHARS:
        raise ValueError(f"notes must be at most {MAX_NOTES_CHARS} characters")
    return cleaned


def _clean_quadrant_override(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().upper() not in QUADRANT_KEYS:
        raise ValueError(f"quadrant_override must be one of {QUADRANT_KEYS} or None")
    return value.strip().upper()


def _parse_dt(value) -> datetime | None:
    """Parse a stored naive ISO date/datetime; garbage yields None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, datetime.min.time())
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            if len(text) == 10:
                return datetime.combine(date.fromisoformat(text), datetime.min.time())
            parsed = datetime.fromisoformat(text.replace(" ", "T"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _clean_remind_at(value) -> str | None:
    """Normalize a reminder/snooze timestamp like a deadline."""
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.isoformat(timespec="minutes")
    elif isinstance(value, date):
        value = value.isoformat()
    return clean_deadline_value(value)


def _clean_goal_source(source) -> str:
    if not isinstance(source, str) or source not in GOAL_SOURCES:
        raise ValueError(f"goal_source must be one of {GOAL_SOURCES}")
    return source


def _clean_goal_id(goal_id) -> str | None:
    if goal_id is None or goal_id == "":
        return None
    if not isinstance(goal_id, str):
        raise ValueError("goal_id must be a string or None")
    return goal_id.strip() or None


def _clean_goal_match_score(score) -> float | None:
    if score is None:
        return None
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError("goal_match_score must be a float or None")
    value = float(score)
    if not math.isfinite(value):
        raise ValueError("goal_match_score must be finite")
    return value


def _clean_vector(vector) -> list[float] | None:
    if vector is None:
        return None
    if not isinstance(vector, (list, tuple)):
        raise ValueError("vector must be a sequence of floats or None")
    cleaned: list[float] = []
    for item in vector:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError("vector elements must be numbers")
        val = float(item)
        if not math.isfinite(val):
            raise ValueError("vector elements must be finite")
        cleaned.append(val)
    return cleaned


def _needs_migration(tasks: list) -> bool:
    for task in tasks:
        if not isinstance(task, dict):
            continue
        if not task.get("id"):
            return True
        if task.get("source_id") and not isinstance(task.get("source_id"), str):
            return True
        if any(field not in task for field in _SCHEMA_DEFAULTS):
            return True
        weight = task.get("cognitive_weight")
        if not isinstance(weight, str) or weight not in ("light", "medium", "heavy"):
            return True
    return False


def _migrate_tasks(tasks: list) -> bool:
    """Give every task an id and the goal/priority engine schema fields."""
    changed = False
    structural_changed = False
    renamed: dict[str, str] = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        if not task.get("id"):
            task["id"] = _new_task_id()
            changed = True
            structural_changed = True
            title = task.get("title")
            if isinstance(title, str):
                unescaped = html.unescape(title)
                if unescaped != title:
                    task["title"] = unescaped
                    renamed[title] = unescaped
        if task.get("source_id") and not isinstance(task.get("source_id"), str):
            task["source_id"] = str(task["source_id"])
            changed = True
            structural_changed = True
        for field, default in _SCHEMA_DEFAULTS.items():
            if field not in task:
                task[field] = default
                changed = True
        raw_weight = task.get("cognitive_weight")
        if not isinstance(raw_weight, str) or raw_weight not in ("light", "medium", "heavy"):
            try:
                task["cognitive_weight"] = _clean_cognitive_weight(raw_weight)
            except ValueError:
                task["cognitive_weight"] = "medium"
            changed = True
    if structural_changed:
        _migrate_side_files(renamed)
    return changed


def _migrate_side_files(renamed: dict[str, str]) -> None:
    """Carry the one-time title unescape into the order and completed files."""
    if renamed:
        _rewrite_order_entries(
            lambda entries: [
                renamed.get(e, e) if isinstance(e, str) else e for e in entries
            ]
        )

    completed = load_data(COMPLETED_TASKS_FILE_PATH)
    if isinstance(completed, list):
        changed = False
        for entry in completed:
            if (
                isinstance(entry, dict)
                and not entry.get("id")
                and not entry.get("literal_title")
            ):
                title = entry.get("title")
                if isinstance(title, str):
                    entry["title"] = html.unescape(title)
                entry["literal_title"] = True
                changed = True
        if changed:
            save_completed_tasks(completed)


def load_tasks():
    """Fetch active tasks from storage and automatically run safe schema migrations."""
    result = load_data_result(TASKS_FILE_PATH)
    if result.status is LoadStatus.UNREADABLE:
        return []
    raw = result.data

    if raw is None:
        return []

    if not isinstance(raw, dict):
        if isinstance(raw, list):
            if _needs_migration(raw):
                with file_lock(TASKS_LOCK_PATH):
                    fresh = load_data_result(TASKS_FILE_PATH).data
                    if isinstance(fresh, list):
                        raw = fresh
                        if _migrate_tasks(raw):
                            save_tasks(raw)
            return raw
        return []

    # Legacy dict format: {"category": [tasks...]} -> migrate to flat list
    with file_lock(TASKS_LOCK_PATH):
        fresh = load_data_result(TASKS_FILE_PATH).data
        if isinstance(fresh, list):
            return load_tasks()
        if isinstance(fresh, dict):
            raw = fresh
        new_data = []
        for category, task_list in raw.items():
            if not isinstance(task_list, list):
                continue
            for task in task_list:
                if isinstance(task, str):
                    new_data.append(
                        {
                            "title": task,
                            "created_at": datetime.now().isoformat(),
                            "deadline": None,
                            "category": category,
                        }
                    )
                elif isinstance(task, dict):
                    new_data.append(task)

        _migrate_tasks(new_data)
        if new_data:
            save_tasks(new_data)
    return new_data


def save_tasks(tasks: dict | list):
    """Persist active tasks to ``tasks.json``."""
    save_data(TASKS_FILE_PATH, tasks)


def _find_task(tasks: list, key: str):
    """Find a task by stable id, falling back to its title for old callers."""
    if not key:
        return None
    for task in tasks:
        if isinstance(task, dict) and task.get("id") == key:
            return task
    for task in tasks:
        if isinstance(task, dict) and task.get("title") == key:
            return task
    return None


def add_tasks(
    task_type: str = "general",
    task_title: str = "none",
    deadline: str | None = None,
    source_id: str | None = None,
    *,
    cognitive_weight: str | int | CognitiveWeight = "medium",
    description: str = "",
    goal_id: str | None = None,
    goal_match_score: float | None = None,
    goal_source: str = "none",
    vector: list[float] | None = None,
    notes: str = "",
    quadrant_override: str | None = None,
    remind_at=None,
    **_legacy_kwargs,
):
    """Register a task, or update the deadline of an existing one."""
    if not isinstance(task_title, str) or not task_title.strip():
        raise ValueError("Task title must be a non-empty string")

    task_title = sanitize_title(task_title)
    weight_value = _clean_cognitive_weight(cognitive_weight)
    deadline = clean_deadline_value(deadline)
    desc_value = _clean_description(description)
    notes_value = _clean_notes(notes)
    quadrant_value = _clean_quadrant_override(quadrant_override)
    remind_value = _clean_remind_at(remind_at)
    goal_id_value = _clean_goal_id(goal_id)
    goal_score_value = _clean_goal_match_score(goal_match_score)
    goal_source_value = _clean_goal_source(goal_source)
    vector_value = _clean_vector(vector)

    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        tasks = load_tasks()

        if source_id:
            existing = next(
                (t for t in tasks if t.get("source_id") == source_id), None
            )
            if existing is not None:
                if deadline and existing.get("deadline") != deadline:
                    existing["deadline"] = deadline
                    save_tasks(tasks)
                    log.info(f"Updated deadline for '{task_title}' to {deadline}")
                raise ValueError(f"Task '{task_title}' already exists")

        for task in tasks:
            if task.get("title") == task_title:
                if source_id and not task.get("source_id"):
                    task["source_id"] = str(source_id)
                    save_tasks(tasks)
                if deadline and task.get("deadline") != deadline:
                    task["deadline"] = deadline
                    save_tasks(tasks)
                    log.info(f"Updated deadline for '{task_title}' to {deadline}")
                    return task_title

                raise ValueError(f"Task '{task_title}' already exists")

        if isinstance(task_type, str):
            task_type = task_type.lower().strip() or "general"
        else:
            task_type = "general"

        new_task = {
            "id": _new_task_id(),
            "title": task_title,
            "created_at": datetime.now().isoformat(),
            "deadline": deadline or None,
            "category": task_type,
            "description": desc_value,
            "cognitive_weight": weight_value,
            "vector": vector_value,
            "goal_id": goal_id_value,
            "goal_match_score": goal_score_value,
            "goal_source": goal_source_value,
            "notes": notes_value,
            "quadrant_override": quadrant_value,
            "remind_at": remind_value,
            "snoozed_until": None,
            "notification_snoozed": False,
            "last_notified_at": None,
        }
        if source_id:
            new_task["source_id"] = str(source_id)

        tasks.append(new_task)
        save_tasks(tasks)
    return task_title


def create_task_with_goal_match(
    task_title: str,
    cognitive_weight: str | int | CognitiveWeight = "medium",
    *,
    deadline: str | None = None,
    task_type: str = "general",
    description: str = "",
    embedder=None,
    goals: list[Goal] | None = None,
    goal_settings: GoalSettings | None = None,
    today: date | None = None,
    notes: str = "",
) -> tuple[dict, GoalMatch]:
    """Create a task, embed and match it via ``process_new_task()``, and save it.

    Returns ``(saved_task_dict, goal_match)`` so callers can handle
    ``MatchOutcome.AUTO``, ``MatchOutcome.SUGGEST``, and ``MatchOutcome.NONE``.
    """
    from system_sl.core.goals import load_goal_settings, load_goals
    from system_sl.core.vector_converter import make_embedder

    if not isinstance(task_title, str) or not task_title.strip():
        raise ValueError("Task title must be a non-empty string")

    clean_title = sanitize_title(task_title)
    clean_weight = _clean_cognitive_weight(cognitive_weight)
    clean_desc = _clean_description(description)

    goal_list = list(goals) if goals is not None else load_goals()
    settings = goal_settings or load_goal_settings()
    embed_fn = embedder or make_embedder()

    probe = GoalTask(
        id="pending",
        title=clean_title,
        created_at=today or date.today(),
        description=clean_desc,
    )
    match = process_new_task(probe, goal_list, embed_fn, settings)

    add_tasks(
        task_type=task_type,
        task_title=clean_title,
        deadline=deadline,
        cognitive_weight=clean_weight,
        description=clean_desc,
        goal_id=probe.goal_id,
        goal_match_score=probe.goal_match_score,
        goal_source=probe.goal_source,
        vector=probe.vector,
        notes=notes,
    )
    saved = _find_task(load_tasks(), clean_title)
    if saved is None:  # pragma: no cover - defensive
        raise RuntimeError(f"Saved task '{clean_title}' could not be reloaded")
    return saved, match


def confirm_task_goal(task_id: str, match: GoalMatch) -> dict:
    """Confirm a ``MatchOutcome.SUGGEST`` match on a stored task."""
    if not task_id:
        raise ValueError("task_id is required")

    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        tasks = load_tasks()
        task = _find_task(tasks, task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found")
        goal_task = to_goal_task(task, status=PENDING)
        confirm_suggestion(goal_task, match)
        task["goal_id"] = goal_task.goal_id
        task["goal_match_score"] = goal_task.goal_match_score
        task["goal_source"] = goal_task.goal_source
        save_tasks(tasks)
        return dict(task)


def set_task_goal(task_id: str, goal_id: str | None) -> dict:
    """Manually assign a goal (or ``None`` for no goal) to a stored task."""
    if not task_id:
        raise ValueError("task_id is required")

    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        tasks = load_tasks()
        task = _find_task(tasks, task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found")
        goal_task = to_goal_task(task, status=PENDING)
        set_goal_manually(goal_task, _clean_goal_id(goal_id))
        task["goal_id"] = goal_task.goal_id
        task["goal_source"] = goal_task.goal_source
        save_tasks(tasks)
        return dict(task)


def clear_goal_links(goal_id: str) -> int:
    """Clear stale links on active tasks referencing a deleted goal."""
    if not goal_id:
        return 0
    cleared = 0
    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        tasks = load_tasks()
        for task in tasks:
            if isinstance(task, dict) and task.get("goal_id") == goal_id:
                task["goal_id"] = None
                task["goal_match_score"] = None
                task["goal_source"] = "none"
                cleared += 1
        if cleared:
            save_tasks(tasks)
    return cleared


def remove_tasks(
    task_title: str | None = None,
    task_type: str = "none",
    *,
    task_id: str | None = None,
):
    """Remove a task by stable id (preferred) or by title."""
    key = task_id or task_title
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Task id or title must be a non-empty string")

    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        tasks = load_tasks()
        task = _find_task(tasks, key)
        if task is None:
            raise ValueError(f"Task '{key}' not found")

        removed_title = task.get("title", "")
        removed_id = task.get("id")
        tasks = [t for t in tasks if t is not task]
        save_tasks(tasks)
        _remove_from_task_order(removed_id, removed_title)
    return removed_title


def _remove_from_task_order(task_id: str | None, task_title: str) -> None:
    """Drop a task from ``task_order.json`` if it exists."""
    _rewrite_order_entries(
        lambda entries: [e for e in entries if e != task_id and e != task_title]
    )


def _rewrite_order_entries(fn) -> None:
    """Apply ``fn`` to both order lists, keeping everything else in the file."""
    order_data = load_data(TASK_ORDER_FILE_PATH)
    if not isinstance(order_data, dict):
        return
    updated = dict(order_data)
    for key in ("order", "manual"):
        if isinstance(order_data.get(key), list):
            updated[key] = fn(order_data[key])
    if updated != order_data:
        save_data(TASK_ORDER_FILE_PATH, updated)


def _order_keys(tasks: list) -> list:
    keys = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        key = task.get("id") or task.get("title")
        if key:
            keys.append(key)
    return keys


def save_ranked_order(tasks: list) -> None:
    """Record the ranking's output for ``get_topn_task()``."""
    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASK_ORDER_FILE_PATH)
        data = load_data(TASK_ORDER_FILE_PATH)
        updated = dict(data) if isinstance(data, dict) else {}
        updated["order"] = _order_keys(tasks)
        save_data(TASK_ORDER_FILE_PATH, updated)


def get_random_task():
    """Pick an outstanding item completely at random across all active tasks."""
    tasks = load_tasks()
    if not tasks:
        return None
    return random.choice(tasks)["title"]


def get_topn_tasks():
    """Return up to 3 active task dicts in the current ranked order."""
    with file_lock(TASKS_LOCK_PATH):
        active_tasks = [
            t
            for t in load_tasks()
            if isinstance(t, dict) and t.get("title")
        ]
        order_data = load_data(TASK_ORDER_FILE_PATH)
        if (
            not isinstance(order_data, dict)
            or "order" not in order_data
            or len(order_data["order"]) == 0
        ):
            entries = [t["title"] for t in active_tasks]
        else:
            entries = order_data["order"]

    by_id = {t["id"]: t for t in active_tasks if t.get("id")}
    by_title = {}
    for task in active_tasks:
        by_title.setdefault(task["title"], task)

    resolved = []
    seen_titles = set()
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            continue
        task = by_id.get(entry) or by_title.get(entry)
        if task is None:
            continue
        title = task["title"]
        if title in seen_titles:
            continue
        seen_titles.add(title)
        resolved.append(dict(task))
        if len(resolved) == 3:
            break

    return resolved


def get_topn_task():
    """Return up to 3 active task titles in the current ranked order."""
    return [task["title"] for task in get_topn_tasks()]


def load_completed_tasks():
    """Fetch completed tasks from storage and process legacy string-format migrations."""
    with file_lock(TASKS_LOCK_PATH):
        data = load_data(COMPLETED_TASKS_FILE_PATH)
        new_data = []
        if isinstance(data, dict):
            migrated = False
            for category, task_list in data.items():
                if not isinstance(task_list, list):
                    continue
                for task in task_list:
                    if isinstance(task, str):
                        new_data.append(
                            {
                                "title": task,
                                "created_at": datetime.now().isoformat(),
                                "category": category,
                            }
                        )
                        migrated = True
                    elif isinstance(task, dict):
                        new_data.append(task)
            data = new_data

            if migrated:
                save_completed_tasks(new_data)
    return data if isinstance(data, list) else []


def save_completed_tasks(tasks: dict | list):
    """Persist historical completion records."""
    save_data(COMPLETED_TASKS_FILE_PATH, tasks)


def edit_task(
    old_title: str | None,
    new_title: str,
    new_deadline: str | None = None,
    new_category: str | None = None,
    *,
    task_id: str | None = None,
    cognitive_weight: str | int | CognitiveWeight | None = None,
    description: str | None = None,
    notes: str | None = None,
    quadrant_override=_UNSET,
    remind_at=_UNSET,
    goal_id: str | None = None,
    goal_match_score: float | None = None,
    goal_source: str | None = None,
    vector: list[float] | None = None,
    clear_goal: bool = False,
    **_legacy_kwargs,
) -> str:
    """Edit a task by stable id (preferred) or by title."""
    key = task_id or old_title
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Task id or title must be a non-empty string")
    if not isinstance(new_title, str) or not new_title.strip():
        raise ValueError("New task title must be a non-empty string")

    if new_deadline:
        new_deadline = clean_deadline_value(new_deadline)
    new_title = sanitize_title(new_title)
    new_weight = (
        None if cognitive_weight is None else _clean_cognitive_weight(cognitive_weight)
    )
    new_desc = None if description is None else _clean_description(description)
    new_notes = None if notes is None else _clean_notes(notes)
    new_quadrant = (
        _UNSET
        if quadrant_override is _UNSET
        else _clean_quadrant_override(quadrant_override)
    )
    new_remind = _UNSET if remind_at is _UNSET else _clean_remind_at(remind_at)
    new_goal_id = None if clear_goal else (None if goal_id is None else _clean_goal_id(goal_id))
    new_goal_score = (
        None
        if clear_goal or goal_match_score is None
        else _clean_goal_match_score(goal_match_score)
    )
    new_goal_source = (
        "none"
        if clear_goal
        else (None if goal_source is None else _clean_goal_source(goal_source))
    )
    new_vector = None if vector is None else _clean_vector(vector)

    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        tasks = load_tasks()
        task = _find_task(tasks, key)
        if task is None:
            raise ValueError(f"Task '{key}' not found")

        old_title = task.get("title", "")
        if new_title != old_title:
            for other in tasks:
                if other is not task and other.get("title") == new_title:
                    raise ValueError(f"Task '{new_title}' already exists")

        task["title"] = new_title
        if new_deadline is not None:
            task["deadline"] = new_deadline or None
        if new_category is not None:
            task["category"] = (
                new_category.lower().strip() or "general"
                if isinstance(new_category, str)
                else "general"
            )
        if new_weight is not None:
            task["cognitive_weight"] = new_weight
        if new_desc is not None:
            task["description"] = new_desc
        if new_notes is not None:
            task["notes"] = new_notes
        if new_quadrant is not _UNSET:
            task["quadrant_override"] = new_quadrant
        if new_remind is not _UNSET:
            task["remind_at"] = new_remind
            task["snoozed_until"] = None
            task["notification_snoozed"] = False
        if clear_goal:
            task["goal_id"] = None
            task["goal_match_score"] = None
            task["goal_source"] = "none"
        else:
            if goal_id is not None:
                task["goal_id"] = new_goal_id
            if goal_match_score is not None:
                task["goal_match_score"] = new_goal_score
            if new_goal_source is not None:
                task["goal_source"] = new_goal_source
        if new_vector is not None:
            task["vector"] = new_vector

        save_tasks(tasks)
        _rewrite_order_entries(
            lambda entries: [new_title if e == old_title else e for e in entries]
        )

    return new_title


def _update_task_fields(task_id: str, **fields) -> dict:
    """Load, patch ``fields`` onto one task, and save. Returns the task dict."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id is required")
    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        tasks = load_tasks()
        task = _find_task(tasks, task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found")
        task.update(fields)
        save_tasks(tasks)
        return dict(task)


def set_task_notes(task_id: str, notes: str) -> dict:
    """Replace a task's free-form notepad text."""
    return _update_task_fields(task_id, notes=_clean_notes(notes))


def set_task_quadrant_override(task_id: str, quadrant: str | None) -> dict:
    """Pin a task to a matrix quadrant (``None`` clears back to automatic)."""
    return _update_task_fields(
        task_id, quadrant_override=_clean_quadrant_override(quadrant)
    )


def snooze_task(task_id: str, until=None) -> dict:
    """Silence notifications for one task.

    ``until`` is a datetime/date/ISO string (timed snooze) or ``None`` for
    an indefinite snooze that lasts until the task is completed or the
    snooze is cleared with :func:`clear_task_snooze`.
    """
    if until is None:
        return _update_task_fields(
            task_id, snoozed_until=None, notification_snoozed=True
        )
    return _update_task_fields(
        task_id,
        snoozed_until=_clean_remind_at(until),
        notification_snoozed=False,
    )


def clear_task_snooze(task_id: str) -> dict:
    """Undo a timed or indefinite notification snooze."""
    return _update_task_fields(
        task_id, snoozed_until=None, notification_snoozed=False
    )


def mark_task_notified(task_id: str, when: datetime | None = None) -> dict:
    """Stamp ``last_notified_at`` after a reminder popup showed the task."""
    stamp = (when or datetime.now()).isoformat(timespec="minutes")
    return _update_task_fields(task_id, last_notified_at=stamp)


def is_task_notification_due(task, now: datetime | None = None, interval_minutes: float = 60) -> bool:
    """Whether the hourly notifier should show ``task`` right now.

    A user-picked ``remind_at`` wins: the task becomes due at that time and,
    once notified, falls back to the global cadence. Without one, the task
    is due when it has never been notified or the cadence has elapsed.
    Snoozed tasks (timed or indefinite) are never due.
    """
    if not isinstance(task, dict) or not task.get("title"):
        return False
    moment = now or datetime.now()
    if task.get("notification_snoozed"):
        return False
    snoozed_until = _parse_dt(task.get("snoozed_until"))
    if snoozed_until is not None and snoozed_until > moment:
        return False
    last = _parse_dt(task.get("last_notified_at"))
    remind_at = _parse_dt(task.get("remind_at"))
    if remind_at is not None and (last is None or last < remind_at):
        return remind_at <= moment
    if last is None:
        return True
    try:
        interval = float(interval_minutes)
    except (TypeError, ValueError):
        interval = 60.0
    if interval <= 0:
        return True
    return (moment - last).total_seconds() >= interval * 60


def due_tasks_for_notification(
    now: datetime | None = None, interval_minutes: float = 60
) -> list[dict]:
    """All active tasks due for a notification, in stored order."""
    moment = now or datetime.now()
    return [
        dict(task)
        for task in load_tasks()
        if isinstance(task, dict)
        and is_task_notification_due(task, moment, interval_minutes)
    ]


def mark_task_completed(
    task_title: str | None = None,
    task_type: str = "none",
    *,
    task_id: str | None = None,
):
    """Move a task to completed history, preserving ``goal_id`` and metadata."""
    key = task_id or task_title
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Task id or title must be a non-empty string")

    with file_lock(TASKS_LOCK_PATH):
        _require_readable(TASKS_FILE_PATH)
        _require_readable(COMPLETED_TASKS_FILE_PATH)
        task = _find_task(load_tasks(), key)
        if task is None:
            raise ValueError(f"Task '{key}' not found")
        real_title = task.get("title", "")
        real_category = task.get("category") or task_type
        real_id = task.get("id")

        completed_tasks = load_completed_tasks()
        completion_entry = {
            "title": real_title,
            "completed_at": datetime.now().strftime("%Y-%m-%d"),
            "category": real_category,
            "goal_id": task.get("goal_id"),
            "goal_source": task.get("goal_source", "none"),
            "goal_match_score": task.get("goal_match_score"),
            "cognitive_weight": task.get("cognitive_weight", "medium"),
        }
        if task.get("created_at"):
            completion_entry["created_at"] = task["created_at"]
        if real_id:
            completion_entry["id"] = real_id
        else:
            completion_entry["literal_title"] = True

        if completion_entry not in completed_tasks:
            completed_tasks.append(completion_entry)
        save_completed_tasks(completed_tasks)

        removed_title = (
            remove_tasks(task_id=real_id) if real_id else remove_tasks(real_title)
        )
    return removed_title


def _safe_date(value, fallback: date) -> date:
    try:
        parsed = to_date(value)
        return parsed if parsed is not None else fallback
    except (TypeError, ValueError):
        return fallback


def to_goal_task(
    entry: dict,
    *,
    status: str = PENDING,
    fallback_id: str | None = None,
    default_date: date | None = None,
) -> GoalTask:
    """Convert an active or completed task dict to ``goal_engine.Task``."""
    today = default_date or date.today()
    completed_at = (
        _safe_date(entry.get("completed_at"), today)
        if status == COMPLETED and entry.get("completed_at")
        else None
    )
    created_fallback = completed_at or today
    created_at = _safe_date(entry.get("created_at"), created_fallback)
    raw_source = entry.get("goal_source", "none")
    goal_source = raw_source if raw_source in GOAL_SOURCES else "none"
    task_id = str(entry.get("id") or fallback_id or entry.get("title") or uuid.uuid4().hex)
    return GoalTask(
        id=task_id,
        title=str(entry.get("title") or ""),
        created_at=created_at,
        description=str(entry.get("description") or ""),
        status=status,
        completed_at=completed_at,
        vector=entry.get("vector"),
        goal_id=entry.get("goal_id"),
        goal_match_score=entry.get("goal_match_score"),
        goal_source=goal_source,
    )


def load_all_goal_tasks(*, default_date: date | None = None) -> list[GoalTask]:
    """Return both active (pending) and historical (completed) tasks for ``goal_engine``."""
    active = [t for t in load_tasks() if isinstance(t, dict)]
    completed = [c for c in load_completed_tasks() if isinstance(c, dict)]

    out = [
        to_goal_task(t, status=PENDING, fallback_id=f"pending-{idx}", default_date=default_date)
        for idx, t in enumerate(active)
    ]
    out.extend(
        to_goal_task(c, status=COMPLETED, fallback_id=f"completed-{idx}", default_date=default_date)
        for idx, c in enumerate(completed)
    )
    return out


def to_priority_task(
    entry: dict,
    signal: GoalSignal | None = None,
    *,
    default_now: datetime | None = None,
) -> PriorityTask:
    """Convert an active task dict and its ``GoalSignal`` to ``PriorityTask``."""
    fallback_now = default_now or datetime.now()
    created_raw = entry.get("created_at") or fallback_now
    try:
        from priority_engine import as_datetime

        created_dt = as_datetime(created_raw) or fallback_now
    except (TypeError, ValueError):
        created_dt = fallback_now

    deadline_raw = entry.get("deadline")
    try:
        from priority_engine import as_datetime

        deadline_val = as_datetime(deadline_raw, end_of_day=True)
    except (TypeError, ValueError):
        deadline_val = None

    raw_weight = entry.get("cognitive_weight", "medium")
    try:
        weight = CognitiveWeight.parse(raw_weight)
    except ValueError:
        weight = CognitiveWeight.MEDIUM

    return PriorityTask(
        id=str(entry["id"]),
        cognitive_weight=weight,
        created_at=created_dt,
        deadline=deadline_val,
        alignment=signal.alignment if signal is not None else None,
        goal_stalled=signal.goal_stalled if signal is not None else False,
        goal_impact=signal.goal_impact if signal is not None else None,
        goal_id=signal.goal_id if signal is not None else entry.get("goal_id"),
        title=str(entry.get("title") or "untitled"),
    )
