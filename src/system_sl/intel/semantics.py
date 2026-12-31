"""Semantic (embedding-based) scoring for Daily Intel.

Daily Intel matches article words and embeddings against the active goals and
quests from the atomic goal system. This module sits on top of the shared
``all-MiniLM-L6-v2`` model that the goal engine already uses:

* every active goal/task is represented by its stored vector (or embedded on
  demand when a vector is missing);
* each article is embedded once and compared with every goal/task by cosine
  similarity -> the strongest match is the article's goal fit;
* the article's similarity to fixed technical / non-technical anchor phrases
  gives a Technical score, independent of the goal signal.

Everything degrades gracefully: if embeddings cannot be loaded (no model,
missing optional dependency) a small lexical fallback still classifies the
article so a briefing never crashes. The functions accept an injectable
``embed_fn`` so tests run without loading the real model.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

EmbedFn = Callable[[str], Iterable[float]]

# Cosine thresholds calibrated for all-MiniLM-L6-v2 on title+description.
GOAL_ALIGN_THRESHOLD = 0.38
LEXICAL_ALIGN_THRESHOLD = 0.14
TECHNICAL_THRESHOLD = 50.0

ALIGNED = "aligned"
EXPLORING = "exploring"
TECHNICAL = "technical"
NON_TECHNICAL = "nontechnical"

BLOCKS = (
    "aligned_technical",
    "aligned_nontechnical",
    "exploring_technical",
    "exploring_nontechnical",
)
BLOCK_LABELS = {
    "aligned_technical": "Aligned · Technical",
    "aligned_nontechnical": "Aligned · Non-technical",
    "exploring_technical": "Exploring · Technical",
    "exploring_nontechnical": "Exploring · Non-technical",
}
OPPOSITE_BLOCK = {
    "aligned_technical": "exploring_nontechnical",
    "aligned_nontechnical": "exploring_technical",
    "exploring_technical": "aligned_nontechnical",
    "exploring_nontechnical": "aligned_technical",
}
BLOCK_FLOOR = -5.0
BLOCK_CEILING = 5.0

TECH_ANCHORS = (
    "software engineering, programming, compilers, operating systems and distributed systems",
    "machine learning, deep learning, natural language processing and AI research",
    "cybersecurity, vulnerabilities, cryptography and privacy engineering",
    "computer hardware, chip design, GPUs, semiconductors and networking",
    "mathematics, algorithms, data structures and theoretical computer science",
    "developer tools, open source libraries, APIs and cloud infrastructure",
)
NONTECH_ANCHORS = (
    "business, startups, venture capital, markets, finance and corporate earnings",
    "politics, public policy, regulation, law and government",
    "culture, entertainment, media, art and lifestyle",
    "personal health, fitness, relationships and daily habits",
    "sports, travel, food and general world news",
)

_STOPWORDS = frozenset(
    "the a an and or of to in on for with from by at as is are was were be been "
    "this that these those it its you your we our they their he she his her "
    "what which who whom how why when where will would can could should not no "
    "about into over after before than then them there here more most some any".split()
)

_TECH_WORDS = frozenset(
    "ai ml llm api sdk cpu gpu kernel compiler database server cloud kubernetes "
    "docker rust python javascript typescript code software hardware algorithm "
    "neural model training inference transformer security vulnerability "
    "cryptography network protocol linux git framework backend frontend".split()
)
_NONTECH_WORDS = frozenset(
    "celebrity actor film movie music album fashion recipe travel tourism sport "
    "match game show festival lifestyle relationship wedding diet horoscope "
    "royal election minister parliament court crime police".split()
)


@dataclass
class GoalItem:
    text: str
    vector: list[float] = field(default_factory=list)
    weight: float = 1.0
    kind: str = "goal"  # "goal" | "task"
    identifier: str = ""


@dataclass
class GoalSignal:
    """Active goals and work used for semantic alignment.

    ``keywords`` and ``topics`` are a lightweight lexical profile derived from
    goal texts (weighted by impact), used for explanations and as a fallback
    when embeddings are unavailable.
    """

    available: bool = False
    goals: list[GoalItem] = field(default_factory=list)
    tasks: list[GoalItem] = field(default_factory=list)
    error: str | None = None
    keywords: dict[str, float] = field(default_factory=dict)
    topics: set[str] = field(default_factory=set)
    text: str = ""

    @property
    def items(self) -> list[GoalItem]:
        return [*self.goals, *self.tasks]

    def labels(self) -> list[str]:
        return [item.text for item in self.items if item.text]

    def goal_labels(self) -> list[str]:
        return [item.text for item in self.goals if item.text]

    @property
    def has_goals(self) -> bool:
        return bool(self.goals)


# ---------------------------------------------------------------------------
# Embedding helpers with a small in-process cache
# ---------------------------------------------------------------------------

_CACHE: dict[str, list[float]] = {}
_CACHE_ORDER: list[str] = []
_CACHE_LIMIT = 4000
_CACHE_LOCK = threading.Lock()
_ANCHOR_CACHE: dict[tuple[int, str], tuple[list[float], list[float]]] = {}


def _normalized_text(text: object) -> str:
    return " ".join(str(text or "").split())


def _cache_key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def _embed(text: str, embed_fn: EmbedFn | None = None) -> Optional[list[float]]:
    text = _normalized_text(text)
    if not text:
        return None
    key = _cache_key(text)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            return cached
    try:
        if embed_fn is None:
            from system_sl.core.vector_converter import embed as default_embed

            raw = default_embed(text)
        else:
            raw = embed_fn(text)
        vector = [float(value) for value in raw]
    except Exception:
        return None
    if not vector:
        return None
    with _CACHE_LOCK:
        _CACHE[key] = vector
        _CACHE_ORDER.append(key)
        if len(_CACHE_ORDER) > _CACHE_LIMIT:
            old = _CACHE_ORDER.pop(0)
            _CACHE.pop(old, None)
    return vector


def cosine(left: Iterable[float], right: Iterable[float]) -> float:
    a = list(left)
    b = list(right)
    if not a or not b:
        return 0.0
    size = min(len(a), len(b))
    if size == 0:
        return 0.0
    dot = sum(a[i] * b[i] for i in range(size))
    na = math.sqrt(sum(a[i] * a[i] for i in range(size)))
    nb = math.sqrt(sum(b[i] * b[i] for i in range(size)))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def _mean_vector(vectors: list[list[float]]) -> list[float]:
    if not vectors:
        return []
    size = min(len(item) for item in vectors)
    if size == 0:
        return []
    return [sum(item[i] for item in vectors) / len(vectors) for i in range(size)]


def _anchor_vectors(embed_fn: EmbedFn | None) -> tuple[list[float], list[float]]:
    key = (id(embed_fn), getattr(embed_fn, "__name__", "default"))
    cached = _ANCHOR_CACHE.get(key)
    if cached is not None:
        return cached
    tech = [_embed(text, embed_fn) for text in TECH_ANCHORS]
    nontech = [_embed(text, embed_fn) for text in NONTECH_ANCHORS]
    tech_vecs = [vec for vec in tech if vec]
    nontech_vecs = [vec for vec in nontech if vec]
    result = (_mean_vector(tech_vecs), _mean_vector(nontech_vecs))
    _ANCHOR_CACHE[key] = result
    return result


# ---------------------------------------------------------------------------
# Signal loading
# ---------------------------------------------------------------------------


def _read_json(path: Path | None) -> object:
    if path is None:
        return None
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None


def _vector(value: object) -> list[float]:
    if not isinstance(value, list) or not value:
        return []
    try:
        return [float(item) for item in value]
    except (TypeError, ValueError):
        return []


def _goal_entries(raw: object) -> list[dict]:
    if isinstance(raw, dict):
        goals = raw.get("goals")
        if isinstance(goals, list):
            return [item for item in goals if isinstance(item, dict)]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _load_goals_file(path: Path | None) -> tuple[list[dict], str | None]:
    """Read goals.json tolerantly, respecting the stored embedding model.

    Vectors are only used when the file records the same embedding model the
    app uses. Older/mismatched files still contribute goal texts so the
    lexical fallback keeps working, and the mismatch is surfaced as ``error``.
    """
    if path is None or not path.exists():
        return [], None
    raw = _read_json(path)
    if raw is None:
        return [], "unreadable"
    if not isinstance(raw, (dict, list)):
        return [], "unreadable"
    entries = _goal_entries(raw)
    error = None
    model = raw.get("model_name") if isinstance(raw, dict) else None
    if model is not None:
        try:
            from goal_engine import MODEL_NAME

            expected = MODEL_NAME
        except Exception:
            expected = None
        if expected and str(model) != str(expected):
            entries = [{**entry, "vector": []} for entry in entries]
            error = "model_mismatch"
    return entries, error


def load_goal_signal(
    *,
    goals_path: str | Path | None = None,
    tasks_path: str | Path | None = None,
    tasks: object = None,
) -> GoalSignal:
    """Load active goals and quests with their vectors.

    Goals come from ``goals.json`` (the atomic goal system). ``tasks`` may be
    a :class:`TaskSignal` from ``profile`` or a list of task dicts; vectors are
    taken from the stored data. Missing vectors simply trigger the lexical
    fallback for that item.
    """
    goals: list[GoalItem] = []
    keywords: dict[str, float] = {}
    topics: set[str] = set()
    goal_texts: list[str] = []
    raw_goals, error = _load_goals_file(Path(goals_path) if goals_path else None)

    from system_sl.intel.profile import add_profile_text

    for entry in raw_goals:
        text = _normalized_text(entry.get("text") or entry.get("title"))
        if not text:
            continue
        status = str(entry.get("status") or "active").lower()
        if status in {"completed", "done", "archived", "deleted"}:
            continue
        try:
            impact = float(entry.get("impact") or 3)
        except (TypeError, ValueError):
            impact = 3.0
        goals.append(
            GoalItem(
                text=text,
                vector=_vector(entry.get("vector")),
                weight=max(0.5, min(1.5, impact / 3.0)),
                kind="goal",
                identifier=str(entry.get("id") or ""),
            )
        )
        goal_texts.append(text)
        # Impact (1-5) weights lexical matches; _keyword_component caps each
        # term's contribution so a single long goal cannot dominate.
        add_profile_text(keywords, topics, text, max(1.0, min(5.0, impact)))

    task_entries: list[dict] = []
    if tasks is not None:
        if isinstance(tasks, (list, tuple)):
            task_entries = [item for item in tasks if isinstance(item, dict)]
        else:
            raw_tasks = getattr(tasks, "tasks", None)
            if isinstance(raw_tasks, list):
                task_entries = [item for item in raw_tasks if isinstance(item, dict)]
    elif tasks_path:
        from system_sl.intel.profile import load_task_signal

        task_entries = load_task_signal(tasks_path).tasks

    # Pull vectors (and goal links) from tasks.json when a task signal was
    # passed without them.
    stored_tasks = _read_json(Path(tasks_path) if tasks_path else None)
    stored_by_id: dict[str, dict] = {}
    stored_by_title: dict[str, dict] = {}
    if isinstance(stored_tasks, dict):
        stored_tasks = stored_tasks.get("tasks") or []
    if isinstance(stored_tasks, list):
        for item in stored_tasks:
            if not isinstance(item, dict):
                continue
            if item.get("id"):
                stored_by_id[str(item.get("id"))] = item
            if item.get("title"):
                stored_by_title[_normalized_text(item.get("title")).lower()] = item

    task_items: list[GoalItem] = []
    for entry in task_entries:
        title = _normalized_text(entry.get("title") or entry.get("text"))
        if not title:
            continue
        status = str(entry.get("status") or "pending").lower()
        if status in {"completed", "done", "archived", "deleted"}:
            continue
        stored = stored_by_id.get(str(entry.get("id") or "")) or stored_by_title.get(
            title.lower()
        ) or {}
        vector = _vector(entry.get("vector")) or _vector(stored.get("vector"))
        task_items.append(
            GoalItem(
                text=title,
                vector=vector,
                weight=float(entry.get("weight") or 1.0),
                kind="task",
                identifier=str(entry.get("id") or stored.get("id") or ""),
            )
        )

    available = bool(goals or task_items)
    return GoalSignal(
        available=available,
        goals=goals,
        tasks=task_items,
        error=error,
        keywords=keywords,
        topics=topics,
        text=" ".join(goal_texts),
    )


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#.-]*")


def _tokens(text: str) -> set[str]:
    words = {word.strip(".-") for word in _WORD_RE.findall(str(text or "").lower())}
    return {word for word in words if len(word) >= 3 and word not in _STOPWORDS}


def _lexical_fit(article_tokens: set[str], item_text: str) -> float:
    goal_tokens = _tokens(item_text)
    if not article_tokens or not goal_tokens:
        return 0.0
    overlap = article_tokens & goal_tokens
    if not overlap:
        return 0.0
    return len(overlap) / math.sqrt(len(article_tokens) * len(goal_tokens))


def _fallback_technical(text: str) -> tuple[float, bool]:
    tokens = _tokens(text)
    if not tokens:
        return 50.0, False
    tech = len(tokens & _TECH_WORDS)
    nontech = len(tokens & _NONTECH_WORDS)
    total = tech + nontech
    if total == 0:
        return 50.0, False
    score = 100.0 * tech / total
    return round(score, 1), score >= TECHNICAL_THRESHOLD


def technical_profile(
    text: str, embed_fn: EmbedFn | None = None, *, lexical_only: bool = False
) -> tuple[float, bool]:
    """Return ``(score 0-100, is_technical)`` for an article or page."""
    vector = None if lexical_only else _embed(text, embed_fn)
    if vector is not None:
        tech_vec, nontech_vec = _anchor_vectors(embed_fn)
        if tech_vec and nontech_vec:
            diff = cosine(vector, tech_vec) - cosine(vector, nontech_vec)
            score = max(0.0, min(100.0, 50.0 + diff * 220.0))
            if abs(diff) > 0.002:
                return round(score, 1), score >= TECHNICAL_THRESHOLD
    score, is_technical = _fallback_technical(text)
    return score, is_technical


def block_for(alignment: str, is_technical: bool) -> str:
    axis = TECHNICAL if is_technical else NON_TECHNICAL
    prefix = ALIGNED if alignment == ALIGNED else EXPLORING
    return f"{prefix}_{axis}"


def classify_article(
    article: dict,
    signal: GoalSignal | None,
    *,
    embed_fn: EmbedFn | None = None,
    lexical_only: bool = False,
) -> dict:
    """Classify one article against goals/work and technicality.

    Returns a plain dict (stored on the scoring result and the briefing entry):
    ``goal_fit`` (0-100), ``matched_goal``, ``matched_kind``, ``alignment``,
    ``technical_score``, ``is_technical``, ``block`` and ``block_label``.
    """
    title = str(article.get("title") or "")
    description = str(article.get("description") or "")
    category = str(article.get("category") or "")
    text = _normalized_text(f"{title}. {description}. {category}")

    items = signal.items if signal is not None else []
    goal_fit = 0.0
    matched_text = ""
    matched_kind = ""
    alignment = EXPLORING
    method = "lexical"
    article_vector = _embed(text, embed_fn) if items and not lexical_only else None

    if items:
        tokens = _tokens(text)
        best = 0.0
        if article_vector is not None:
            method = "embedding"
            for item in items:
                if not item.vector:
                    item.vector = _embed(item.text, embed_fn) or []
                if not item.vector:
                    continue
                similarity = cosine(article_vector, item.vector) * item.weight
                if similarity > best:
                    best = similarity
                    matched_text = item.text
                    matched_kind = item.kind
            goal_fit = max(0.0, min(100.0, best * 100.0))
            is_aligned = best >= GOAL_ALIGN_THRESHOLD
        else:
            method = "lexical"
            for item in items:
                overlap = _lexical_fit(tokens, item.text)
                if overlap > best:
                    best = overlap
                    matched_text = item.text
                    matched_kind = item.kind
            goal_fit = max(0.0, min(100.0, best * 100.0))
            is_aligned = best >= LEXICAL_ALIGN_THRESHOLD
        alignment = ALIGNED if is_aligned and matched_text else EXPLORING

    tech_score, is_technical = technical_profile(text, embed_fn, lexical_only=lexical_only)
    block = block_for(alignment, is_technical)
    return {
        "goal_fit": round(goal_fit, 1),
        "matched_goal": matched_text or None,
        "matched_kind": matched_kind or None,
        "alignment": alignment,
        "technical_score": tech_score,
        "is_technical": is_technical,
        "technical_label": TECHNICAL if is_technical else NON_TECHNICAL,
        "block": block,
        "block_label": BLOCK_LABELS[block],
        "method": method,
    }


def unclassified() -> dict:
    """Neutral classification used when no signals or embeddings exist."""
    score, is_technical = technical_profile("", None)
    block = block_for(EXPLORING, is_technical)
    return {
        "goal_fit": 0.0,
        "matched_goal": None,
        "matched_kind": None,
        "alignment": EXPLORING,
        "technical_score": score,
        "is_technical": is_technical,
        "technical_label": TECHNICAL if is_technical else NON_TECHNICAL,
        "block": block,
        "block_label": BLOCK_LABELS[block],
        "method": "none",
    }


def block_preference(feedback: dict | None, block: str | None) -> float:
    """Bounded affinity score learned from Like/Dislike on a block."""
    if not block or not isinstance(feedback, dict):
        return 0.0
    blocks = feedback.get("blocks")
    if not isinstance(blocks, dict):
        return 0.0
    try:
        value = float(blocks.get(block, 0.0))
    except (TypeError, ValueError):
        return 0.0
    return max(BLOCK_FLOOR, min(BLOCK_CEILING, value))


def bump_block(feedback: dict, block: str, delta: float) -> None:
    """Adjust a block affinity in place, keeping it inside the bounds."""
    if not block:
        return
    blocks = feedback.setdefault("blocks", {})
    if not isinstance(blocks, dict):
        blocks = {}
        feedback["blocks"] = blocks
    try:
        current = float(blocks.get(block, 0.0))
    except (TypeError, ValueError):
        current = 0.0
    blocks[block] = max(BLOCK_FLOOR, min(BLOCK_CEILING, current + delta))
