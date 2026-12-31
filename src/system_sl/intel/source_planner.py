"""Pick news domains from the player's goals and active work.

The planner asks the configured LLM for a small, strict JSON list of domains
that publish news aligned with the player's goals/tasks, then resolves each
domain into a validated RSS/Atom feed. Goals are private data: a non-local
provider is only used when the player explicitly opted in. Without an LLM (or
without consent) the planner returns an empty list and the normal catalog
continues to work.
"""

from __future__ import annotations

import json
import re
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

from system_sl.intel.feed_discovery import discover_feed
from system_sl.intel.semantics import GoalSignal

MAX_PLAN_DOMAINS = 6

PLAN_PROMPT = """You help choose trustworthy news sources for one person.

Their active goals:
{goals}

Their active work / quests:
{tasks}

Their stated interests:
{interests}

Already configured sources:
{existing}

Suggest up to {limit} public news domains (official blogs, research labs,
reputable publications, expert blogs) that publish RSS/Atom feeds about these
goals and work. Prefer depth and credibility over general news. Do not include
social networks, video sites, paywalled-only sites or domains already
configured unless they are clearly important.

Return ONLY a JSON object:
{{"domains": [{{"domain": "example.com", "reason": "one short sentence", "goal": "matching goal or work"}}]}}
"""


def _extract_json(text: object) -> list[dict]:
    if not isinstance(text, str) or not text.strip():
        return []
    value = text.strip()
    value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\s*```$", "", value)
    start = value.find("{")
    end = value.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(value[start : end + 1])
    except (ValueError, TypeError):
        return []
    domains = data.get("domains") if isinstance(data, dict) else None
    if not isinstance(domains, list):
        return []
    return [item for item in domains if isinstance(item, dict)]


def _message_text(response: object) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in (None, "text"):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content or "")


def _domain_of(url: object) -> str:
    try:
        parts = urlsplit(str(url or ""))
        host = (parts.netloc or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _existing_domains(sources: Iterable[object]) -> set[str]:
    domains: set[str] = set()
    for source in sources:
        for attr in ("homepage", "url"):
            domain = _domain_of(getattr(source, attr, ""))
            if domain:
                domains.add(domain)
    return domains


def build_prompt(
    signal: GoalSignal,
    interests: Iterable[str],
    existing_sources: Iterable[object],
    *,
    limit: int = MAX_PLAN_DOMAINS,
) -> str:
    goals = "\n".join(f"- {item.text} (impact {item.weight:.0f}/1.5)" for item in signal.goals) or "- none"
    tasks = "\n".join(f"- {item.text}" for item in signal.tasks) or "- none"
    interest_lines = "\n".join(f"- {item}" for item in interests if item) or "- none"
    configured = "\n".join(
        f"- {getattr(source, 'name', '')} ({getattr(source, 'homepage', '')})"
        for source in existing_sources
    ) or "- none"
    return PLAN_PROMPT.format(
        goals=goals,
        tasks=tasks,
        interests=interest_lines,
        existing=configured,
        limit=limit,
    )


def _configured_llm(allow_remote: bool) -> Optional[Callable[[str], str]]:
    try:
        from system_sl.chatbot.config import _is_local_endpoint, load_config
        from system_sl.chatbot.llm_factory import create_llm

        config = load_config()
        if getattr(config, "provider", None) == "google" and not getattr(config, "api_key", ""):
            return None
        if getattr(config, "provider", None) == "openai" and not getattr(config, "base_url", ""):
            return None
        local = _is_local_endpoint(getattr(config, "base_url", ""))
        if not local and not allow_remote:
            return None
        llm = create_llm(
            provider=config.provider,
            model=config.system_model,
            base_url=config.base_url,
            api_key=config.api_key,
            temperature=0.2,
            timeout=30,
        )
        return lambda prompt: _message_text(llm.invoke(prompt))
    except Exception:
        return None


def plan_goal_sources(
    signal: GoalSignal,
    interests: Iterable[str],
    existing_sources: Iterable[object],
    *,
    limit: int = MAX_PLAN_DOMAINS,
    allow_remote: bool = False,
    llm_invoke: Optional[Callable[[str], str]] = None,
    discover_fn: Callable[[str], Optional[dict]] = discover_feed,
) -> dict:
    """Return proposed sources without adding them to the registry.

    Result: ``{"domains": [...], "skipped": str, "prompt": str}`` where each
    domain entry has ``domain``, ``reason``, ``goal`` and (when a feed was
    discovered) ``feed_url``, ``payload``.
    """
    existing = list(existing_sources)
    prompt = build_prompt(signal, interests, existing, limit=limit)
    if llm_invoke is None:
        if not signal.available:
            return {"domains": [], "skipped": "no_goals", "prompt": prompt}
        llm_invoke = _configured_llm(allow_remote)
    if llm_invoke is None:
        return {
            "domains": [],
            "skipped": "remote_consent_required" if not allow_remote else "no_llm",
            "prompt": prompt,
        }
    try:
        raw_text = llm_invoke(prompt)
    except Exception as exc:
        return {"domains": [], "skipped": f"llm_error: {exc}", "prompt": prompt}
    proposals = _extract_json(raw_text)[:limit]

    known_domains = _existing_domains(existing)
    seen: set[str] = set()
    planned: list[dict] = []
    for item in proposals:
        domain = str(item.get("domain") or "").strip().lower()
        domain = domain.removeprefix("https://").removeprefix("http://").split("/")[0]
        domain = domain.removeprefix("www.")
        if not domain or "." not in domain or domain in seen:
            continue
        seen.add(domain)
        if domain in known_domains:
            continue
        discovered = discover_fn(f"https://{domain}")
        entry = {
            "domain": domain,
            "reason": " ".join(str(item.get("reason") or "").split())[:240],
            "goal": " ".join(str(item.get("goal") or "").split())[:160],
            "feed_url": "",
            "payload": None,
        }
        if isinstance(discovered, dict) and discovered.get("url"):
            title = " ".join(str(discovered.get("title") or domain).split())[:80]
            entry["feed_url"] = str(discovered["url"])
            entry["payload"] = {
                "name": title or domain,
                "url": str(discovered["url"]),
                "homepage": str(discovered.get("homepage") or f"https://{domain}"),
                "category": "General Technology",
                "type": "rss",
                "reliability": 70,
                "extract": True,
                "enabled": True,
            }
        planned.append(entry)
    return {"domains": planned, "skipped": "", "prompt": prompt}
