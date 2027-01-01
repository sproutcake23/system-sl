"""Data types for the priority engine.

`PriorityTask` is a small, self-contained VIEW of a task: only what scoring
needs. The engine never imports goal_engine; the optional `adapters` module
fills `alignment` and `goal_stalled` from it.

Callers pass PENDING tasks only. Times are naive local datetimes; anything
timezone-aware is converted to local naive time, and a date with no time is
treated as the END of that day for deadlines.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from enum import Enum, IntEnum
from typing import Any


class CognitiveWeight(IntEnum):
    LIGHT = 1
    MEDIUM = 2
    HEAVY = 3

    @classmethod
    def parse(cls, value: Any) -> "CognitiveWeight":
        """Accept an enum, 1/2/3, or 'light'/'medium'/'heavy' (any case)."""
        if isinstance(value, bool):
            raise ValueError("cognitive_weight cannot be a bool")
        if isinstance(value, cls):
            return value
        if isinstance(value, int):
            try:
                return cls(value)
            except ValueError:
                raise ValueError("cognitive_weight must be 1, 2 or 3") from None
        if isinstance(value, str):
            try:
                return cls[value.strip().upper()]
            except KeyError:
                raise ValueError(
                    "cognitive_weight must be light, medium or heavy"
                ) from None
        raise ValueError(f"cannot read cognitive_weight from {value!r}")


class Context(str, Enum):
    GROWTH = "growth"
    PRESSURE = "pressure"
    RECOVERY = "recovery"


class Quadrant(str, Enum):
    Q1 = "Q1"   # important and urgent      - do first
    Q2 = "Q2"   # important, not urgent     - schedule
    Q3 = "Q3"   # urgent, not important     - quick / batch
    Q4 = "Q4"   # neither                   - defer


def as_datetime(value: Any, *, end_of_day: bool = False) -> datetime | None:
    """Normalize None / ISO string / date / datetime to a naive local datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        text = value.strip()
        value = date.fromisoformat(text) if len(text) == 10 else datetime.fromisoformat(text)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone().replace(tzinfo=None)
        return value
    if isinstance(value, date):
        return datetime.combine(value, time(23, 59, 59) if end_of_day else time(0, 0, 0))
    raise TypeError(f"cannot read a date/time from {value!r}")


@dataclass
class PriorityTask:
    id: str
    cognitive_weight: Any                 # CognitiveWeight, 1-3, or 'light'/'medium'/'heavy'
    created_at: Any                       # used only to break ties (older first)
    deadline: Any = None                  # optional
    alignment: float | None = None        # 0..1 from the goal engine; None = no goal
    goal_stalled: bool = False            # the task's goal is STALLED
    goal_impact: int | None = None        # 1..5 from the goal engine (scales stalled boost)
    goal_id: str | None = None            # optional goal id (caps stalled boost per goal)
    cognitive_friction: float = 0.0       # reserved for v2; always 0 in v1
    title: str = ""                       # display only, never scored

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("task id is required")
        self.cognitive_weight = CognitiveWeight.parse(self.cognitive_weight)
        created = as_datetime(self.created_at)
        if created is None:
            raise ValueError("created_at is required")
        self.created_at = created
        self.deadline = as_datetime(self.deadline, end_of_day=True)
        if self.alignment is not None and not 0.0 <= self.alignment <= 1.0:
            raise ValueError("alignment must be between 0 and 1 (or None)")
        if self.goal_impact is not None and (
            isinstance(self.goal_impact, bool)
            or not isinstance(self.goal_impact, int)
            or not 1 <= self.goal_impact <= 5
        ):
            raise ValueError("goal_impact must be an integer from 1 to 5 (or None)")
        if self.cognitive_friction < 0:
            raise ValueError("cognitive_friction cannot be negative")

    @property
    def load(self) -> float:
        """Effective Load = Cognitive Weight x (1 + Cognitive Friction)."""
        return float(self.cognitive_weight) * (1.0 + self.cognitive_friction)


@dataclass(frozen=True)
class ScoredTask:
    task_id: str
    title: str
    rank: int                  # 1 = do first
    importance: float          # I
    urgency: float             # U
    priority: float            # P: importance + urgency, weighted by context
    do_now_score: float        # DN: P adjusted for energy fit
    quadrant: Quadrant
    imminent: bool             # due within the window or overdue (deadline tier)
    fits_now: bool             # load <= current strength
    load: float
    stalled_boost_applied: bool   # surfaced because its goal is STALLED


@dataclass(frozen=True)
class RankingResult:
    context: Context
    importance_weight: float
    urgency_weight: float
    low_energy: bool
    tasks: list[ScoredTask]
