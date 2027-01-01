"""Context modes: PRESSURE, RECOVERY, GROWTH.

A context only changes the two weights (importance vs urgency). It never
multiplies the signals themselves, so scores stay inside 0..1 and nothing is
adjusted twice.

Rules, checked in this order:
    PRESSURE  at least `pressure_min_due_soon` tasks due within the window
              (or `due_soon + active_overdue >= pressure_min_due_soon` when
              overdue count is below `recovery_min_overdue`)
    RECOVERY  at least `recovery_min_overdue` overdue tasks,
              OR more than `recovery_min_pending` pending tasks with no
              completions in the last `recovery_idle_days` days
    GROWTH    everything else
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable

from .models import Context, PriorityTask, as_datetime
from .settings import PrioritySettings


def importance_weight(context: Context, settings: PrioritySettings) -> float:
    return {
        Context.GROWTH: settings.growth_importance_weight,
        Context.PRESSURE: settings.pressure_importance_weight,
        Context.RECOVERY: settings.recovery_importance_weight,
    }[context]


def detect_context(
    tasks: Iterable[PriorityTask],
    now: datetime,
    settings: PrioritySettings,
    recent_completions: int | None = None,
) -> Context:
    """`recent_completions` = tasks finished in the last `recovery_idle_days` days
    (see recent_completion_count). None means unknown, and then the idle-backlog
    rule is simply skipped.
    """
    task_list = list(tasks)
    window = timedelta(hours=settings.imminent_window_hours)
    overdue = active_overdue = due_soon = 0
    for t in task_list:
        if t.deadline is None:
            continue
        delta = t.deadline - now
        if delta < timedelta(0):
            overdue += 1
            overdue_days = -delta.total_seconds() / 86400.0
            decay = 1.0 / (1.0 + overdue_days / settings.overdue_half_life_days)
            overdue_u = (
                settings.overdue_urgency_floor
                + (1.0 - settings.overdue_urgency_floor) * decay
            )
            if overdue_u >= settings.urgent_threshold:
                active_overdue += 1
        elif delta <= window:
            due_soon += 1

    if due_soon >= settings.pressure_min_due_soon:
        return Context.PRESSURE
    if overdue >= settings.recovery_min_overdue:
        return Context.RECOVERY
    if due_soon + active_overdue >= settings.pressure_min_due_soon:
        return Context.PRESSURE
    if (
        recent_completions is not None
        and recent_completions == 0
        and len(task_list) > settings.recovery_min_pending
    ):
        return Context.RECOVERY
    return Context.GROWTH


def recent_completion_count(
    completed_at: Iterable[date | datetime | str | None],
    now: datetime,
    settings: PrioritySettings,
) -> int:
    """How many completions fall in the last `recovery_idle_days` calendar days.

    Counts today and the days before it, so with 3 days: today, yesterday and
    the day before. Dates may be date-only (the app stores YYYY-MM-DD).
    """
    today = now.date()
    count = 0
    for value in completed_at:
        dt = as_datetime(value)
        if dt is None:
            continue
        age = (today - dt.date()).days
        if 0 <= age < settings.recovery_idle_days:
            count += 1
    return count
