"""Shared fixtures for Daily Intel tests (stdlib unittest, no network)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from system_sl.intel.net_safety import AllowAllUrls  # noqa: F401 - re-exported for tests
from system_sl.intel.sources import FetchResult, NewsSource, SourceFetchOutcome
from system_sl.intel.summaries import fallback_summary

NOW = datetime(2026, 11, 12, 9, 0, tzinfo=timezone.utc)
SOURCE = NewsSource(
    "test-source",
    "Test Source",
    "https://example.com/feed",
    "https://example.com",
    "General Technology",
    90,
)


def bag_embed(text: str, dim: int = 512) -> list[float]:
    """Deterministic keyword embedder for tests (never loads MiniLM)."""
    vector = [0.0] * dim
    stop = {"and", "or", "of", "to", "a", "in", "for", "with", "the", "on", "an"}
    for word in str(text).lower().split():
        word = "".join(ch for ch in word if ch.isalnum())
        if not word or word in stop:
            continue
        index = int(hashlib.md5(word.encode()).hexdigest(), 16) % dim
        vector[index] += 1.0
    norm = sum(value * value for value in vector) ** 0.5
    return [value / norm for value in vector] if norm else vector


def write_goals(path: Path, goals: list[tuple[str, int]] | None = None) -> None:
    """Write a current-schema ``goals.json`` (atomic goals with vectors)."""
    if goals is None:
        goals = [
            ("Python AI machine learning", 3),
            ("build software APIs and developer tools", 2),
        ]
    entries = []
    for index, (text, impact) in enumerate(goals):
        entries.append(
            {
                "id": f"goal-{index + 1}",
                "text": text,
                "vector": bag_embed(text),
                "impact": impact,
                "created_at": NOW.date().isoformat(),
                "plan_window_days": None,
                "progress_window_days": None,
                "snooze_until": None,
                "last_reminded_at": None,
            }
        )
    path.write_text(
        json.dumps({"model_name": "all-MiniLM-L6-v2", "goals": entries}),
        encoding="utf-8",
    )


def write_tasks(path: Path, titles: list[str] | None = None) -> None:
    if titles is None:
        titles = ["Build an AI chatbot"]
    tasks = [
        {
            "title": title,
            "created_at": NOW.isoformat(),
            "deadline": None,
            "category": "general",
        }
        for title in titles
    ]
    path.write_text(json.dumps(tasks), encoding="utf-8")


def make_article(
    identifier: str,
    title: str,
    description: str,
    category: str,
    *,
    hours_old: float = 2,
    reliability: int = SOURCE.reliability,
    source_id: str | None = None,
    source_name: str | None = None,
    url: str | None = None,
    content_status: str | None = None,
) -> dict:
    published = NOW - timedelta(hours=hours_old)
    article = {
        "id": identifier,
        "title": title,
        "url": url or f"https://example.com/{identifier}",
        "description": description,
        "source_id": source_id or SOURCE.id,
        "source_name": source_name or SOURCE.name,
        "category": category,
        "reliability": reliability,
        "published_at": published.isoformat(),
        "fetched_at": NOW.isoformat(),
    }
    if content_status:
        article["content_status"] = content_status
    return article


class FakeResponse:
    """Minimal stand-in for a ``requests`` response."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        content: bytes | str = b"",
        headers: dict | None = None,
        text: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = dict(headers or {})
        if isinstance(content, str):
            content = content.encode("utf-8")
        self.content = content
        self.text = text if text is not None else content.decode("utf-8", errors="replace")
        self.closed = False

    def iter_content(self, chunk_size: int = 65536):
        for start in range(0, len(self.content), max(1, chunk_size)):
            yield self.content[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True


class FakeSession:
    """URL-routed fake for feed, robots.txt and article requests."""

    def __init__(self, routes: dict | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[dict] = []

    def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        route = self.routes.get(url)
        if route is None:
            raise ConnectionError(f"no route for {url}")
        if isinstance(route, Exception):
            raise route
        if callable(route):
            return route(url, **kwargs)
        return route


class AllowAllRobots:
    def allowed(self, url: str) -> bool:
        return True


class BlockAllRobots:
    def allowed(self, url: str) -> bool:
        return False


class FakeContentExtractor:
    """Stand-in ContentExtractor used by briefing tests."""

    def __init__(self, entries: dict | None = None, *, needs: bool = True) -> None:
        self.entries = dict(entries or {})
        self.needs = needs
        self.fetched: list[str] = []

    def cached(self, article_id: str):
        entry = self.entries.get(article_id)
        return entry if isinstance(entry, dict) and entry.get("status") == "full" else None

    def should_fetch(self, article, *, source=None):
        return self.needs and bool(article.get("id"))

    def status_for(self, article):
        return self.entries.get(str(article.get("id"))) or {
            "status": "excerpt",
            "reason": "feed excerpt only",
        }

    def fetch(self, article, *, source=None):
        article_id = str(article.get("id"))
        self.fetched.append(article_id)
        entry = self.entries.get(article_id) or {
            "status": "full",
            "text": "Full article body. " * 40,
            "fetched_at": NOW.isoformat(),
        }
        self.entries[article_id] = entry
        return entry



def default_articles() -> list[dict]:
    return [
        make_article("p1", "Machine learning Python release", "A new Python toolkit for machine learning.", "AI & Machine Learning"),
        make_article("p2", "AI research update", "Researchers publish a new AI learning method.", "AI & Machine Learning"),
        make_article("p3", "Python developer workflow", "Python developer tools get an update.", "Software & Developer Tools"),
        make_article("p4", "AI model safety", "A new machine learning model is released.", "AI & Machine Learning"),
        make_article("t1", "Chatbot API release", "A new chatbot API for developers.", "Software & Developer Tools"),
        make_article("t2", "Chatbot framework update", "The framework adds developer tools.", "Software & Developer Tools"),
        make_article("t3", "Developer chatbot plugin", "A plugin for building a chatbot.", "Software & Developer Tools"),
        make_article("g1", "Space telescope discovers exoplanet", "Astronomers found a new exoplanet.", "Space", hours_old=5),
        make_article("g2", "Cybersecurity breach reported", "A company disclosed a data breach.", "Cybersecurity", hours_old=8),
    ]


class FakeFetcher:
    def __init__(self, articles=None, errors=None, exc=None):
        self.articles = list(articles or [])
        self.errors = list(errors or [])
        self.exc = exc
        self.calls = 0

    def __call__(self, sources, *, state=None, now=None):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        source_list = list(sources)
        outcomes = []
        for source in source_list:
            failed = any(
                error.startswith(f"{source.name}:") or source.name in error
                for error in self.errors
            )
            if failed:
                outcomes.append(
                    SourceFetchOutcome(
                        source.id,
                        source.name,
                        "failed",
                        error=next(
                            (
                                error.split(":", 1)[1].strip()
                                for error in self.errors
                                if error.startswith(f"{source.name}:")
                            ),
                            "fetch failed",
                        ),
                    )
                )
            else:
                outcomes.append(SourceFetchOutcome(source.id, source.name, "ok"))
        return FetchResult(
            articles=self.articles,
            errors=self.errors,
            attempted=len(source_list),
            succeeded=0 if self.errors else len(source_list),
            outcomes=outcomes,
        )


class FakeSummarizer:
    def __init__(self, *, fail: bool = False, available: bool = False):
        self.fail = fail
        self.available = available
        self.calls = 0

    def llm_available(self):
        return self.available

    def summarize(self, article, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider unavailable")
        return fallback_summary(
            article,
            score=kwargs.get("score"),
            goals=kwargs.get("goals"),
            tasks=kwargs.get("tasks"),
            preferred_topics=kwargs.get("preferred_topics", ()),
        )
