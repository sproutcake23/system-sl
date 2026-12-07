"""Priority engine: importance + urgency + energy fit -> one ranked list.

Standalone: nothing here imports goal_engine. To feed it goal data, import
`priority_engine.adapters` explicitly.
"""
from .context import detect_context, importance_weight, recent_completion_count
from .models import (
    CognitiveWeight,
    Context,
    PriorityTask,
    Quadrant,
    RankingResult,
    ScoredTask,
    as_datetime,
)
from .ranking import low_energy_active, rank_tasks
from .scoring import (
    fit_factor,
    importance,
    is_imminent,
    priority,
    quadrant,
    urgency,
)
from .settings import PrioritySettings

__all__ = [
    "CognitiveWeight", "Context", "Quadrant", "PriorityTask", "ScoredTask",
    "RankingResult", "PrioritySettings", "as_datetime",
    "rank_tasks", "low_energy_active",
    "detect_context", "importance_weight", "recent_completion_count",
    "importance", "urgency", "priority", "fit_factor", "quadrant", "is_imminent",
]
