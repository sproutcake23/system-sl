"""Tunable numbers for the priority engine.

Change values here (or in a settings JSON file), never inside the logic.
Every number below is an intuition placeholder until calibrated on real use.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path


@dataclass(frozen=True)
class PrioritySettings:
    # --- Urgency -------------------------------------------------------------
    urgency_tau_days: float = 2.0        # dated task: U = max(undated, 1 / (1 + days_left / tau))
    overdue_half_life_days: float = 14.0 # overdue decay constant (days) toward overdue_urgency_floor
    overdue_urgency_floor: float = 0.40  # lower asymptote for very stale overdue tasks
    undated_urgency: float = 0.10        # flat base urgency for undated tasks (no aging)
    undated_urgency_cap: float = 0.60    # stalled-boost urgency cap
    stalled_goal_boost: float = 0.40     # max boost at impact 5; scaled by goal impact / 5
    stalled_max_per_goal: int = 2        # max promoted stalled tasks per goal
    stalled_max_total: int = 3           # max promoted stalled tasks overall
    imminent_window_hours: float = 24.0  # due within this (or overdue) -> keep energy fit f = 1

    # --- Importance ----------------------------------------------------------
    baseline_importance: float = 0.19    # floor: unlinked / weakly linked tasks (below Impact-1 = 0.20)

    # --- Context weights: the share given to importance; urgency gets the rest
    growth_importance_weight: float = 0.60
    pressure_importance_weight: float = 0.35
    recovery_importance_weight: float = 0.45

    # --- Context detection ---------------------------------------------------
    pressure_min_due_soon: int = 2       # tasks due within the window (not yet overdue)
    recovery_min_overdue: int = 3        # this many overdue tasks -> RECOVERY
    recovery_min_pending: int = 5        # needs MORE than this many pending tasks ...
    recovery_idle_days: int = 3          # ... and no completions in this many days

    # --- Cognitive load vs strength ------------------------------------------
    strength_normal: float = 3.0         # fits light(1), medium(2), heavy(3)
    strength_low: float = 1.5            # low-energy toggle: only light fits fully
    fit_penalty_per_unit: float = 0.25   # score factor lost per unit of excess load
    fit_floor: float = 0.5               # a too-heavy task is never cut below this
    low_energy_hours: float = 4.0        # the toggle switches itself off after this

    # --- Quadrants -----------------------------------------------------------
    important_threshold: float = 0.40    # importance at or above -> important
    urgent_threshold: float = 0.50       # urgency at or above -> urgent

    def __post_init__(self) -> None:
        def unit(name: str, lo_open: bool = False) -> None:
            v = getattr(self, name)
            if not (0.0 < v < 1.0 if lo_open else 0.0 <= v <= 1.0):
                raise ValueError(f"{name} must be between 0 and 1, got {v}")

        if self.urgency_tau_days <= 0 or self.overdue_half_life_days <= 0:
            raise ValueError("urgency_tau_days and overdue_half_life_days must be positive")
        if self.imminent_window_hours <= 0 or self.low_energy_hours <= 0:
            raise ValueError("hour windows must be positive")
        for name in ("overdue_urgency_floor", "undated_urgency", "undated_urgency_cap",
                     "baseline_importance", "important_threshold", "urgent_threshold"):
            unit(name)
        for name in ("growth_importance_weight", "pressure_importance_weight",
                     "recovery_importance_weight"):
            unit(name, lo_open=True)
        if self.undated_urgency > self.undated_urgency_cap:
            raise ValueError("undated_urgency cannot exceed undated_urgency_cap")
        if self.stalled_goal_boost < 0:
            raise ValueError("stalled_goal_boost cannot be negative")
        if self.stalled_max_per_goal < 0 or self.stalled_max_total < 0:
            raise ValueError("stalled boost caps cannot be negative")
        if self.pressure_min_due_soon < 1 or self.recovery_min_overdue < 1:
            raise ValueError("context count thresholds must be at least 1")
        if self.recovery_min_pending < 0 or self.recovery_idle_days < 1:
            raise ValueError("recovery_min_pending >= 0 and recovery_idle_days >= 1")
        if not (0.0 < self.strength_low <= self.strength_normal):
            raise ValueError("need 0 < strength_low <= strength_normal")
        if self.fit_penalty_per_unit < 0:
            raise ValueError("fit_penalty_per_unit cannot be negative")
        if not (0.0 < self.fit_floor <= 1.0):
            raise ValueError("fit_floor must be in (0, 1]")

    @classmethod
    def load(cls, path: str | Path) -> "PrioritySettings":
        """Load from JSON. A missing file means all defaults; unknown keys are ignored."""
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
