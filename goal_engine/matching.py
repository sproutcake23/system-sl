"""Task -> goal matching and the alignment score.

The embedding model is passed in as a plain function `embed(text) -> vector`,
so this file never imports sentence-transformers and can be tested with fake
vectors. In the real app, pass the project's existing MiniLM `encode`.

Matching (done once, when a task is created):
    s_best >= t_high          -> AUTO     (assigned)
    t_low <= s_best < t_high  -> SUGGEST  (ask the user to confirm)
    s_best <  t_low           -> NONE     (no goal)

Alignment score (feeds the importance signal):
    r         = clip((s - t_low) / (t_ref - t_low), 0, 1)
    alignment = (goal.impact / 5) * r
    manual assignment -> r = 1 (the user said the match is right)
    no goal           -> 0
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Callable, Iterable, Sequence

import numpy as np

from .models import Goal, Task
from .settings import Settings

Embedder = Callable[[str], Sequence[float]]


class MatchOutcome(str, Enum):
    AUTO = "auto"
    SUGGEST = "suggest"
    NONE = "none"


@dataclass(frozen=True)
class GoalMatch:
    outcome: MatchOutcome
    goal_id: str | None   # the assigned goal (AUTO) or the suggested goal (SUGGEST)
    score: float | None   # best cosine; None only when there are no goals


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    va = np.asarray(a, dtype=np.float64)
    vb = np.asarray(b, dtype=np.float64)
    if va.shape != vb.shape:
        raise ValueError(f"vector sizes differ: {va.shape} vs {vb.shape}")
    na, nb = np.linalg.norm(va), np.linalg.norm(vb)
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def task_text(task: Task) -> str:
    """The text that gets embedded for a task."""
    title = task.title.strip()
    desc = task.description.strip()
    return f"{title}. {desc}" if desc else title


def prepare_goal_matrix(
    goals: Iterable[Goal],
) -> tuple[list[str], np.ndarray]:
    """Stack and L2-normalize goal vectors once for repeated matching.

    Zero-norm goal vectors stay all-zero rows so their dot product is 0.0,
    matching :func:`cosine`.
    """
    goal_list = list(goals)
    if not goal_list:
        return [], np.empty((0, 0), dtype=np.float64)
    ids = [g.id for g in goal_list]
    rows = [np.asarray(g.vector, dtype=np.float64) for g in goal_list]
    dim = rows[0].shape
    if len(dim) != 1:
        raise ValueError(f"goal vector must be 1-D, got shape {dim}")
    for r in rows[1:]:
        if r.shape != dim:
            raise ValueError(f"vector sizes differ: {dim} vs {r.shape}")
    matrix = np.vstack(rows)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    safe_norms = np.where(norms == 0.0, 1.0, norms)
    normalized = np.where(norms == 0.0, 0.0, matrix / safe_norms)
    return ids, normalized


def match_vector_to_goals(
    task_vector: Sequence[float],
    goal_ids: Sequence[str],
    goal_matrix: np.ndarray,
    settings: Settings,
) -> GoalMatch:
    """Match one task vector against a pre-normalized goal matrix."""
    if not goal_ids:
        return GoalMatch(MatchOutcome.NONE, None, None)
    va = np.asarray(task_vector, dtype=np.float64)
    expected_shape = (goal_matrix.shape[1],)
    if va.shape != expected_shape:
        raise ValueError(f"vector sizes differ: {va.shape} vs {expected_shape}")
    na = float(np.linalg.norm(va))
    if na == 0.0:
        best_idx = 0
        best_score = 0.0
    else:
        scores = goal_matrix @ (va / na)
        best_idx = int(np.argmax(scores))
        best_score = float(scores[best_idx])
    best_id = goal_ids[best_idx]
    if best_score >= settings.t_high:
        return GoalMatch(MatchOutcome.AUTO, best_id, best_score)
    if best_score >= settings.t_low:
        return GoalMatch(MatchOutcome.SUGGEST, best_id, best_score)
    return GoalMatch(MatchOutcome.NONE, None, best_score)


def match_task_to_goal(
    task_vector: Sequence[float], goals: Iterable[Goal], settings: Settings
) -> GoalMatch:
    goal_list = list(goals)
    if not goal_list:
        return GoalMatch(MatchOutcome.NONE, None, None)

    best_goal, best_score = max(
        ((g, cosine(task_vector, g.vector)) for g in goal_list),
        key=lambda pair: pair[1],
    )
    if best_score >= settings.t_high:
        return GoalMatch(MatchOutcome.AUTO, best_goal.id, best_score)
    if best_score >= settings.t_low:
        return GoalMatch(MatchOutcome.SUGGEST, best_goal.id, best_score)
    return GoalMatch(MatchOutcome.NONE, None, best_score)


# --- Changing a task's goal -------------------------------------------------

def apply_match(task: Task, match: GoalMatch) -> Task:
    """Store an automatic match result on the task.

    Never overrides a decision the user already made (confirmed / manual).
    SUGGEST leaves the task unassigned until confirm_suggestion() is called.
    """
    if task.goal_source in ("confirmed", "manual"):
        return task
    task.goal_match_score = match.score
    if match.outcome is MatchOutcome.AUTO:
        task.goal_id = match.goal_id
        task.goal_source = "auto"
    else:
        task.goal_id = None
        task.goal_source = "none"
    return task


def confirm_suggestion(task: Task, match: GoalMatch) -> Task:
    """The user said yes to a suggested goal."""
    if match.outcome is not MatchOutcome.SUGGEST or match.goal_id is None:
        raise ValueError("only a SUGGEST match can be confirmed")
    task.goal_id = match.goal_id
    task.goal_match_score = match.score
    task.goal_source = "confirmed"
    return task


def set_goal_manually(task: Task, goal_id: str | None) -> Task:
    """The user picked a goal (or explicitly 'no goal') by hand."""
    task.goal_id = goal_id
    task.goal_source = "manual"
    return task


# --- Alignment ---------------------------------------------------------------

def rescaled_relevance(score: float, settings: Settings) -> float:
    """Map a raw cosine to 0..1: 0 at t_low, 1 at t_ref."""
    r = (score - settings.t_low) / (settings.t_ref - settings.t_low)
    return min(1.0, max(0.0, r))


def alignment_score(task: Task, goals: Iterable[Goal], settings: Settings) -> float:
    """How strongly a task serves its (locked) goal, from 0.0 to 1.0.

    Uses the goal's CURRENT impact, so editing impact takes effect at once.
    """
    goal = {g.id: g for g in goals}.get(task.goal_id)
    if goal is None:
        return 0.0
    if task.goal_source == "manual":
        r = 1.0
    elif task.goal_match_score is None:
        return 0.0
    else:
        r = rescaled_relevance(task.goal_match_score, settings)
    return (goal.impact / 5.0) * r


# --- Convenience wrappers ------------------------------------------------------

def make_goal(
    goal_id: str, text: str, impact: int, today: date, embed: Embedder
) -> Goal:
    """Create a goal and embed its text."""
    return Goal(
        id=goal_id,
        text=text,
        vector=[float(x) for x in embed(text)],
        impact=impact,
        created_at=today,
    )


def process_new_task(
    task: Task, goals: Iterable[Goal], embed: Embedder, settings: Settings
) -> GoalMatch:
    """Embed a new task, match it to a goal, and store the result on it.

    Returns the match so the UI can ask for confirmation when the outcome
    is SUGGEST.
    """
    task.vector = [float(x) for x in embed(task_text(task))]
    match = match_task_to_goal(task.vector, goals, settings)
    apply_match(task, match)
    return match
