"""Bridge between goal_engine and priority_engine.

This is the ONLY module inside priority_engine allowed to import goal_engine.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Iterable

from goal_engine import (
    Goal,
    GoalState,
    Settings as GoalSettings,
    Task as GoalTask,
    alignment_score,
    evaluate_goal,
)


@dataclass(frozen=True)
class GoalSignal:
    alignment: float | None
    goal_stalled: bool
    goal_impact: int | None = None
    goal_id: str | None = None


def goal_signals(
    tasks: Iterable[GoalTask],
    goals: Iterable[Goal],
    today: date,
    settings: GoalSettings | None = None,
) -> dict[str, GoalSignal]:
    """Compute alignment and stalled status for each task from goal_engine."""
    settings = settings or GoalSettings()
    goal_list = list(goals)
    task_list = list(tasks)

    goals_by_id = {g.id: g for g in goal_list}
    stalled_by_id = {
        g.id: (evaluate_goal(g, task_list, today, settings).state is GoalState.STALLED)
        for g in goal_list
    }

    out: dict[str, GoalSignal] = {}
    for t in task_list:
        goal = goals_by_id.get(t.goal_id) if t.goal_id is not None else None
        if goal is None:
            out[t.id] = GoalSignal(alignment=None, goal_stalled=False)
        else:
            out[t.id] = GoalSignal(
                alignment=alignment_score(t, goal_list, settings),
                goal_stalled=stalled_by_id[goal.id],
                goal_impact=goal.impact,
                goal_id=goal.id,
            )
    return out
