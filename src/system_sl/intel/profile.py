"""Persona and active-task signals for Daily Intel.

Both sources are optional. Nothing here raises for missing, corrupt, empty or
incomplete data: the recommendation engine is told whether a signal is usable
and adapts its weights accordingly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

from system_sl.intel.topics import TOPIC_KEYWORDS, classify, terms, tokenize
from system_sl.utils.paths import get_tasks_file_path

EXPIRED_TASK_GRACE_DAYS = 30

# Generic English words that carry little topical signal. A persona answer like
# "I want to build better habits and learn to work with people" should not make
# "Meta lays off people to build better tools" look like a personal match.
PERSONA_STOPWORDS = frozenset({
    "build", "builds", "building", "built",
    "better", "best", "good", "great", "bad", "worst",
    "people", "person", "persons",
    "habit", "habits",
    "work", "works", "working", "worker",
    "learn", "learns", "learning", "learned",
    "way", "ways", "method", "methods",
    "system", "systems",
    "tool", "tools", "tooling",
    "help", "helps", "helping", "helped",
    "make", "makes", "making", "made",
    "use", "uses", "using", "used",
    "want", "wants", "wanted", "need", "needs",
    "like", "likes", "liked",
    "know", "knows", "knowing", "knew",
    "think", "thinks", "thinking", "thought",
    "feel", "feels", "feeling", "felt",
    "see", "sees", "seeing", "saw",
    "get", "gets", "getting", "got",
    "go", "goes", "going", "went",
    "come", "comes", "coming", "came",
    "look", "looks", "looking", "looked",
    "try", "tries", "trying", "tried",
    "start", "starts", "starting", "started",
    "stop", "stops", "stopping", "stopped",
    "keep", "keeps", "keeping", "kept",
    "let", "lets", "letting",
    "run", "runs", "running", "ran",
    "set", "sets", "setting",
    "put", "puts", "putting",
    "take", "takes", "taking", "took",
    "give", "gives", "giving", "gave",
    "say", "says", "saying", "said",
    "tell", "tells", "telling", "told",
    "ask", "asks", "asking", "asked",
    "show", "shows", "showing", "showed",
    "find", "finds", "finding", "found",
    "become", "becomes", "becoming", "became",
    "leave", "leaves", "leaving", "left",
    "call", "calls", "calling", "called",
    "seem", "seems", "seeming", "seemed",
    "turn", "turns", "turning", "turned",
    "play", "plays", "playing", "played",
    "move", "moves", "moving", "moved",
    "live", "lives", "living", "lived",
    "believe", "believes", "believing", "believed",
    "hold", "holds", "holding", "held",
    "bring", "brings", "bringing", "brought",
    "happen", "happens", "happening", "happened",
    "write", "writes", "writing", "wrote",
    "sit", "sits", "sitting", "sat",
    "stand", "stands", "standing", "stood",
    "lose", "loses", "losing", "lost",
    "send", "sends", "sending", "sent",
    "meet", "meets", "meeting", "met",
    "read", "reads", "reading",
    "pay", "pays", "paying", "paid",
    "cost", "costs", "costing",
    "grow", "grows", "growing", "grew",
    "fall", "falls", "falling", "fell",
    "raise", "raises", "raising", "raised",
    "meet", "meets", "meeting", "met",
})


@dataclass
class TaskSignal:
    """Active quests and their weighted terms."""

    available: bool = False
    tasks: list[dict] = field(default_factory=list)
    keywords: dict[str, float] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    error: str | None = None


def _read_json(path: Path | str | None, default):
    if not path:
        return default
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            text = handle.read().strip()
        if not text:
            return default
        return json.loads(text)
    except (OSError, ValueError, TypeError):
        return default


def _add_terms(profile: dict[str, float], text: str, weight: float) -> None:
    for term in terms(text):
        words = term.split()
        if term in PERSONA_STOPWORDS or all(
            word in PERSONA_STOPWORDS for word in words
        ):
            # A bigram made only of generic words ("build better", "work
            # people") carries no more signal than its parts.
            continue
        old = profile.get(term, 0.0)
        profile[term] = max(old, weight) if " " in term else old + weight


def _topic_matches(text: str) -> set[str]:
    normalized = " ".join(tokenize(text))
    token_set = set(tokenize(text))
    found: set[str] = set()
    for topic, keywords in TOPIC_KEYWORDS.items():
        for keyword in keywords:
            if " " in keyword:
                if keyword in normalized:
                    found.add(topic)
                    break
            elif keyword in token_set:
                found.add(topic)
                break
    return found


def add_profile_text(
    keywords: dict[str, float], topics: set[str], text: str, weight: float
) -> None:
    """Add one goal/task text to a lexical keyword and topic profile."""
    _add_terms(keywords, text, weight)
    topics.update(_topic_matches(text))


def _parse_deadline(value: object) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return None


def load_task_signal(
    tasks_path: str | Path | None = None,
    completed_path: str | Path | None = None,
    *,
    today: date | None = None,
) -> TaskSignal:
    """Load active quests from ``tasks.json``.

    ``tasks.json`` is authoritative: completing a quest removes it from that
    file. A title that appears in completed history must not hide a later
    active quest with the same name, so ``completed_path`` is accepted only for
    backward compatibility and is not consulted.
    """
    task_file = Path(tasks_path) if tasks_path else Path(get_tasks_file_path("tasks.json"))
    data = _read_json(task_file, [])
    today = today or date.today()

    raw_tasks: list[dict] = []
    if isinstance(data, list):
        raw_tasks = [item for item in data if isinstance(item, dict)]
    elif isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                raw_tasks.extend(item for item in value if isinstance(item, dict))

    tasks: list[dict] = []
    keywords: dict[str, float] = {}
    labels: list[str] = []

    for task in raw_tasks:
        status = str(task.get("status") or "pending").lower()
        if status in {"completed", "done", "archived", "deleted"}:
            continue
        title = task.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        title = " ".join(title.split())

        deadline = _parse_deadline(task.get("deadline"))
        if deadline and (today - deadline).days > EXPIRED_TASK_GRACE_DAYS:
            continue

        # Overdue quests still matter, but less than work that can still be
        # completed.
        weight = 0.6 if deadline and deadline < today else 1.0
        category = task.get("category")
        terms_text = title
        if isinstance(category, str) and category.strip() and category.casefold() != "none":
            terms_text = f"{title} {category}"

        _add_terms(keywords, title, weight)
        if isinstance(category, str) and category.strip() and category.casefold() != "none":
            _add_terms(keywords, category, weight * 0.5)

        tasks.append(
            {
                "id": str(task.get("id") or ""),
                "title": title,
                "category": category if isinstance(category, str) else "",
                "deadline": deadline.isoformat() if deadline else None,
                "overdue": bool(deadline and deadline < today),
                "weight": weight,
                "goal_id": str(task.get("goal_id") or ""),
                "terms": terms(terms_text),
            }
        )
        labels.append(title)

    return TaskSignal(
        available=bool(tasks),
        tasks=tasks,
        keywords=keywords,
        labels=labels[:8],
    )


def profile_context(goals, tasks: TaskSignal, preferred_topics: Iterable[str] = ()) -> str:
    """Build a short, human-readable context block for LLM summaries.

    ``goals`` is a :class:`system_sl.intel.semantics.GoalSignal`-like object
    carrying the active goals and their lexical topics.
    """
    parts: list[str] = []
    goal_labels: list[str] = []
    goal_topics: set[str] = set()
    if goals is not None and getattr(goals, "has_goals", False):
        goal_labels = [
            str(item.text) for item in getattr(goals, "goals", []) if getattr(item, "text", "")
        ]
        goal_topics = set(getattr(goals, "topics", set()) or set())
    if goal_labels:
        parts.append("Active goals: " + "; ".join(goal_labels[:5]))
    if goal_topics:
        parts.append("Goal topics: " + ", ".join(sorted(goal_topics)[:8]))
    if tasks.available:
        parts.append("Active quests: " + "; ".join(tasks.labels[:5]))
    topics = [topic for topic in preferred_topics if topic]
    if topics:
        parts.append("Selected topics: " + ", ".join(sorted(set(topics))[:8]))
    return "\n".join(parts)


def matched_task(tasks: TaskSignal, article_terms: set[str]) -> str | None:
    """Return the active quest that overlaps most with an article, if any."""
    best_title = None
    best_overlap = 0
    for task in tasks.tasks:
        overlap = len(article_terms & task.get("terms", set()))
        if overlap > best_overlap:
            best_overlap = overlap
            best_title = task.get("title")
    return best_title if best_overlap >= 1 else None
