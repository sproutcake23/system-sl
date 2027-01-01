"""Atomic persona goal persistence, engine settings, reminders, and energy state."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

from goal_engine import (
    MODEL_NAME,
    Goal,
    GoalStatus,
    Settings as GoalSettings,
    due_reminders,
    load_goals as _engine_load_goals,
    make_goal,
    save_goals as _engine_save_goals,
)
from goal_engine.matching import Embedder
from priority_engine import PrioritySettings, as_datetime, low_energy_active

from system_sl.core.vector_converter import make_embedder
from system_sl.utils import get_tasks_file_path
from system_sl.utils.atomic_json import LoadStatus, atomic_write_json, load_json_with_status
from system_sl.utils.file_lock import file_lock

log = logging.getLogger(__name__)

GOALS_FILE_PATH = get_tasks_file_path("goals.json")
GOAL_SETTINGS_FILE_PATH = get_tasks_file_path("goal_settings.json")
PRIORITY_SETTINGS_FILE_PATH = get_tasks_file_path("priority_settings.json")
PRIORITY_STATE_FILE_PATH = get_tasks_file_path("priority_state.json")
GOALS_LOCK_PATH = get_tasks_file_path("tasks.lock")

_UNSET = object()


def _resolve_path(path, default_path: str) -> Path:
    return Path(path) if path is not None else Path(default_path)


def load_goal_settings(path=None) -> GoalSettings:
    """Load ``goal_engine.Settings`` from JSON, falling back to defaults."""
    target = _resolve_path(path, GOAL_SETTINGS_FILE_PATH)
    try:
        return GoalSettings.load(target)
    except Exception as exc:
        log.warning("Could not load goal settings from %s: %s", target, exc)
        return GoalSettings()


def save_goal_settings(settings: GoalSettings, path=None) -> None:
    """Persist ``goal_engine.Settings`` to ``goal_settings.json``."""
    target = _resolve_path(path, GOAL_SETTINGS_FILE_PATH)
    with file_lock(GOALS_LOCK_PATH):
        settings.save(target)


def load_priority_settings(path=None) -> PrioritySettings:
    """Load ``priority_engine.PrioritySettings`` from JSON, falling back to defaults."""
    target = _resolve_path(path, PRIORITY_SETTINGS_FILE_PATH)
    try:
        return PrioritySettings.load(target)
    except Exception as exc:
        log.warning("Could not load priority settings from %s: %s", target, exc)
        return PrioritySettings()


def save_priority_settings(settings: PrioritySettings, path=None) -> None:
    """Persist ``priority_engine.PrioritySettings`` to ``priority_settings.json``."""
    target = _resolve_path(path, PRIORITY_SETTINGS_FILE_PATH)
    with file_lock(GOALS_LOCK_PATH):
        settings.save(target)


def load_goals(path=None) -> list[Goal]:
    """Load atomic ``Goal`` objects from ``goals.json`` (empty when missing)."""
    target = _resolve_path(path, GOALS_FILE_PATH)
    with file_lock(GOALS_LOCK_PATH):
        return _engine_load_goals(target, MODEL_NAME)


def save_goals(goals: Iterable[Goal], path=None) -> None:
    """Persist atomic ``Goal`` objects to ``goals.json`` with model metadata."""
    target = _resolve_path(path, GOALS_FILE_PATH)
    with file_lock(GOALS_LOCK_PATH):
        _engine_save_goals(target, list(goals), MODEL_NAME)


MAX_GOAL_NOTES_CHARS = 20000


def _clean_goal_notes(notes) -> str:
    if notes is None:
        return ""
    if not isinstance(notes, str):
        raise ValueError("notes must be a string")
    cleaned = notes.strip()
    if len(cleaned) > MAX_GOAL_NOTES_CHARS:
        raise ValueError(f"notes must be at most {MAX_GOAL_NOTES_CHARS} characters")
    return cleaned


def add_goal(
    text: str,
    impact: int,
    *,
    embedder: Embedder | None = None,
    today: date | None = None,
    plan_window_days: int | None = None,
    progress_window_days: int | None = None,
    notes: str = "",
    path=None,
) -> Goal:
    """Create, embed, and persist a new atomic ``Goal``."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("goal text is required")

    embed_fn = embedder or make_embedder()
    goal = make_goal(
        uuid.uuid4().hex,
        clean_text,
        impact,
        today or date.today(),
        embed_fn,
    )
    goal.plan_window_days = plan_window_days
    goal.progress_window_days = progress_window_days
    goal.notes = _clean_goal_notes(notes)

    target = _resolve_path(path, GOALS_FILE_PATH)
    with file_lock(GOALS_LOCK_PATH):
        goals = _engine_load_goals(target, MODEL_NAME)
        goals.append(goal)
        _engine_save_goals(target, goals, MODEL_NAME)
    return goal


