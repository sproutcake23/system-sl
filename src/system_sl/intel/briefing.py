"""Daily briefing orchestration.

This module is deliberately UI-free. The GUI wraps :class:`BriefingService` in
a worker thread, while tests inject fake feeds and LLM summarizers.
"""

from __future__ import annotations

import hashlib
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from system_sl.intel.feed_discovery import discover_feed
from system_sl.intel.registry import slugify
from system_sl.intel.semantics import (
    BLOCKS,
    GoalSignal,
    block_preference,
    classify_article,
    load_goal_signal,
)
from system_sl.intel.source_planner import plan_goal_sources
from system_sl.intel.suggestions import EXPERT_PICKS
from system_sl.intel.suggestions import (
    expert_suggestions as _expert_suggestions,
    suggest_source as _suggest_source,
)
from system_sl.utils.paths import get_tasks_file_path

from system_sl.intel.clustering import cluster_articles, single_cluster
from system_sl.intel.constants import (
    DEFAULT_INTERVAL_MINUTES,
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
)
from system_sl.intel.extraction import STATUS_EXCERPT, STATUS_FULL, ContentExtractor
from system_sl.intel.health import SourceHealthTracker, success_rate
from system_sl.intel.profile import (
    TaskSignal,
    load_task_signal,
    profile_context,
)
from system_sl.intel.registry import SourceRegistry
from system_sl.intel.scoring import collect_history, score_article, select_briefing
from system_sl.intel.sources import (
    DEFAULT_SOURCES,
    FetchResult,
    NewsSource,
    SourceFetchOutcome,
    fetch_all,
    merge_article_cache,
)
from system_sl.intel.storage import IntelStore
from system_sl.intel.summaries import SummaryEngine, fallback_summary
from system_sl.intel.topics import TOPICS, topic_preference

_EMPTY_SECTIONS = {"goals": [], "tasks": [], "general": []}


