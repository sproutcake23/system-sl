"""Prioritization orchestrator powered by ``goal_engine`` and ``priority_engine``."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

from goal_engine import (
    COMPLETED,
    PENDING,
    Goal,
    MatchOutcome,
    Settings as GoalSettings,
    evaluate_goal,
    match_task_to_goal,
    match_vector_to_goals,
    prepare_goal_matrix,
)
from priority_engine import (
    PrioritySettings,
    Quadrant,
    ScoredTask,
    fit_factor,
    rank_tasks,
    recent_completion_count,
)
from priority_engine.adapters import GoalSignal, goal_signals

from system_sl.core.goals import (
    get_low_energy_since,
    load_goal_settings,
    load_goals,
    load_priority_settings,
)
from system_sl.core.tasks import (
    load_completed_tasks,
    load_tasks,
    save_ranked_order,
    to_goal_task,
    to_priority_task,
)
from system_sl.utils import get_tasks_file_path
from system_sl.utils.atomic_json import atomic_write_json

log = logging.getLogger(__name__)

# Where the newest ranking snapshot lives. Kept as a module constant so tests
# can point it at a temporary config directory without touching the real one.
PRIORITIZE_FILE_PATH = get_tasks_file_path("prioritize.json")

_UNSET = object()

QUADRANTS = {
    Quadrant.Q1.value: {
        "name": "DO NOW · FOCUS",
        "icon": "fa6s.bolt",
        "subtitle": "Important and urgent",
    },
    Quadrant.Q2.value: {
        "name": "PLAN AHEAD",
        "icon": "fa6s.calendar-days",
        "subtitle": "Important, not urgent",
    },
    Quadrant.Q3.value: {
        "name": "URGENT · LOW IMPACT",
        "icon": "fa6s.forward-step",
        "subtitle": "Urgent, lower goal impact",
    },
    Quadrant.Q4.value: {
        "name": "BACKLOG / NOISE",
        "icon": "fa6s.trash",
        "subtitle": "Neither urgent nor important",
    },
}


def empty_ranking(reason: str) -> dict:
    """Build the degraded-result payload without loading any model."""
    return {
        "generated_at": datetime.now().isoformat(),
        "context": "growth",
        "importance_weight": 0.6,
        "urgency_weight": 0.4,
        "low_energy": False,
        "task_count": 0,
        "quadrant_counts": {q: 0 for q in QUADRANTS},
        "quadrants": {
            q: {
                "name": QUADRANTS[q]["name"],
                "icon": QUADRANTS[q]["icon"],
                "subtitle": QUADRANTS[q]["subtitle"],
                "tasks": [],
            }
            for q in QUADRANTS
        },
        "all_tasks_ranked": [],
        "_reason": reason,
    }


def _build_reason(
    scored: ScoredTask,
    task_dict: dict,
    goal_text: str | None,
    low_energy: bool,
) -> str:
    parts: list[str] = []
    if scored.imminent:
        parts.append("due soon / overdue")
    elif task_dict.get("deadline"):
        parts.append(f"due {task_dict['deadline']}")
    else:
        parts.append("no deadline")

    parts.append(f"weight: {task_dict.get('cognitive_weight', 'medium')}")
    if goal_text:
        parts.append(f"goal: {goal_text}")
    if scored.stalled_boost_applied:
        parts.append("goal stalled boost")
    if low_energy and not scored.fits_now:
        parts.append("heavy for low-energy")
    parts.append(f"do-now {scored.do_now_score:.2f}")
    return ", ".join(parts)


def _ranked_task_payload(
    scored: ScoredTask,
    task_dict: dict,
    goals_by_id: dict[str, Goal],
    low_energy: bool,
    suggested_match=None,
    *,
    alignment: float | None = None,
    goal_state: str | None = None,
    fit: float = 1.0,
) -> dict:
    goal_id = task_dict.get("goal_id")
    goal = goals_by_id.get(goal_id) if goal_id else None
    goal_text = goal.text if goal is not None else None
    sug_id = None
    sug_name = None
    sug_score = None
    if (
        suggested_match is not None
        and suggested_match.outcome is MatchOutcome.SUGGEST
        and suggested_match.goal_id in goals_by_id
    ):
        sug_id = suggested_match.goal_id
        sug_name = goals_by_id[sug_id].text
        sug_score = suggested_match.score
    # A user drag in the matrix pins the task to a quadrant; the computed
    # quadrant stays visible as ``auto_quadrant`` so the UI can offer reset.
    override = task_dict.get("quadrant_override")
    if not (isinstance(override, str) and override.upper() in QUADRANTS):
        override = None
    else:
        override = override.upper()
    effective_quadrant = override or scored.quadrant.value
    return {
        "id": task_dict.get("id"),
        "title": scored.title or task_dict.get("title", "untitled"),
        "category": task_dict.get("category", "general"),
        "deadline": task_dict.get("deadline"),
        "created_at": task_dict.get("created_at"),
        "description": task_dict.get("description", ""),
        "notes": task_dict.get("notes", ""),
        "quadrant_override": override,
        "auto_quadrant": scored.quadrant.value,
        "remind_at": task_dict.get("remind_at"),
        "snoozed_until": task_dict.get("snoozed_until"),
        "notification_snoozed": bool(task_dict.get("notification_snoozed")),
        "last_notified_at": task_dict.get("last_notified_at"),
        "cognitive_weight": task_dict.get("cognitive_weight", "medium"),
        "goal_id": goal_id,
        "goal_source": task_dict.get("goal_source", "none"),
        "goal_match_score": task_dict.get("goal_match_score"),
        "goal_name": goal_text,
        "goal_impact": goal.impact if goal is not None else None,
        "goal_state": goal_state,
        "alignment": alignment,
        "suggested_goal_id": sug_id,
        "suggested_goal_name": sug_name,
        "suggested_goal_score": sug_score,
        "rank": scored.rank,
        "importance": scored.importance,
        "urgency": scored.urgency,
        "priority": scored.priority,
        "do_now_score": scored.do_now_score,
        "score": scored.do_now_score,
        "quadrant": effective_quadrant,
        "imminent": scored.imminent,
        "fit_factor": fit,
        "fits_now": scored.fits_now,
        "load": scored.load,
        "stalled_boost_applied": scored.stalled_boost_applied,
        "reason": _build_reason(scored, task_dict, goal_text, low_energy),
    }


def _write_prioritization(payload: dict) -> None:
    atomic_write_json(PRIORITIZE_FILE_PATH, payload)


def load_latest_prioritization() -> dict:
    """Return the newest ranking snapshot, or a degraded payload."""
    try:
        raw = Path(PRIORITIZE_FILE_PATH).read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return empty_ranking("No prioritization found")
    except (OSError, TypeError, ValueError):
        log.debug("could not read the prioritization file", exc_info=True)
        return empty_ranking("Could not read prioritize.json")

    if not isinstance(data, dict):
        return empty_ranking("Could not read prioritize.json")
    return data


def get_quadrant(task_id_or_title: str) -> str | None:
    """Return ``Q1``..``Q4`` for a task in the latest snapshot, if present."""
    if not isinstance(task_id_or_title, str) or not task_id_or_title:
        return None

    key = task_id_or_title
    ranked = load_latest_prioritization().get("all_tasks_ranked")
    if not isinstance(ranked, list):
        return None

    for task in ranked:
        if isinstance(task, dict) and str(task.get("id")) == key:
            return task.get("quadrant")
    for task in ranked:
        if isinstance(task, dict) and str(task.get("title")) == key:
            return task.get("quadrant")
    return None


def get_task_summary_for_chat(top_n: int = 5) -> str:
    """Return one plain-text line per top-ranked task, for the chat prompt."""
    ranked = load_latest_prioritization().get("all_tasks_ranked")
    if not isinstance(ranked, list):
        ranked = []
    tasks_list = [task for task in ranked if isinstance(task, dict)]
    lines = []
    for index, task in enumerate(tasks_list[:top_n], start=1):
        quadrant = str(task.get("quadrant") or "").strip()
        label = quadrant
        if quadrant in QUADRANTS:
            label = f"{quadrant} {QUADRANTS[quadrant]['name']}"
        title = str(task.get("title") or "untitled")
        reason = str(task.get("reason") or "")
        lines.append(f"{index}. [{label}] {title} | {reason}")

    if not lines:
        return "No ranked tasks are available yet."
    return "\n".join(lines)


def run_prioritization(
    display: bool = True,
    *,
    now: datetime | None = None,
    goals: Iterable[Goal] | None = None,
    goal_settings: GoalSettings | None = None,
    priority_settings: PrioritySettings | None = None,
    low_energy_since: datetime | None | object = _UNSET,
) -> dict:
    """Rank every pending task with ``goal_signals()`` + ``rank_tasks()`` and save ``prioritize.json``."""
    started = time.monotonic()
    current_now = now or datetime.now()
    log.debug("[priority] start now=%s", current_now.isoformat())
    try:
        active_tasks = [t for t in load_tasks() if isinstance(t, dict)]
        if not active_tasks:
            result = empty_ranking("No tasks found")
        else:
            completed_tasks = [c for c in load_completed_tasks() if isinstance(c, dict)]
            goal_list = list(goals) if goals is not None else load_goals()
            g_settings = goal_settings or load_goal_settings()
            p_settings = priority_settings or load_priority_settings()
            energy_since = (
                get_low_energy_since()
                if low_energy_since is _UNSET
                else low_energy_since
            )

            all_goal_tasks = [
                to_goal_task(
                    t,
                    status=PENDING,
                    fallback_id=f"pending-{idx}",
                    default_date=current_now.date(),
                )
                for idx, t in enumerate(active_tasks)
            ] + [
                to_goal_task(
                    c,
                    status=COMPLETED,
                    fallback_id=f"completed-{idx}",
                    default_date=current_now.date(),
                )
                for idx, c in enumerate(completed_tasks)
            ]

            signals = goal_signals(
                all_goal_tasks, goal_list, current_now.date(), g_settings
            )
            priority_tasks = [
                to_priority_task(
                    t,
                    signals.get(str(t["id"]), GoalSignal(alignment=None, goal_stalled=False)),
                    default_now=current_now,
                )
                for t in active_tasks
            ]
            recent_done = recent_completion_count(
                (c.get("completed_at") for c in completed_tasks),
                current_now,
                p_settings,
            )

            ranking = rank_tasks(
                priority_tasks,
                current_now,
                p_settings,
                low_energy_since=energy_since,
                recent_completions=recent_done,
            )

            by_id = {str(t["id"]): t for t in active_tasks}
            goals_by_id = {g.id: g for g in goal_list}
            priority_by_id = {t.id: t for t in priority_tasks}
            goal_state_by_id = {
                g.id: evaluate_goal(g, all_goal_tasks, current_now.date(), g_settings).state.value
                for g in goal_list
            }
            strength = (
                p_settings.strength_low
                if ranking.low_energy
                else p_settings.strength_normal
            )
            suggested_by_id = {}
            if goal_list:
                try:
                    goal_ids, goal_matrix = prepare_goal_matrix(goal_list)
                except (TypeError, ValueError):
                    goal_ids, goal_matrix = None, None
                for t in active_tasks:
                    if (
                        t.get("goal_id") is None
                        and t.get("goal_source", "none") not in ("confirmed", "manual")
                        and t.get("vector")
                    ):
                        try:
                            if goal_matrix is not None and goal_ids:
                                m = match_vector_to_goals(
                                    t["vector"], goal_ids, goal_matrix, g_settings
                                )
                            else:
                                m = match_task_to_goal(
                                    t["vector"], goal_list, g_settings
                                )
                        except (TypeError, ValueError):
                            m = None
                        if m is not None and m.outcome is MatchOutcome.SUGGEST:
                            suggested_by_id[str(t["id"])] = m
            payload_tasks = []
            for scored in ranking.tasks:
                task_dict = by_id[scored.task_id]
                task_goal_id = task_dict.get("goal_id")
                payload_tasks.append(
                    _ranked_task_payload(
                        scored,
                        task_dict,
                        goals_by_id,
                        ranking.low_energy,
                        suggested_match=suggested_by_id.get(scored.task_id),
                        alignment=priority_by_id[scored.task_id].alignment,
                        goal_state=goal_state_by_id.get(task_goal_id),
                        fit=(
                            1.0
                            if scored.imminent
                            else fit_factor(scored.load, strength, p_settings)
                        ),
                    )
                )

            quadrant_tasks = {q: [] for q in QUADRANTS}
            for task in payload_tasks:
                quadrant_tasks[task["quadrant"]].append(task)

            result = {
                "generated_at": current_now.isoformat(),
                "context": ranking.context.value,
                "importance_weight": ranking.importance_weight,
                "urgency_weight": ranking.urgency_weight,
                "low_energy": ranking.low_energy,
                "task_count": len(payload_tasks),
                "quadrant_counts": {
                    q: len(q_tasks) for q, q_tasks in quadrant_tasks.items()
                },
                "quadrants": {
                    q: {
                        "name": QUADRANTS[q]["name"],
                        "icon": QUADRANTS[q]["icon"],
                        "subtitle": QUADRANTS[q]["subtitle"],
                        "tasks": q_tasks,
                    }
                    for q, q_tasks in quadrant_tasks.items()
                },
                "all_tasks_ranked": payload_tasks,
            }
            save_ranked_order(payload_tasks)
    except Exception as exc:
        log.warning("Prioritization failed: %s", exc, exc_info=True)
        result = empty_ranking(f"Prioritization failed: {exc}")

    try:
        _write_prioritization(result)
    except Exception as exc:
        log.warning("Could not write prioritize.json: %s", exc, exc_info=True)

    log.debug(
        "[priority] done after %.0f ms context=%s tasks=%s quadrants=%s low_energy=%s reason=%r",
        (time.monotonic() - started) * 1000,
        result.get("context"),
        result.get("task_count"),
        result.get("quadrant_counts"),
        result.get("low_energy"),
        result.get("reason", ""),
    )

    if display:
        display_prioritized_tasks(result)

    return result


def display_prioritized_tasks(result: dict) -> None:
    log.info("\n══ ⚔ SYSTEM TASK PRIORITIZATION ══")
    for _q_key, data in result.get("quadrants", {}).items():
        if not data["tasks"]:
            continue
        log.info(f"── {data['icon']} {data['name']} ──")
        for task in data["tasks"]:
            score = float(task.get("do_now_score") or 0.0)
            log.info(f" {task['title'][:40]} (do_now={score:.4f})")
    log.info("\n")
