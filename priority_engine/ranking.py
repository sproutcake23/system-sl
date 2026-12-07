"""The one function the app calls: rank_tasks().

Flow for every call:
    1. detect the context (PRESSURE / RECOVERY / GROWTH) -> importance/urgency weights
    2. decide today's strength: normal, or low while the 4-hour toggle is active
    3. score each task: I, U, P, fit factor, DN, quadrant
    4. order: deadline tier first (due within the window or overdue), then the rest;
       inside each group by do-now score, then earlier deadline, then older task

Quadrants use only I and U, so they never change with energy or context.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterable

from .context import detect_context, importance_weight
from .models import PriorityTask, RankingResult, ScoredTask, as_datetime
from .scoring import (
    fit_factor,
    importance,
    is_imminent,
    priority,
    quadrant,
    stalled_boost_applies,
    urgency,
)
from .settings import PrioritySettings


def low_energy_active(
    since: datetime | None, now: datetime, settings: PrioritySettings
) -> bool:
    """True from the moment the toggle was switched on until it auto-expires."""
    if since is None:
        return False
    age = now - since
    return timedelta(0) <= age < timedelta(hours=settings.low_energy_hours)


def rank_tasks(
    tasks: Iterable[PriorityTask],
    now: datetime,
    settings: PrioritySettings | None = None,
    *,
    low_energy_since: datetime | None = None,
    recent_completions: int | None = None,
) -> RankingResult:
    """Score and order PENDING tasks. See the module docstring for the flow."""
    settings = settings or PrioritySettings()
    now = as_datetime(now)
    since = as_datetime(low_energy_since)
    task_list = list(tasks)

    ids = [t.id for t in task_list]
    if len(ids) != len(set(ids)):
        raise ValueError("task ids must be unique")

    context = detect_context(task_list, now, settings, recent_completions)
    w_i = importance_weight(context, settings)
    low_energy = low_energy_active(since, now, settings)
    strength = settings.strength_low if low_energy else settings.strength_normal

    scored: list[tuple[tuple, dict]] = []
    for t in task_list:
        i = importance(t, settings)
        u = urgency(t, now, settings)
        p = priority(i, u, w_i)
        imminent = is_imminent(t, now, settings)
        fits = t.load <= strength
        # A deadline is never hidden because you are tired: imminent tasks keep f = 1.
        f = 1.0 if imminent else fit_factor(t.load, strength, settings)
        dn = p * f
        sort_key = (
            0 if imminent else 1,
            -round(dn, 9),
            t.deadline if t.deadline is not None else datetime.max,
            t.created_at,
            t.id,
        )
        scored.append((sort_key, dict(
            task_id=t.id, title=t.title, importance=i, urgency=u, priority=p,
            do_now_score=dn, quadrant=quadrant(i, u, settings), imminent=imminent,
            fits_now=fits, load=t.load, stalled_boost_applied=stalled_boost_applies(t),
        )))

    scored.sort(key=lambda pair: pair[0])
    ordered = [ScoredTask(rank=n, **fields) for n, (_, fields) in enumerate(scored, start=1)]
    return RankingResult(
        context=context,
        importance_weight=w_i,
        urgency_weight=1.0 - w_i,
        low_energy=low_energy,
        tasks=ordered,
    )
