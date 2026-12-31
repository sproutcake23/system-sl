"""Goal engine: goal-linked task matching, alignment scoring and neglect reminders."""
from .matching import (
    GoalMatch,
    MatchOutcome,
    alignment_score,
    apply_match,
    confirm_suggestion,
    cosine,
    make_goal,
    match_task_to_goal,
    match_vector_to_goals,
    prepare_goal_matrix,
    process_new_task,
    rescaled_relevance,
    set_goal_manually,
    task_text,
)
from .models import COMPLETED, PENDING, Goal, Task
from .settings import MODEL_NAME, Settings
from .states import GoalState, GoalStatus, due_reminders, evaluate_goal, is_snoozed
from .storage import ModelMismatchError, load_goals, save_goals

__all__ = [
    "COMPLETED", "PENDING", "MODEL_NAME",
    "Goal", "Task", "Settings",
    "GoalState", "GoalStatus", "evaluate_goal", "due_reminders", "is_snoozed",
    "GoalMatch", "MatchOutcome", "cosine", "task_text", "match_task_to_goal",
    "prepare_goal_matrix", "match_vector_to_goals",
    "apply_match", "confirm_suggestion", "set_goal_manually",
    "rescaled_relevance", "alignment_score", "make_goal", "process_new_task",
    "ModelMismatchError", "load_goals", "save_goals",
]
