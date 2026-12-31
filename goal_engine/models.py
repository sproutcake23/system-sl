"""Data fields for Persona Goals and Tasks.

Dates are whole calendar days (datetime.date) because the app already stores
completion dates as YYYY-MM-DD.

Deliberately NOT stored on a goal: last_completed_at / last_added_at.
They are computed from the tasks (see states.py), so there is one source of
truth and the numbers can never drift out of sync.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

PENDING = "pending"
COMPLETED = "completed"
TASK_STATUSES = (PENDING, COMPLETED)

# How a task got its goal:
#   auto      - matched above T_high
#   confirmed - suggested (between T_low and T_high) and the user said yes
#   manual    - the user chose it (or chose "no goal") by hand
#   none      - no goal assigned
GOAL_SOURCES = ("auto", "confirmed", "manual", "none")


def to_date(value: Any) -> date | None:
    """Convert None / '' / date / datetime / ISO string to a date."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def date_to_str(value: date | None) -> str | None:
    return value.isoformat() if value else None


@dataclass
class Goal:
    id: str
    text: str                      # ONE goal per item, e.g. "Learn Docker"
    vector: list[float]            # normalized embedding of `text`
    impact: int                    # 1-5, set by the user, never decays
    created_at: date
    plan_window_days: int | None = None       # None -> use Settings default
    progress_window_days: int | None = None   # None -> use Settings default
    snooze_until: date | None = None
    last_reminded_at: date | None = None
    # Free-form multi-line notepad. Deliberately not part of ``vector``:
    # the embedding stays the goal text so notes never skew matching.
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("goal id is required")
        if not self.text.strip():
            raise ValueError("goal text is required")
        if not isinstance(self.impact, int) or not 1 <= self.impact <= 5:
            raise ValueError("impact must be an integer from 1 to 5")
        self.created_at = to_date(self.created_at)
        self.snooze_until = to_date(self.snooze_until)
        self.last_reminded_at = to_date(self.last_reminded_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "vector": list(self.vector),
            "impact": self.impact,
            "created_at": date_to_str(self.created_at),
            "plan_window_days": self.plan_window_days,
            "progress_window_days": self.progress_window_days,
            "snooze_until": date_to_str(self.snooze_until),
            "last_reminded_at": date_to_str(self.last_reminded_at),
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Goal":
        return cls(
            id=d["id"],
            text=d["text"],
            vector=list(d["vector"]),
            impact=int(d["impact"]),
            created_at=d["created_at"],
            plan_window_days=d.get("plan_window_days"),
            progress_window_days=d.get("progress_window_days"),
            snooze_until=d.get("snooze_until"),
            last_reminded_at=d.get("last_reminded_at"),
            notes=str(d.get("notes") or ""),
        )


@dataclass
class Task:
    id: str
    title: str
    created_at: date
    description: str = ""
    status: str = PENDING
    completed_at: date | None = None
    vector: list[float] | None = None        # saved so matching can be re-run without re-encoding
    goal_id: str | None = None
    goal_match_score: float | None = None    # cosine at assignment time (debugging / calibration)
    goal_source: str = "none"

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("task id is required")
        if self.status not in TASK_STATUSES:
            raise ValueError(f"status must be one of {TASK_STATUSES}")
        if self.goal_source not in GOAL_SOURCES:
            raise ValueError(f"goal_source must be one of {GOAL_SOURCES}")
        self.created_at = to_date(self.created_at)
        self.completed_at = to_date(self.completed_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "created_at": date_to_str(self.created_at),
            "status": self.status,
            "completed_at": date_to_str(self.completed_at),
            "vector": list(self.vector) if self.vector is not None else None,
            "goal_id": self.goal_id,
            "goal_match_score": self.goal_match_score,
            "goal_source": self.goal_source,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Task":
        vector = d.get("vector")
        return cls(
            id=d["id"],
            title=d["title"],
            created_at=d["created_at"],
            description=d.get("description", ""),
            status=d.get("status", PENDING),
            completed_at=d.get("completed_at"),
            vector=list(vector) if vector is not None else None,
            goal_id=d.get("goal_id"),
            goal_match_score=d.get("goal_match_score"),
            goal_source=d.get("goal_source", "none"),
        )
