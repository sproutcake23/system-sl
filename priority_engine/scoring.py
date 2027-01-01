"""Pure scoring functions. Nothing here reads the clock: `now` is always passed in.

    importance  I = max(alignment, baseline)            (no goal -> baseline)
    urgency     U = dated:   max(undated, 1 / (1 + days_left / tau))
                             (overdue decays toward overdue_urgency_floor)
                    undated: undated_urgency
                    stalled: max(base, min(cap, undated + impact_scaled_boost))
                             (applies to capped dated and undated tasks on STALLED goals)
    priority    P = w_I * I + w_U * U                   (weights come from the context)
    fit         f = 1 if load <= strength
                    else max(floor, 1 - penalty * (load - strength))
    do-now      DN = P * f                              (imminent tasks keep f = 1)
    quadrant    important: I >= 0.4,  urgent: U >= 0.5
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .models import PriorityTask, Quadrant
from .settings import PrioritySettings

_EPS = 1e-9   # so 0.1 + 0.4 style float noise can't flip a threshold


def _ge(value: float, threshold: float) -> bool:
    return value >= threshold - _EPS


def days_until(deadline: datetime, now: datetime) -> float:
    return (deadline - now).total_seconds() / 86400.0


def is_imminent(task: PriorityTask, now: datetime, settings: PrioritySettings) -> bool:
    """Due within the window, or already overdue."""
    if task.deadline is None:
        return False
    return task.deadline - now <= timedelta(hours=settings.imminent_window_hours)


def importance(task: PriorityTask, settings: PrioritySettings) -> float:
    """Goal alignment, floored at the baseline so unlinked tasks are never 0.

    The floor also means confirming a weak goal match can never make a task
    LESS important than leaving it unlinked.
    """
    alignment = task.alignment if task.alignment is not None else 0.0
    return min(1.0, max(alignment, settings.baseline_importance))


def stalled_impact_scale(task: PriorityTask) -> float:
    """Scale factor for the stalled-goal boost: impact / 5 (or alignment fallback)."""
    if task.goal_impact is not None:
        return task.goal_impact / 5.0
    if task.alignment is not None:
        return task.alignment
    return 1.0


def stalled_boost_applies(task: PriorityTask) -> bool:
    """True whenever the task belongs to a STALLED goal (dated or undated)."""
    return bool(task.goal_stalled)


def _base_urgency(task: PriorityTask, now: datetime, settings: PrioritySettings) -> float:
    """Raw urgency before any stalled-goal promotion."""
    if task.deadline is not None:
        days_left = days_until(task.deadline, now)
        if days_left <= 0:
            overdue_days = -days_left
            decay = 1.0 / (1.0 + overdue_days / settings.overdue_half_life_days)
            return (
                settings.overdue_urgency_floor
                + (1.0 - settings.overdue_urgency_floor) * decay
            )
        dated_u = 1.0 / (1.0 + days_left / settings.urgency_tau_days)
        return max(settings.undated_urgency, dated_u)
    return settings.undated_urgency


def urgency(
    task: PriorityTask,
    now: datetime,
    settings: PrioritySettings,
    *,
    allow_stalled_boost: bool = True,
) -> float:
    base_u = _base_urgency(task, now, settings)
    if allow_stalled_boost and stalled_boost_applies(task):
        scaled_boost = settings.stalled_goal_boost * stalled_impact_scale(task)
        boosted = min(
            settings.undated_urgency_cap, settings.undated_urgency + scaled_boost
        )
        return max(base_u, boosted)
    return base_u


def fit_factor(load: float, strength: float, settings: PrioritySettings) -> float:
    if load <= strength:
        return 1.0
    return max(settings.fit_floor, 1.0 - settings.fit_penalty_per_unit * (load - strength))


def priority(importance_value: float, urgency_value: float, importance_weight: float) -> float:
    return importance_weight * importance_value + (1.0 - importance_weight) * urgency_value


def quadrant(importance_value: float, urgency_value: float, settings: PrioritySettings) -> Quadrant:
    important = _ge(importance_value, settings.important_threshold)
    urgent = _ge(urgency_value, settings.urgent_threshold)
    if important and urgent:
        return Quadrant.Q1
    if important:
        return Quadrant.Q2
    if urgent:
        return Quadrant.Q3
    return Quadrant.Q4
