"""User and expert source suggestions for Daily Intel.

Two ways to discover new feeds beyond the default catalog:

* curated **expert packs** — a small editorial list of trusted publications
  grouped by field, shown with a reason and one-click follow;
* **user suggestions** — a domain, feed URL or publication name. Domains and
  URLs go through the same guarded feed discovery as goal-based sources; a
  bare name can be resolved by the configured LLM (with the remote-consent rule)
  or by matching the catalog and expert packs.

Nothing is enabled behind the player's back: a suggestion is only a proposal
until the player adds/follows it.
"""

from __future__ import annotations

from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

from system_sl.intel.feed_discovery import discover_feed
from system_sl.intel.semantics import GoalSignal
from system_sl.intel.sources import DEFAULT_SOURCES, NewsSource
from system_sl.intel.source_planner import _configured_llm, _domain_of

# Curated packs. Feed URLs are well-known public RSS/Atom endpoints.
EXPERT_PICKS: tuple[dict, ...] = (
    {
        "name": "Simon Willison's Weblog",
        "url": "https://simonwillison.net/atom/everything/",
        "homepage": "https://simonwillison.net",
        "category": "AI & Machine Learning",
        "reliability": 88,
        "pack": "AI research",
        "why": "Hands-on, skeptical analysis of LLMs and developer tools.",
    },
    {
        "name": "Latent Space",
        "url": "https://www.latent.space/feed",
        "homepage": "https://www.latent.space",
        "category": "AI & Machine Learning",
        "reliability": 82,
        "pack": "AI research",
        "why": "Practitioner interviews on AI engineering and infrastructure.",
    },
    {
        "name": "Google DeepMind",
        "url": "https://deepmind.google/blog/rss.xml",
        "homepage": "https://deepmind.google/blog",
        "category": "AI & Machine Learning",
        "reliability": 96,
        "pack": "AI research",
        "why": "Primary source for frontier AI research announcements.",
    },
    {
        "name": "arXiv cs.AI",
        "url": "https://rss.arxiv.org/rss/cs.AI",
        "homepage": "https://arxiv.org/list/cs.AI/recent",
        "category": "AI & Machine Learning",
        "reliability": 90,
        "pack": "AI research",
        "why": "Latest AI papers directly from the preprint server.",
    },
    {
        "name": "Krebs on Security",
        "url": "https://krebsonsecurity.com/feed/",
        "homepage": "https://krebsonsecurity.com",
        "category": "Cybersecurity",
        "reliability": 90,
        "pack": "Security",
        "why": "Investigative reporting on breaches and cybercrime.",
    },
    {
        "name": "Schneier on Security",
        "url": "https://www.schneier.com/feed/atom/",
        "homepage": "https://www.schneier.com",
        "category": "Cybersecurity",
        "reliability": 90,
        "pack": "Security",
        "why": "Long-running security and cryptography commentary.",
    },
    {
        "name": "Julia Evans",
        "url": "https://jvns.ca/atom.xml",
        "homepage": "https://jvns.ca",
        "category": "Software & Developer Tools",
        "reliability": 86,
        "pack": "Systems & engineering",
        "why": "Clear explanations of systems, debugging and networking.",
    },
    {
        "name": "The Pragmatic Engineer",
        "url": "https://newsletter.pragmaticengineer.com/feed",
        "homepage": "https://newsletter.pragmaticengineer.com",
        "category": "Software & Developer Tools",
        "reliability": 84,
        "pack": "Systems & engineering",
        "why": "Deep reporting on engineering organizations and careers.",
    },
    {
        "name": "GitHub Blog",
        "url": "https://github.blog/feed/",
        "homepage": "https://github.blog",
        "category": "Software & Developer Tools",
        "reliability": 92,
        "pack": "Systems & engineering",
        "why": "Open source, developer tooling and platform updates.",
    },
    {
        "name": "Hacker News",
        "url": "https://hnrss.org/frontpage",
        "homepage": "https://news.ycombinator.com",
        "category": "Software & Developer Tools",
        "reliability": 72,
        "pack": "Systems & engineering",
        "why": "Community signal on what engineers are reading today.",
    },
    {
        "name": "Nature",
        "url": "https://www.nature.com/nature.rss",
        "homepage": "https://www.nature.com",
        "category": "Science & Research",
        "reliability": 94,
        "pack": "Science",
        "why": "Leading multidisciplinary science research and news.",
    },
    {
        "name": "IEEE Spectrum",
        "url": "https://spectrum.ieee.org/feeds/feed.rss",
        "homepage": "https://spectrum.ieee.org",
        "category": "Science & Research",
        "reliability": 90,
        "pack": "Science",
        "why": "Engineering-focused technology coverage.",
    },
)