class BriefingService:
    """Builds, caches and serves Daily Intel briefings."""

    def __init__(
        self,
        store: IntelStore | None = None,
        *,
        fetcher=None,
        summarizer=None,
        now=None,
        tasks_path: str | None = None,
        completed_path: str | None = None,
        goals_path: str | None = None,
        embed_fn=None,
        sources: Iterable[NewsSource] | None = None,
        registry: SourceRegistry | None = None,
        health: SourceHealthTracker | None = None,
        content_extractor: ContentExtractor | None = None,
    ) -> None:
        self.store = store or IntelStore()
        self.fetcher = fetcher or fetch_all
        self.summarizer = summarizer or SummaryEngine(self.store)
        self._now = now or (lambda: datetime.now().astimezone())
        self.tasks_path = tasks_path
        self.completed_path = completed_path
        if goals_path is not None:
            self.goals_path = str(goals_path)
        elif tasks_path:
            self.goals_path = str(Path(tasks_path).with_name("goals.json"))
        else:
            self.goals_path = get_tasks_file_path("goals.json")
        self.embed_fn = embed_fn
        # An explicit ``sources`` tuple (tests, embedders) pins the catalog.
        # Otherwise the persisted registry is the source of truth.
        self.sources = tuple(sources) if sources is not None else None
        self.registry = (
            registry
            if registry is not None
            else (None if self.sources is not None else SourceRegistry(self.store))
        )
        self.health = health or SourceHealthTracker(self.store)
        self.content = content_extractor or ContentExtractor(self.store, clock=self._now)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Clocks and config
    # ------------------------------------------------------------------

    def now(self) -> datetime:
        value = self._now()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value

    def today(self) -> str:
        return self.now().date().isoformat()

    def get_config(self) -> dict:
        return self.store.load_config()

    def set_enabled(self, enabled: bool) -> dict:
        return self.store.update_config(enabled=bool(enabled))

    def set_ai_summaries(self, enabled: bool) -> dict:
        return self.store.update_config(ai_summaries=bool(enabled))

    def set_preferred_topics(self, topics: Iterable[str]) -> dict:
        valid = {str(topic) for topic in topics if str(topic) in TOPICS}
        return self.store.update_config(preferred_topics=sorted(valid))

    def set_source_enabled(self, source_id: str, enabled: bool) -> dict:
        def apply(config: dict) -> None:
            disabled = set(config.get("disabled_sources", []))
            if enabled:
                disabled.discard(source_id)
            else:
                disabled.add(source_id)
            config["disabled_sources"] = sorted(disabled)

        return self.store.mutate_config(apply)

    # ------------------------------------------------------------------
    # Source registry
    # ------------------------------------------------------------------

    def all_sources(self) -> tuple[NewsSource, ...]:
        """The active catalog: an injected tuple, or the persisted registry."""
        if self.sources is not None:
            return self.sources
        if self.registry is None:
            return DEFAULT_SOURCES
        return tuple(self.registry.sources())

    def source_catalog(self) -> list[dict]:
        config = self.store.load_config()
        disabled = set(config.get("disabled_sources", []))
        catalog = []
        for source in self.all_sources():
            health = self.health.get(source.id)
            catalog.append(
                {
                    **source.as_dict(),
                    "enabled": source.id not in disabled,
                    "interval_minutes": self.health.interval_minutes(
                        source,
                        self._default_interval_minutes(config),
                    ),
                    "health": {
                        **health,
                        "success_rate": success_rate(health),
                    },
                }
            )
        return catalog

    def add_source(self, payload: dict) -> dict:
        if self.registry is None:
            raise ValueError("the source registry is not available in this service")
        source = self.registry.add(payload)
        # A new source must never inherit stale validators or backoff.
        self.health.forget(source.id)
        self.health.save()
        return self._source_entry(source)

    def update_source(self, source_id: str, payload: dict) -> dict:
        if self.registry is None:
            raise ValueError("the source registry is not available in this service")
        before = self.registry.get(source_id)
        source = self.registry.update(source_id, payload)
        if before is None or before.url != source.url:
            # A changed URL means different validators; a changed interval
            # should take effect immediately rather than after the old one.
            self.health.forget(source.id)
        elif before.interval_minutes != source.interval_minutes:
            self.health.clear_next_attempt(source.id)
        self.health.save()
        return self._source_entry(source)

    def remove_source(self, source_id: str) -> bool:
        if self.registry is None:
            return False
        removed = self.registry.remove(source_id)
        if removed:
            self.health.forget(source_id)
            self.health.save()
        return removed

    def reset_sources(self) -> list[dict]:
        if self.registry is None:
            return self.source_catalog()
        self.registry.reset()
        return self.source_catalog()

    def source_health(self) -> dict:
        return self.health.summary()

    def _source_entry(self, source: NewsSource) -> dict:
        config = self.store.load_config()
        disabled = set(config.get("disabled_sources", []))
        return {
            **source.as_dict(),
            "enabled": source.id not in disabled,
            "interval_minutes": self.health.interval_minutes(
                source, self._default_interval_minutes(config)
            ),
        }

    # ------------------------------------------------------------------
    # Cached reads
    # ------------------------------------------------------------------

    def has_briefing(self, date: str | None = None) -> bool:
        try:
            return self.store.get_briefing(date or self.today()) is not None
        except Exception:
            return False

    def get_cached_briefing(self, date: str | None = None) -> Optional[dict]:
        try:
            return self.store.get_briefing(date or self.today()) or self.store.latest_briefing()
        except Exception:
            return None

    def latest_briefing(self) -> Optional[dict]:
        try:
            return self.store.latest_briefing()
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Feedback
    # ------------------------------------------------------------------

    def _block_for(self, article_id: str) -> str | None:
        for briefing in (
            self.store.get_briefing(self.today()),
            self.store.latest_briefing(),
        ):
            if not isinstance(briefing, dict):
                continue
            sections = briefing.get("sections")
            if not isinstance(sections, dict):
                continue
            for entries in sections.values():
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    article = entry.get("article") if isinstance(entry.get("article"), dict) else {}
                    if str(article.get("id") or "") == str(article_id):
                        block = entry.get("block")
                        if not block:
                            score = entry.get("score") if isinstance(entry.get("score"), dict) else {}
                            block = score.get("block")
                        if block:
                            return str(block)
        return None

    def record_feedback(self, article_id: str, action: str, topic: str | None = None) -> dict:
        block = self._block_for(article_id) if action in ("like", "dislike") else None
        return self.store.record_feedback(article_id, action, topic=topic, block=block)

    def feedback_state(self, article_id: str) -> dict:
        return self.store.article_feedback(article_id)

    def is_hidden(self, article_id: str, topic: str | None = None) -> bool:
        state = self.store.article_feedback(article_id)
        if state.get("disliked") or state.get("known"):
            return True
        if topic:
            feedback = self.store.load_feedback()
            if topic_preference(feedback, topic) <= -3:
                return True
        return False

    def set_exploration_percent(self, percent: int) -> dict:
        value = max(10, min(15, int(percent)))
        return self.store.update_config(exploration_percent=value)

    def set_goal_source_remote_consent(self, allowed: bool) -> dict:
        return self.store.update_config(goal_source_remote_consent=bool(allowed))

    def goal_signal(self, now: datetime | None = None, tasks: TaskSignal | None = None) -> GoalSignal:
        now = now or self.now()
        if tasks is None:
            tasks = load_task_signal(
                self.tasks_path, self.completed_path, today=now.date()
            )
        return load_goal_signal(
            goals_path=self.goals_path, tasks_path=self.tasks_path, tasks=tasks
        )

    def _plan_stale(self, signal: GoalSignal, now: datetime, days: int = 7) -> bool:
        plan = self.store.load_source_plan()
        digest = hashlib.sha1("|".join(signal.labels()).encode("utf-8")).hexdigest()
        if plan.get("goals_hash") != digest or not plan.get("generated_at"):
            return True
        try:
            generated = datetime.fromisoformat(str(plan["generated_at"]))
            if generated.tzinfo is None:
                generated = generated.replace(tzinfo=timezone.utc)
            return (now - generated).total_seconds() > days * 86400
        except (ValueError, TypeError):
            return True

    def plan_sources(
        self,
        *,
        force: bool = False,
        llm_invoke=None,
        discover_fn=None,
        now: datetime | None = None,
    ) -> dict:
        """Ask the LLM for goal-aligned domains and add valid feeds as sources."""
        now = now or self.now()
        tasks = load_task_signal(self.tasks_path, self.completed_path, today=now.date())
        signal = load_goal_signal(
            goals_path=self.goals_path, tasks_path=self.tasks_path, tasks=tasks
        )
        digest = hashlib.sha1("|".join(signal.labels()).encode("utf-8")).hexdigest()
        existing_plan = self.store.load_source_plan()
        if not force and existing_plan.get("goals_hash") == digest and not self._plan_stale(signal, now):
            return existing_plan
        config = self.store.load_config()
        interests = list(signal.goal_labels()) + [
            str(topic) for topic in (config.get("preferred_topics") or []) if topic
        ]
        result = plan_goal_sources(
            signal,
            interests,
            self.all_sources(),
            allow_remote=bool(config.get("goal_source_remote_consent")),
            llm_invoke=llm_invoke,
            discover_fn=discover_fn or discover_feed,
        )
        added: list[str] = []
        if self.registry is not None:
            taken = set(self.registry.source_ids())
            for entry in result.get("domains", []):
                payload = entry.get("payload") if isinstance(entry, dict) else None
                if not isinstance(payload, dict):
                    continue
                base = slugify(str(entry.get("domain") or "source").replace(".", "-"))[:50] or "source"
                candidate = base
                counter = 2
                while candidate in taken:
                    candidate = f"{base}-{counter}"
                    counter += 1
                try:
                    source = self.registry.add({**payload, "id": candidate})
                except Exception:
                    continue
                taken.add(source.id)
                entry["source_id"] = source.id
                added.append(source.id)
        plan = {
            "generated_at": now.isoformat(),
            "goals_hash": digest,
            "domains": result.get("domains", []),
            "skipped": result.get("skipped", ""),
            "added": added,
        }
        self.store.save_source_plan(plan)
        return plan

    def expert_suggestions(self) -> list[dict]:
        now = self.now()
        signal = self.goal_signal(now)
        return _expert_suggestions(self.all_sources(), signal)

    def suggest_source(self, query: str, *, llm_invoke=None, discover_fn=None) -> Optional[dict]:
        config = self.store.load_config()
        return _suggest_source(
            query,
            existing_sources=self.all_sources(),
            allow_remote=bool(config.get("goal_source_remote_consent")),
            llm_invoke=llm_invoke,
            discover_fn=discover_fn or discover_feed,
        )

    def reset_preferences(self) -> None:
        """Clear news feedback and selected topics. Never touches goals or quests."""
        self.store.reset_feedback()
        self.store.update_config(preferred_topics=[])
        self.store.clear_summaries()

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    def fetch_due(self) -> bool:
        """Whether at least one enabled source is due for an update."""
        try:
            config = self.store.load_config()
            return bool(self._due_sources(config, self.now()))
        except Exception:
            return False

    def collect_if_due(self, *, allow_network: bool = True) -> bool:
        """Refresh the article cache without rebuilding the briefing.

        The scheduler calls this between daily briefings so the next briefing
        starts from recent articles instead of a day-old cache. Each source is
        only contacted when its own interval (or retry backoff) allows it.
        """
        if not allow_network or not self._lock.acquire(blocking=False):
            return False
        try:
            now = self.now()
            config = self.store.load_config()
            if not config.get("enabled", False):
                return False
            sources = self._due_sources(config, now)
            if not sources:
                return False
            articles = self.store.load_articles()
            self._fetch_into_cache(sources, articles, config, now)
            return True
        except Exception:
            return False
        finally:
            self._lock.release()

    def refresh(self, *, force: bool = False, allow_network: bool = True) -> dict:
        """Build today's briefing, or return a cached/fallback briefing.

        The method never raises for missing data or unavailable services. The
        returned dict always contains ``state``, ``sections``, ``warnings`` and
        ``meta`` so the GUI can render a state instead of a traceback.
        """
        now = self.now()
        if not self._lock.acquire(blocking=False):
            cached = self.store.get_briefing(now.date().isoformat()) or self.store.latest_briefing()
            if cached:
                result = dict(cached)
                result["warnings"] = list(result.get("warnings", [])) + [
                    "A briefing is already being prepared. Showing the last saved one."
                ]
                return result
            return self._state(
                "empty",
                now,
                warnings=["A briefing is already being prepared. Try again in a moment."],
            )
        try:
            return self._refresh_locked(now, force=force, allow_network=allow_network)
        finally:
            self._lock.release()

    def _refresh_locked(self, now: datetime, *, force: bool, allow_network: bool) -> dict:
        today = now.date().isoformat()
        config = self.store.load_config()
        if not config.get("enabled", False):
            return self._state(
                "disabled",
                now,
                warnings=["Daily Intel is turned off. Enable it to receive a daily briefing."],
            )

        if not force:
            cached = self.store.get_briefing(today)
            if cached is not None:
                return cached

        tasks = load_task_signal(
            self.tasks_path,
            self.completed_path,
            today=now.date(),
        )
        feedback = self.store.load_feedback()
        articles = self.store.load_articles()
        warnings: list[str] = []

        goal_signal = load_goal_signal(
            goals_path=self.goals_path, tasks_path=self.tasks_path, tasks=tasks
        )
        if goal_signal.error == "unreadable":
            warnings.append("Your goals could not be read; showing broader intelligence.")
        elif goal_signal.error == "model_mismatch":
            warnings.append(
                "Your goals were embedded with a different model; matching them by keywords only."
            )

        # Goal-driven source planning runs best-effort when enabled. It is
        # cached by goals hash for a week and never blocks a briefing on
        # provider/network failure.
        if allow_network and config.get("goal_sources_enabled", True):
            try:
                if self._plan_stale(goal_signal, now) and self.registry is not None:
                    self.plan_sources(now=now)
            except Exception:
                pass

        disabled_ids = set(config.get("disabled_sources", []))
        sources = [
            source for source in self.all_sources() if source.id not in disabled_ids
        ]
        enabled_ids = {source.id for source in sources}
        fetch_state = "cached"
        errors: list[str] = []

        exploration_sources = self._exploration_sources(config, now)
        if not sources:
            warnings.append("All news sources are disabled; using cached articles.")
            fetch_state = "cached"
        elif allow_network:
            due = self._due_sources(config, now)
            if exploration_sources:
                due.extend(
                    self.health.due_sources(
                        exploration_sources,
                        now,
                        default_interval_minutes=self._default_interval_minutes(config),
                    )
                )
            if due:
                fetch_state, errors = self._fetch_into_cache(due, articles, config, now)
                articles = self.store.load_articles()
                if errors:
                    warnings.append("Some news sources were unavailable.")
                    warnings.extend(errors[:3])
        health = self.health.summary().get("counts", {})
        unavailable = int(health.get("unavailable", 0) or 0)
        if unavailable:
            warnings.append(
                f"{unavailable} source{'s' if unavailable != 1 else ''} temporarily unavailable; "
                "they will be retried later."
            )

        if not articles:
            # A failed online refresh must not erase a good briefing.
            cached_today = self.store.get_briefing(today)
            if cached_today is not None:
                result = dict(cached_today)
                result["warnings"] = list(result.get("warnings", [])) + warnings
                return result
            latest = self.store.latest_briefing()
            if latest is not None:
                result = dict(latest)
                result["state"] = "offline"
                result["warnings"] = list(result.get("warnings", [])) + warnings + [
                    "No new articles could be collected. Showing the last successful briefing."
                ]
                return result
            return self._state(
                "empty",
                now,
                warnings=warnings + [
                    "No news could be collected. Check your connection or enable another source."
                ],
                meta=self._meta(goal_signal, tasks, articles, sources, errors, fetch_state),
            )

        # Group coverage of the same event before scoring, so one story is not
        # shown several times just because multiple publishers wrote about it.
        clusters = (
            cluster_articles(articles, now=now)
            if config.get("story_clustering", True)
            else [single_cluster(article) for article in articles]
        )
        cluster_by_primary = {cluster["primary"]: cluster for cluster in clusters}

        previous = {
            date_key: briefing
            for date_key, briefing in self.store.load_briefings().items()
            if isinstance(date_key, str) and date_key < today
        }
        history_ids, history_titles = collect_history(previous, feedback, today=now)
        scored = []
        lexical_only = goal_signal.error == "model_mismatch" or (
            not goal_signal.available and self.embed_fn is None
        )
        for cluster in clusters:
            article = cluster["article"]
            semantic = classify_article(
                article,
                goal_signal,
                embed_fn=self.embed_fn,
                lexical_only=lexical_only,
            )
            affinity = block_preference(feedback, semantic.get("block"))
            scored.append(
                score_article(
                    article,
                    goal_signal,
                    tasks,
                    preferred_topics=config.get("preferred_topics", []),
                    feedback=feedback,
                    now=now,
                    history_ids=history_ids,
                    history_titles=history_titles,
                    semantic=semantic,
                    block_affinity=affinity,
                )
            )
        sections = select_briefing(
            scored,
            has_goals=goal_signal.has_goals,
            has_tasks=tasks.available,
            max_articles=config.get("max_articles", 9),
            exploration_percent=config.get("exploration_percent", 12),
            enabled_source_ids=enabled_ids,
        )
        blocks = {key: [] for key in BLOCKS}
        for entries in sections.values():
            for entry in entries:
                score_dict = entry.get("score") if isinstance(entry.get("score"), dict) else {}
                block = str(score_dict.get("block") or "exploring_nontechnical")
                if block not in blocks:
                    blocks[block] = []
                entry["block"] = block
                blocks[block].append(entry)

        if not any(sections.values()):
            cached_today = self.store.get_briefing(today)
            if cached_today is not None:
                result = dict(cached_today)
                result["warnings"] = list(result.get("warnings", [])) + warnings
                return result
            return self._state(
                "empty",
                now,
                warnings=warnings + [
                    "No suitable articles were found for your current preferences."
                ],
                meta=self._meta(goal_signal, tasks, articles, sources, errors, fetch_state),
            )

        context = profile_context(goal_signal, tasks, config.get("preferred_topics", []))
        entries = [entry for section in sections.values() for entry in section]
        sources_by_id = {source.id: source for source in sources}
        content_by_id: dict[str, dict] = {}

        # Selective extraction: only articles chosen for the briefing, only
        # when the feed text is thin, and only up to a per-run budget.
        extraction_allowed = (
            allow_network and config.get("extract_full_articles", True)
        )
        download_budget = (
            int(config.get("max_extractions_per_run", 6)) if extraction_allowed else 0
        )
        downloads = 0
        for entry in entries:
            article = entry.get("article") if isinstance(entry.get("article"), dict) else {}
            article_id = str(article.get("id") or "")
            cluster = cluster_by_primary.get(article_id)
            if isinstance(cluster, dict):
                entry["story"] = {
                    "id": cluster.get("id"),
                    "kind": cluster.get("kind"),
                    "size": cluster.get("size", 1),
                    "sources": cluster.get("sources", []),
                    "coverage": cluster.get("coverage", []),
                }
            source = sources_by_id.get(str(article.get("source_id") or ""))
            content_entry = self.content.cached(article_id) if article_id else None
            if content_entry is None:
                if downloads < download_budget and self.content.should_fetch(
                    article, source=source
                ):
                    content_entry = self.content.fetch(article, source=source)
                    downloads += 1
                else:
                    content_entry = self.content.status_for(article)
            status = str(content_entry.get("status") or STATUS_EXCERPT)
            entry["article"] = {**article, "content_status": status}
            if status == STATUS_FULL and content_entry.get("text"):
                content_by_id[article_id] = content_entry
            health_record = self.health.get(str(article.get("source_id") or ""))
            entry["source_status"] = {
                "availability": health_record.get("availability"),
                "last_status": health_record.get("last_status"),
                "success_rate": success_rate(health_record),
                "average_response_ms": health_record.get("average_response_ms"),
                "last_success": health_record.get("last_success"),
            }

        def summarize_entry(entry: dict) -> None:
            article = entry.get("article", {})
            score = entry.get("score", {})
            material = dict(article)
            content = content_by_id.get(str(article.get("id") or ""))
            if content:
                material["content"] = content.get("text", "")
            try:
                summary = self.summarizer.summarize(
                    material,
                    goals=goal_signal,
                    tasks=tasks,
                    preferred_topics=config.get("preferred_topics", []),
                    score=score,
                    context=context,
                    allow_ai=config.get("ai_summaries") is True,
                )
            except Exception:
                summary = fallback_summary(
                    material,
                    score=score,
                    goals=goal_signal,
                    tasks=tasks,
                    preferred_topics=config.get("preferred_topics", []),
                )
            if not isinstance(summary, dict) or not summary.get("what_happened"):
                summary = fallback_summary(
                    material,
                    score=score,
                    goals=goal_signal,
                    tasks=tasks,
                    preferred_topics=config.get("preferred_topics", []),
                )
            if isinstance(summary, dict):
                summary.setdefault("content_status", article.get("content_status"))
            entry["summary"] = summary

        if entries:
            # Summaries may call a remote model; a small pool keeps a refresh
            # responsive without flooding a provider with parallel requests.
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=min(4, len(entries))) as pool:
                list(pool.map(summarize_entry, entries))

        state = "ok"
        if fetch_state == "failed":
            state = "offline"
        elif fetch_state == "partial":
            state = "partial"

        stories = [
            {
                "id": entry["story"].get("id"),
                "kind": entry["story"].get("kind"),
                "size": entry["story"].get("size", 1),
                "primary": entry["article"].get("id"),
                "sources": entry["story"].get("sources", []),
                "coverage": entry["story"].get("coverage", []),
            }
            for entry in entries
            if isinstance(entry.get("story"), dict) and entry["story"].get("size", 1) > 1
        ]
        meta = self._meta(goal_signal, tasks, articles, sources, errors, fetch_state)
        meta["exploration_percent"] = config.get("exploration_percent", 12)
        meta["outside_domains"] = sum(
            1 for section in sections.values() for entry in section if entry.get("outside_domains")
        )
        meta["stories"] = len(clusters)
        meta["stories_merged"] = sum(
            max(0, int(cluster.get("size", 1)) - 1) for cluster in clusters
        )
        meta["stories_in_briefing"] = len(stories)
        meta["extraction"] = {
            "enabled": bool(config.get("extract_full_articles", True)),
            "downloaded": downloads,
            "full_text": sum(
                1
                for entry in entries
                if (entry.get("article") or {}).get("content_status") == STATUS_FULL
            ),
        }
        meta["source_health"] = self.health.summary().get("counts", {})
        briefing = {
            "date": today,
            "generated_at": now.isoformat(),
            "state": state,
            "sections": sections,
            "blocks": blocks,
            "stories": stories,
            "warnings": warnings,
            "meta": meta,
        }
        self.store.save_briefing(briefing)
        self.store.update_config(last_updated=now.isoformat())
        return briefing

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _exploration_sources(self, config: dict, now: datetime) -> list[NewsSource]:
        """Small rotating pool of feeds outside the player's enabled sources.

        These fill the 10-15% outside-domain quota. Only 3 feeds are fetched
        per refresh, rotated daily, so the pool stays cheap. Disabled catalog
        sources are preferred; expert picks not yet in the catalog are added
        when there are not enough disabled sources.
        """
        if self.sources is not None:
            # An explicitly pinned catalog (tests / embedders) has no
            # outside-domain pool to draw from.
            return []
        try:
            percent = int(config.get("exploration_percent", 12))
        except (TypeError, ValueError):
            percent = 12
        if percent <= 0:
            return []
        catalog = list(self.all_sources())
        disabled_ids = set(config.get("disabled_sources", []))
        enabled_domains = {
            str(source.homepage or source.url).split("/")[2].lower()
            for source in catalog
            if source.id not in disabled_ids and "/" in str(source.homepage or source.url)
        }
        enabled_urls = {str(source.url).rstrip("/").lower() for source in catalog if source.id not in disabled_ids}
        pool: list[NewsSource] = [
            source for source in catalog if source.id in disabled_ids
        ]
        for pick in EXPERT_PICKS:
            url = str(pick["url"])
            if url.rstrip("/").lower() in enabled_urls:
                continue
            domain = url.split("/")[2].lower()
            if domain in enabled_domains or any(
                str(source.url).rstrip("/").lower() == url.rstrip("/").lower()
                for source in pool
            ):
                continue
            pool.append(
                NewsSource(
                    id="explore-" + slugify(pick["name"].replace(".", "-"))[:40],
                    name=str(pick["name"]),
                    url=url,
                    homepage=str(pick.get("homepage") or ""),
                    category=str(pick.get("category") or "General Technology"),
                    reliability=int(pick.get("reliability") or 70),
                    official=False,
                    extract=True,
                )
            )
        if not pool:
            return []
        start = now.timetuple().tm_yday % len(pool)
        rotated = pool[start:] + pool[:start]
        return rotated[:3]

    def _default_interval_minutes(self, config: dict) -> int:
        try:
            minutes = max(1, int(config.get("fetch_interval_hours", 6))) * 60
        except (TypeError, ValueError):
            minutes = DEFAULT_INTERVAL_MINUTES
        return max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, minutes))

    def _due_sources(self, config: dict, now: datetime) -> list[NewsSource]:
        """Enabled sources whose own interval or backoff allows a request."""
        disabled = set(config.get("disabled_sources", []))
        enabled = [source for source in self.all_sources() if source.id not in disabled]
        return self.health.due_sources(
            enabled,
            now,
            default_interval_minutes=self._default_interval_minutes(config),
        )

    def _fetch_into_cache(
        self,
        sources: list[NewsSource],
        articles: list[dict],
        config: dict,
        now: datetime,
    ) -> tuple[str, list[str]]:
        errors: list[str] = []
        fresh: list[dict] = []
        result = None
        fetch_exception: Exception | None = None
        if sources:
            try:
                validators = {
                    source.id: self.health.conditional_headers(source.id)
                    for source in sources
                }
                result = self.fetcher(sources, state=validators, now=now)
            except Exception as exc:  # noqa: BLE001 - offline is a normal state
                fetch_exception = exc
                errors = [f"News sources unavailable: {exc}"]

        if isinstance(result, FetchResult):
            fresh = list(result.articles)
            errors = list(result.errors)
            outcomes = list(result.outcomes)
        elif isinstance(result, list):
            fresh = [item for item in result if isinstance(item, dict)]
            outcomes = []
        else:
            outcomes = []

        default_interval = self._default_interval_minutes(config)
        records: list[tuple[SourceFetchOutcome, int]] = []
        if outcomes:
            for outcome in outcomes:
                source = next(
                    (item for item in sources if item.id == outcome.source_id), None
                )
                interval = (
                    self.health.interval_minutes(source, default_interval)
                    if source is not None
                    else default_interval
                )
                records.append((outcome, interval))
        elif sources and fetch_exception is not None:
            # The fetcher raised before any per-source outcome existed, so
            # every attempted source failed this pass.
            for source in sources:
                records.append(
                    (
                        SourceFetchOutcome(
                            source.id,
                            source.name,
                            "failed",
                            error=f"{type(fetch_exception).__name__}: {fetch_exception}",
                        ),
                        self.health.interval_minutes(source, default_interval),
                    )
                )

        # Persist the articles before the health snapshot. If the process dies
        # in between, the briefing can still use the fresh articles; the health
        # file is only an optimisation. The reverse order could mark a source
        # successful while losing the articles it returned.
        merged = merge_article_cache(articles, fresh, now=now)
        if not self.store.save_articles(merged):
            # Never advance ETag/Last-Modified when the articles themselves did
            # not reach disk. A later 304 would permanently hide the loss.
            for outcome, interval in records:
                failed = outcome
                if outcome.ok:
                    failed = SourceFetchOutcome(
                        outcome.source_id,
                        outcome.source_name,
                        "failed",
                        error="collected articles could not be saved",
                    )
                self.health.record(failed, now=now, interval_minutes=interval)
            self.health.save()
            self.store.update_config(
                last_fetch=now.astimezone(timezone.utc).isoformat()
            )
            return "failed", errors + [
                "Collected articles could not be saved; they will be fetched again."
            ]

        for outcome, interval in records:
            self.health.record(outcome, now=now, interval_minutes=interval)
        self.health.save()

        # Record the attempt even when every feed failed, so a dead network
        # does not trigger a retry storm on every window repaint. Per-source
        # scheduling is authoritative; this remains for compatibility.
        self.store.update_config(last_fetch=now.astimezone(timezone.utc).isoformat())

        if not fresh:
            # Unchanged feeds (304) are a successful pass even though they
            # return no new articles; the cached articles remain valid.
            if int(getattr(result, "not_modified", 0) or 0) and not errors:
                return "ok", errors
            return "failed", errors
        return ("partial" if errors else "ok"), errors

    def _meta(
        self,
        goals: GoalSignal,
        tasks: TaskSignal,
        articles: list[dict],
        sources: list[NewsSource],
        errors: list[str],
        fetch_state: str,
    ) -> dict:
        try:
            llm_available = bool(getattr(self.summarizer, "llm_available", lambda: False)())
        except Exception:
            llm_available = False
        return {
            "goals": goals.has_goals,
            "goal_count": len(goals.goals),
            "goal_error": goals.error,
            "tasks": tasks.available,
            "task_count": len(tasks.tasks),
            "llm": llm_available,
            "sources_total": len(sources),
            "sources_failed": len(errors),
            "fetch_state": fetch_state,
            "articles_considered": len(articles),
        }

    def _state(
        self,
        state: str,
        now: datetime,
        *,
        warnings: list[str] | None = None,
        meta: dict | None = None,
    ) -> dict:
        return {
            "date": now.date().isoformat(),
            "generated_at": now.isoformat(),
            "state": state,
            "sections": {key: [] for key in _EMPTY_SECTIONS},
            "blocks": {key: [] for key in BLOCKS},
            "warnings": list(warnings or []),
            "meta": meta or {
                "goals": False,
                "goal_count": 0,
                "goal_error": None,
                "tasks": False,
                "task_count": 0,
                "llm": False,
                "sources_total": len(self.all_sources()),
                "sources_failed": 0,
                "fetch_state": "none",
                "articles_considered": 0,
            },
        }


_service: BriefingService | None = None
_service_lock = threading.Lock()


def get_intel_service() -> BriefingService:
    """Return the process-wide service so the GUI and scheduler share a cache."""
    global _service
    with _service_lock:
        if _service is None:
            _service = BriefingService()
        return _service
