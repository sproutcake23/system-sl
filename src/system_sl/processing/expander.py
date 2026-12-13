"""Short-form expansion for task/goal titles (deterministic, ask-don't-guess).

Tier 1: unambiguous textbook abbreviations and explicit typo fixes expand
silently. Tier 2 (in the builder): a user-configured local LLM may expand
unknowns. Tier 3: ambiguous or unknown short forms return a clarification
question with options instead of a guess; the user's answer is learned as
a user alias and reused forever. The original title is never rewritten
here - expansion is a derived alias stored by the builder.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

DICTIONARY = {
    "dsa": "data structures and algorithms",
    "ml": "machine learning",
    "dl": "deep learning",
    "dbms": "database management systems",
    "os": "operating system",
    "cn": "computer networks",
    "coa": "computer organization and architecture",
    "oop": "object-oriented programming",
    "stats": "statistics",
    "nlp": "natural language processing",
    "algo": "algorithm",
    "algos": "algorithms",
}

TYPOS = {
    "probablity": "probability",
    "machin": "machine",
    "exprss": "expressions",
    "stuctures": "structures",
    "algoritms": "algorithms",
}

AMBIGUOUS = {
    "imp": ["important", "import"],
    "pyq": ["previous year questions"],
    "cv": ["resume / curriculum vitae", "computer vision"],
    "leetcode": [
        "data structures and algorithms interview problems",
        "SQL interview problems",
        "system design interview problems",
    ],
}

_RESUME_WORDS = {"placement", "placements", "job", "jobs", "interview", "resume", "hiring", "career"}
_VISION_WORDS = {"model", "models", "training", "train", "vision", "image", "images", "neural", "cnn", "detection"}


@dataclass
class ExpansionResult:
    original: str
    expanded: str
    status: str
    source: str = "none"
    abbreviation: str = ""
    question: str = ""
    options: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)

    @property
    def needs_clarification(self) -> bool:
        return self.status in ("ambiguous", "unknown")


def _cv_context(words: set[str]) -> str:
    if words & _RESUME_WORDS:
        return "curriculum vitae resume"
    if words & _VISION_WORDS:
        return "computer vision"
    return ""


def expand_title(text: str, aliases: dict[str, str] | None = None) -> ExpansionResult:
    """Expand known short forms in *text*; ask instead of guessing the rest."""
    alias_map = {str(k).lower(): str(v) for k, v in (aliases or {}).items()}
    matches = list(re.finditer(r"[A-Za-z][A-Za-z']*", text))
    if not matches:
        return ExpansionResult(original=text, expanded=text, status="unchanged")
    words_lower = {m.group(0).lower() for m in matches}

    replacements: dict[int, str] = {}
    sources: list[str] = []
    pending: tuple[str, list[str], str] | None = None

    for i, m in enumerate(matches):
        raw = m.group(0)
        key = raw.lower().rstrip("'")
        singular = key[:-1] if key.endswith("s") else key

        if key == "cv":
            ctx = _cv_context(words_lower)
            if ctx:
                replacements[i] = ctx
                sources.append("dictionary_context")
                continue

        if key in alias_map:
            replacements[i] = alias_map[key]
            sources.append("user_alias")
            continue

        hit = None
        source = ""
        if key in TYPOS:
            hit, source = TYPOS[key], "dictionary"
        elif key in DICTIONARY:
            hit, source = DICTIONARY[key], "dictionary"
        elif singular in DICTIONARY and key not in DICTIONARY:
            hit, source = DICTIONARY[singular], "dictionary"
        if hit is not None:
            replacements[i] = hit
            sources.append(source)
            continue

        if key in AMBIGUOUS:
            if pending is None:
                pending = (raw, list(AMBIGUOUS[key]), "ambiguous")
            continue
        if singular in AMBIGUOUS:
            if pending is None:
                pending = (raw, list(AMBIGUOUS[singular]), "ambiguous")
            continue
        if raw.isupper() and len(raw) >= 2:
            if pending is None:
                pending = (raw, [], "unknown")

    if pending is not None:
        token, options, status = pending
        return ExpansionResult(
            original=text,
            expanded=text,
            status=status,
            source="none",
            abbreviation=token,
            question=f'What does "{token}" mean in "{text}"?',
            options=options,
        )

    if replacements:
        parts: list[str] = []
        cursor = 0
        for i, m in enumerate(matches):
            parts.append(text[cursor:m.start()])
            parts.append(replacements.get(i, m.group(0)))
            cursor = m.end()
        parts.append(text[cursor:])
        expanded = "".join(parts)
        source = "user_alias" if "user_alias" in sources else sources[0]
        keywords = list(dict.fromkeys(re.findall(r"[a-z][a-z'-]*", expanded.lower())))
        return ExpansionResult(
            original=text, expanded=expanded, status="expanded",
            source=source, keywords=keywords,
        )

    keywords = list(dict.fromkeys(w.lower() for w in (m.group(0) for m in matches)))
    return ExpansionResult(original=text, expanded=text, status="unchanged", keywords=keywords)