def _installed_urls(existing_sources: Iterable[object]) -> set[str]:
    installed: set[str] = set()
    for source in existing_sources:
        url = str(getattr(source, "url", "") or "").rstrip("/").lower()
        if url:
            installed.add(url)
        domain = _domain_of(getattr(source, "homepage", "") or getattr(source, "url", ""))
        if domain:
            installed.add("domain:" + domain)
    return installed


def expert_suggestions(
    existing_sources: Iterable[object] = (),
    signal: Optional[GoalSignal] = None,
) -> list[dict]:
    """Return expert picks, ranked by overlap with goals, marked installed."""
    existing = list(existing_sources)
    installed = _installed_urls(existing)
    goal_text = " ".join(item.text.lower() for item in signal.items) if signal else ""
    goal_tokens = {token for token in goal_text.split() if len(token) >= 4}
    results: list[dict] = []
    for pick in EXPERT_PICKS:
        item = dict(pick)
        domain = _domain_of(item["url"])
        item["installed"] = (
            item["url"].rstrip("/").lower() in installed or ("domain:" + domain) in installed
        )
        tokens = set((item["name"] + " " + item["category"] + " " + item["pack"]).lower().split())
        item["match"] = len(tokens & goal_tokens)
        results.append(item)
    results.sort(key=lambda item: (-item["match"], item["installed"], item["name"]))
    return results


def expert_packs() -> list[str]:
    seen: list[str] = []
    for pick in EXPERT_PICKS:
        if pick["pack"] not in seen:
            seen.append(pick["pack"])
    return seen


NAME_PROMPT = """Name the official website domain for the news source or publication
"{query}". Return ONLY JSON: {{"domain": "example.com"}}. If you are not
certain, return {{"domain": ""}}."""


def suggest_source(
    query: str,
    *,
    existing_sources: Iterable[object] = (),
    allow_remote: bool = False,
    llm_invoke: Optional[Callable[[str], str]] = None,
    discover_fn: Callable[[str], Optional[dict]] = discover_feed,
) -> Optional[dict]:
    """Resolve a user's suggestion into a feed payload, or None.

    Accepts a feed URL, domain or publication name. The result includes a
    ``payload`` ready for ``BriefingService.add_source`` and a ``via`` field
    explaining how it was resolved.
    """
    raw = " ".join(str(query or "").split())
    if not raw:
        return None
    existing = list(existing_sources)
    lowered = raw.lower()
    # 1. Name match against expert picks and default sources.
    for pick in EXPERT_PICKS:
        if lowered == str(pick["name"]).lower() or lowered in str(pick["name"]).lower():
            return {
                "name": pick["name"],
                "feed_url": pick["url"],
                "homepage": pick["homepage"],
                "via": "expert_pick",
                "why": pick["why"],
                "payload": {
                    "name": pick["name"],
                    "url": pick["url"],
                    "homepage": pick["homepage"],
                    "category": pick["category"],
                    "reliability": pick["reliability"],
                    "type": "rss",
                    "extract": True,
                    "enabled": True,
                },
            }
    for source in DEFAULT_SOURCES:
        if lowered == source.name.lower() or lowered == source.id.lower():
            return {
                "name": source.name,
                "feed_url": source.url,
                "homepage": source.homepage,
                "via": "catalog",
                "why": "Already in the built-in catalog.",
                "payload": {
                    "name": source.name,
                    "url": source.url,
                    "homepage": source.homepage,
                    "category": source.category,
                    "reliability": source.reliability,
                    "type": source.source_type,
                    "extract": source.extract,
                    "enabled": True,
                },
            }
    # 2. URL or domain.
    candidate = raw
    via = "url"
    if "." not in raw or " " in raw:
        if llm_invoke is None:
            llm_invoke = _configured_llm(allow_remote)
        if llm_invoke is not None:
            try:
                import json
                import re

                text = str(llm_invoke(NAME_PROMPT.format(query=raw)) or "")
                text = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
                text = re.sub(r"\s*```$", "", text)
                start, end = text.find("{"), text.rfind("}")
                domain = ""
                if 0 <= start < end:
                    parsed = json.loads(text[start : end + 1])
                    if isinstance(parsed, dict):
                        domain = str(parsed.get("domain") or "").strip().lower()
                if domain and "." in domain and " " not in domain:
                    candidate = domain
                    via = "llm_name"
            except Exception:
                pass
        else:
            return None
    discovered = discover_fn(candidate)
    if not isinstance(discovered, dict) or not discovered.get("url"):
        return None
    title = " ".join(str(discovered.get("title") or candidate).split())[:80]
    return {
        "name": title,
        "feed_url": str(discovered["url"]),
        "homepage": str(discovered.get("homepage") or ""),
        "via": via,
        "why": "Discovered from your suggestion.",
        "payload": {
            "name": title,
            "url": str(discovered["url"]),
            "homepage": str(discovered.get("homepage") or None),
            "category": "General Technology",
            "reliability": 70,
            "type": "rss",
            "extract": True,
            "enabled": True,
        },
    }