def update_goal(
    goal_id: str,
    *,
    text: str | None = None,
    impact: int | None = None,
    plan_window_days: int | None | object = _UNSET,
    progress_window_days: int | None | object = _UNSET,
    snooze_until: date | None | object = _UNSET,
    clear_snooze: bool = False,
    last_reminded_at: date | None | object = _UNSET,
    notes: str | None | object = _UNSET,
    embedder: Embedder | None = None,
    path=None,
) -> Goal:
    """Edit an existing goal in place; re-embeds if ``text`` changes."""
    if not goal_id:
        raise ValueError("goal_id is required")

    target = _resolve_path(path, GOALS_FILE_PATH)
    with file_lock(GOALS_LOCK_PATH):
        goals = _engine_load_goals(target, MODEL_NAME)
        existing = next((g for g in goals if g.id == goal_id), None)
        if existing is None:
            raise ValueError(f"Goal '{goal_id}' not found")

        new_text = existing.text
        new_vector = list(existing.vector)
        if text is not None:
            clean_text = text.strip()
            if not clean_text:
                raise ValueError("goal text is required")
            if clean_text != existing.text:
                embed_fn = embedder or make_embedder()
                new_vector = [float(x) for x in embed_fn(clean_text)]
            new_text = clean_text

        new_impact = existing.impact if impact is None else impact
        new_plan = (
            existing.plan_window_days
            if plan_window_days is _UNSET
            else plan_window_days
        )
        new_progress = (
            existing.progress_window_days
            if progress_window_days is _UNSET
            else progress_window_days
        )
        if clear_snooze:
            new_snooze = None
        elif snooze_until is not _UNSET:
            new_snooze = snooze_until
        else:
            new_snooze = existing.snooze_until

        new_reminded = (
            existing.last_reminded_at
            if last_reminded_at is _UNSET
            else last_reminded_at
        )
        new_notes = (
            existing.notes
            if notes is _UNSET
            else _clean_goal_notes("" if notes is None else notes)
        )

        updated = Goal(
            id=existing.id,
            text=new_text,
            vector=new_vector,
            impact=new_impact,
            created_at=existing.created_at,
            plan_window_days=new_plan,
            progress_window_days=new_progress,
            snooze_until=new_snooze,
            last_reminded_at=new_reminded,
            notes=new_notes,
        )
        idx = goals.index(existing)
        goals[idx] = updated
        _engine_save_goals(target, goals, MODEL_NAME)
    return updated


def remove_goal(goal_id: str, *, path=None) -> Goal:
    """Delete a goal and unlink any active tasks referencing it."""
    if not goal_id:
        raise ValueError("goal_id is required")

    target = _resolve_path(path, GOALS_FILE_PATH)
    with file_lock(GOALS_LOCK_PATH):
        goals = _engine_load_goals(target, MODEL_NAME)
        removed = next((g for g in goals if g.id == goal_id), None)
        if removed is None:
            raise ValueError(f"Goal '{goal_id}' not found")
        remaining = [g for g in goals if g.id != goal_id]
        _engine_save_goals(target, remaining, MODEL_NAME)

        from system_sl.core.tasks import clear_goal_links

        clear_goal_links(goal_id)
    return removed


def snooze_goal(
    goal_id: str,
    days: int,
    *,
    today: date | None = None,
    path=None,
) -> Goal:
    """Snooze neglect reminders for ``goal_id`` for ``days`` calendar days."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError("snooze days must be a positive integer")
    anchor = today or date.today()
    return update_goal(goal_id, snooze_until=anchor + timedelta(days=days), path=path)


def get_due_reminders(
    *,
    today: date | None = None,
    mark_reminded: bool = False,
    goals_path=None,
    settings_path=None,
) -> list[tuple[Goal, GoalStatus]]:
    """Return due ``(Goal, GoalStatus)`` reminders, optionally stamping ``last_reminded_at``."""
    from system_sl.core.tasks import load_all_goal_tasks

    current_day = today or date.today()
    settings = load_goal_settings(settings_path)
    target = _resolve_path(goals_path, GOALS_FILE_PATH)

    with file_lock(GOALS_LOCK_PATH):
        goals = _engine_load_goals(target, MODEL_NAME)
        if not goals:
            return []
        tasks = load_all_goal_tasks()
        due = due_reminders(goals, tasks, current_day, settings)
        if mark_reminded and due:
            for goal, _status in due:
                goal.last_reminded_at = current_day
            _engine_save_goals(target, goals, MODEL_NAME)
        return due


def get_low_energy_since(state_path=None) -> datetime | None:
    """Read the persisted ``low_energy_since`` timestamp, or ``None``."""
    target = _resolve_path(state_path, PRIORITY_STATE_FILE_PATH)
    try:
        status, data, _backup = load_json_with_status(target)
    except OSError:
        log.debug("Could not read priority state from %s", target, exc_info=True)
        return None
    if status is not LoadStatus.OK or not isinstance(data, dict):
        return None
    raw = data.get("low_energy_since")
    if not raw:
        return None
    try:
        return as_datetime(raw)
    except (TypeError, ValueError):
        return None


def is_low_energy_active(
    now: datetime | None = None,
    *,
    state_path=None,
    settings_path=None,
) -> bool:
    """Return True while the 4-hour low-energy toggle is currently active."""
    since = get_low_energy_since(state_path)
    settings = load_priority_settings(settings_path)
    return low_energy_active(since, now or datetime.now(), settings)


def set_low_energy(
    enabled: bool,
    *,
    now: datetime | None = None,
    state_path=None,
) -> datetime | None:
    """Enable (stamping ``now``) or disable the low-energy toggle."""
    target = _resolve_path(state_path, PRIORITY_STATE_FILE_PATH)
    since = (now or datetime.now()) if enabled else None
    payload = {"low_energy_since": since.isoformat() if since is not None else None}
    with file_lock(GOALS_LOCK_PATH):
        atomic_write_json(target, payload)
    return since
