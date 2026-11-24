"""State check for goals: On track, Stalled or Empty, and whether to remind.

Rules (first match wins), all in whole calendar days:

    P = plan window      (goal override, else settings; default 5)
    W = progress window  (goal override, else settings; default 7)

    progress_ok = days since last completion  < W
                  (a goal that was never worked on counts from its created_at)
    planned_ok  = the goal has a pending task
                  OR days since the last task was added < P
                  (a goal with no tasks counts from its created_at)

    1. progress_ok and planned_ok         -> ON_TRACK
    2. has pending tasks, not progress_ok -> STALLED
    3. anything else                      -> EMPTY

Only COMPLETING a task resets the progress timer. Adding a task never does.
These three rules cover every combination, so no goal can fall through.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Iterable

from .models import COMPLETED, PENDING, Goal, Task
from .settings import Settings


class GoalState(str, Enum):
    ON_TRACK = "on_track"
    STALLED = "stalled"
    EMPTY = "empty"


@dataclass(frozen=True)
class GoalStatus:
    state: GoalState
    pending_count: int
    days_since_completion: int
    days_since_added: int
    should_remind: bool
    message: str


def _days_between(earlier: date, today: date) -> int:
    """Whole days from `earlier` to `today`, never negative."""
    return max(0, (today - earlier).days)


def is_snoozed(goal: Goal, today: date) -> bool:
    return goal.snooze_until is not None and today < goal.snooze_until


def evaluate_goal(
    goal: Goal, tasks: Iterable[Task], today: date, settings: Settings
) -> GoalStatus:
    """Work out one goal's state from its tasks. Tasks of other goals are ignored."""
    mine = [t for t in tasks if t.goal_id == goal.id]
    pending = [t for t in mine if t.status == PENDING]
    completions = [
        t.completed_at for t in mine if t.status == COMPLETED and t.completed_at
    ]

    anchor_done = max(completions) if completions else goal.created_at
    anchor_added = max(t.created_at for t in mine) if mine else goal.created_at

    plan_days = (
        goal.plan_window_days
        if goal.plan_window_days is not None
        else settings.plan_window_days
    )
    progress_days = (
        goal.progress_window_days
        if goal.progress_window_days is not None
        else settings.progress_window_days
    )

    days_done = _days_between(anchor_done, today)
    days_added = _days_between(anchor_added, today)

    progress_ok = days_done < progress_days
    planned_ok = bool(pending) or days_added < plan_days

    if progress_ok and planned_ok:
        state = GoalState.ON_TRACK
        message = ""
    elif pending and not progress_ok:
        state = GoalState.STALLED
        n = len(pending)
        message = (
            f"{n} task{'s' if n != 1 else ''} waiting for '{goal.text}', "
            f"nothing finished in {days_done} days"
        )
    else:
        state = GoalState.EMPTY
        message = f"Nothing planned for '{goal.text}' in {days_added} days"

    # Remind only for STALLED / EMPTY, never while snoozed, and at most once
    # per progress window so a goal cannot nag every day.
    rate_limited = (
        goal.last_reminded_at is not None
        and _days_between(goal.last_reminded_at, today) < progress_days
    )
    should_remind = (
        state is not GoalState.ON_TRACK
        and not is_snoozed(goal, today)
        and not rate_limited
    )

    return GoalStatus(
        state=state,
        pending_count=len(pending),
        days_since_completion=days_done,
        days_since_added=days_added,
        should_remind=should_remind,
        message=message,
    )


def due_reminders(
    goals: Iterable[Goal], tasks: Iterable[Task], today: date, settings: Settings
) -> list[tuple[Goal, GoalStatus]]:
    """Goals that should show a reminder right now.

    The caller shows the message and then sets goal.last_reminded_at = today
    (and saves), which is what starts the rate limit.
    """
    task_list = list(tasks)  # `tasks` may be a one-shot iterator
    out = []
    for goal in goals:
        status = evaluate_goal(goal, task_list, today, settings)
        if status.should_remind:
            out.append((goal, status))
    return out
