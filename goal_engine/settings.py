"""Tunable numbers for the goal engine.

Change values here (or in a settings JSON file), never inside the logic.
The cosine cutoffs are intuition placeholders until calibrated on
hand-labeled tasks.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path

MODEL_NAME = "all-MiniLM-L6-v2"


@dataclass(frozen=True)
class Settings:
    # Reminder windows, in whole calendar days. A goal can override both.
    plan_window_days: int = 5       # no task planned for a goal this long -> Empty
    progress_window_days: int = 7   # no task finished for a goal this long -> Stalled / Empty

    # Cosine cutoffs for assigning a task to a goal (placeholders).
    t_low: float = 0.35    # best cosine below this -> task gets no goal
    t_high: float = 0.50   # best cosine at or above this -> assigned automatically
    t_ref: float = 0.65    # cosine that counts as a "strong match" (rescales to 1.0)

    model_name: str = MODEL_NAME

    def __post_init__(self) -> None:
        if self.plan_window_days < 1 or self.progress_window_days < 1:
            raise ValueError("windows must be at least 1 day")
        if not (0.0 <= self.t_low < self.t_high <= 1.0):
            raise ValueError("need 0 <= t_low < t_high <= 1")
        if not (self.t_low < self.t_ref <= 1.0):
            raise ValueError("need t_low < t_ref <= 1")

    @classmethod
    def load(cls, path: str | Path) -> "Settings":
        """Load settings from JSON. A missing file means all defaults.

        Unknown keys are ignored so an old file never crashes a newer app.
        """
        p = Path(path)
        if not p.exists():
            return cls()
        data = json.loads(p.read_text(encoding="utf-8"))
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
