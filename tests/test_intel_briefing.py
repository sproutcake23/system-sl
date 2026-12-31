"""End-to-end tests for Daily Intel briefing generation."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from system_sl.intel.briefing import BriefingService
from system_sl.intel.sources import FetchResult, SourceFetchOutcome
from system_sl.intel.storage import IntelStore
from tests.intel_fixtures import (
    NOW,
    SOURCE,
    FakeFetcher,
    FakeSummarizer,
    default_articles,
    make_article,
    bag_embed,
    write_goals,
    write_tasks,
)


class BriefingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = IntelStore(self.root)
        self.goals_path = self.root / "goals.json"
        self.tasks_path = self.root / "tasks.json"
        self.completed_path = self.root / "completed_tasks.json"
        self.tasks_path.write_text("[]", encoding="utf-8")
        self.completed_path.write_text("[]", encoding="utf-8")
        self.store.update_config(enabled=True, ai_summaries=True, extract_full_articles=False)

    def service(self, fetcher=None, summarizer=None, **kwargs):
        return BriefingService(
            self.store,
            fetcher=fetcher or FakeFetcher(default_articles()),
            summarizer=summarizer or FakeSummarizer(),
            now=lambda: NOW,
            goals_path=str(self.goals_path),
            tasks_path=str(self.tasks_path),
            embed_fn=bag_embed,
            completed_path=str(self.completed_path),
            sources=(SOURCE,),
            **kwargs,
        )

    def all_ids(self, briefing):
        return [
            entry["article"]["id"]
            for entries in briefing["sections"].values()
            for entry in entries
        ]

    def test_both_goals_and_tasks(self):
        write_goals(self.goals_path)
        write_tasks(self.tasks_path)
        briefing = self.service().refresh(force=True)
        self.assertEqual(briefing["state"], "ok")
        self.assertGreater(len(briefing["sections"]["goals"]), 0)
        self.assertGreater(len(briefing["sections"]["tasks"]), 0)
        self.assertGreater(len(briefing["sections"]["general"]), 0)
        self.assertLessEqual(len(self.all_ids(briefing)), 9)
        self.assertTrue(briefing["meta"]["goals"])
        self.assertTrue(briefing["meta"]["tasks"])

    def test_goals_only(self):
        write_goals(self.goals_path)
        briefing = self.service().refresh(force=True)
        self.assertGreater(len(briefing["sections"]["goals"]), 0)
        self.assertEqual(len(briefing["sections"]["tasks"]), 0)
        self.assertGreater(len(briefing["sections"]["general"]), 0)
        self.assertFalse(briefing["meta"]["tasks"])

    def test_legacy_empty_persona_is_ignored_with_goal_system(self):
        # Current app installs have persona.json = {} while goals live in goals.json.
        (self.root / "persona.json").write_text("{}", encoding="utf-8")
        write_goals(self.goals_path)
        write_tasks(self.tasks_path)
        briefing = self.service().refresh(force=True)
        self.assertEqual(briefing["state"], "ok")
        self.assertTrue(briefing["meta"]["goals"])
        self.assertFalse(
            any("Player Profile" in warning or "could not be read" in warning for warning in briefing["warnings"])
        )

    def test_unreadable_goals_warns_and_falls_back(self):
        self.goals_path.write_text("{not json", encoding="utf-8")
        briefing = self.service().refresh(force=True)
        self.assertEqual(briefing["state"], "ok")
        self.assertTrue(any("goals could not be read" in warning for warning in briefing["warnings"]))
        self.assertGreater(len(briefing["sections"]["general"]), 0)

    def test_tasks_only(self):
        write_tasks(self.tasks_path)
        briefing = self.service().refresh(force=True)
        self.assertEqual(len(briefing["sections"]["goals"]), 0)
        self.assertGreater(len(briefing["sections"]["tasks"]), 0)
        self.assertGreater(len(briefing["sections"]["general"]), 0)
        self.assertFalse(briefing["meta"]["goals"])

    def test_neither_goals_nor_tasks(self):
        briefing = self.service().refresh(force=True)
        self.assertEqual(briefing["state"], "ok")
        self.assertEqual(len(briefing["sections"]["goals"]), 0)
        self.assertEqual(len(briefing["sections"]["tasks"]), 0)
        self.assertGreater(len(briefing["sections"]["general"]), 0)
        self.assertFalse(briefing["meta"]["goals"])
        self.assertFalse(briefing["meta"]["tasks"])

    def test_single_goal_still_works(self):
        write_goals(self.goals_path, [("Python AI", 3)])
        briefing = self.service().refresh(force=True)
        self.assertTrue(briefing["meta"]["goals"])
        self.assertEqual(briefing["meta"]["goal_count"], 1)
        self.assertEqual(briefing["state"], "ok")

    def test_all_tasks_completed(self):
        write_goals(self.goals_path)
        write_tasks(self.tasks_path, [])
        self.completed_path.write_text(
            '[{"title": "Build an AI chatbot", "completed_at": "2026-11-11"}]',
            encoding="utf-8",
        )
        briefing = self.service().refresh(force=True)
        self.assertEqual(len(briefing["sections"]["tasks"]), 0)
        self.assertFalse(briefing["meta"]["tasks"])

    def test_expired_tasks_are_ignored(self):
        write_goals(self.goals_path)
        expired = (NOW - timedelta(days=90)).date().isoformat()
        self.tasks_path.write_text(
            f'[{{"title": "Build an AI chatbot", "deadline": "{expired}", "category": "general"}}]',
            encoding="utf-8",
        )
        briefing = self.service().refresh(force=True)
        self.assertEqual(len(briefing["sections"]["tasks"]), 0)
        self.assertFalse(briefing["meta"]["tasks"])

    def test_overdue_task_still_counts_as_active(self):
        write_goals(self.goals_path)
        overdue = (NOW - timedelta(days=3)).date().isoformat()
        self.tasks_path.write_text(
            f'[{{"title": "Build an AI chatbot", "deadline": "{overdue}", "category": "general"}}]',
            encoding="utf-8",
        )
        briefing = self.service().refresh(force=True)
        self.assertTrue(briefing["meta"]["tasks"])
        self.assertEqual(briefing["meta"]["task_count"], 1)

    def test_no_relevant_news_falls_back_to_general(self):
        write_goals(self.goals_path)
        gardening = [
            make_article("g1", "Autumn gardening guide", "Plant bulbs before winter.", "General Technology"),
            make_article("g2", "Community garden opens", "A new garden opens downtown.", "General Technology"),
        ]
        briefing = self.service(FakeFetcher(gardening)).refresh(force=True)
        self.assertEqual(len(briefing["sections"]["goals"]), 0)
        self.assertGreater(len(briefing["sections"]["general"]), 0)

    def test_plan_sources_uses_active_goals(self):
        write_goals(self.goals_path)
        seen = []

        def llm(prompt):
            seen.append(prompt)
            return '{"domains": [{"domain": "newblog.example", "reason": "AI", "goal": "Python AI"}]}'

        def discover(url):
            return {
                "url": "https://newblog.example/feed.xml",
                "homepage": "https://newblog.example",
                "title": "New Blog",
                "item_count": 2,
            }

        service = self.service()
        plan = service.plan_sources(force=True, llm_invoke=llm, discover_fn=discover)
        self.assertTrue(seen)
        self.assertIn("Python AI machine learning", seen[0])
        self.assertEqual(plan["domains"][0]["domain"], "newblog.example")
        self.assertEqual(plan["domains"][0]["payload"]["url"], "https://newblog.example/feed.xml")

    def test_sources_fail_uses_cache(self):
        cached = default_articles()[:3]
        self.store.save_articles(cached)
        fetcher = FakeFetcher(articles=[], errors=["Test Source: connection refused"])
        briefing = self.service(fetcher).refresh(force=True)
        self.assertEqual(briefing["state"], "offline")
        self.assertGreater(len(briefing["sections"]["general"]), 0)
        self.assertTrue(any("unavailable" in warning.lower() or "Test Source" in warning for warning in briefing["warnings"]))

    def test_internet_unavailable_with_cached_briefing(self):
        cached = {
            "date": "2026-11-12",
            "generated_at": "2026-11-12T07:00:00+00:00",
            "state": "ok",
            "sections": {"goals": [], "tasks": [], "general": [{"article": {"id": "x", "title": "Cached"}}]},
            "warnings": [],
            "meta": {},
        }
        self.store.save_briefing(cached)
        fetcher = FakeFetcher(exc=ConnectionError("offline"))
        briefing = self.service(fetcher).refresh(force=False)
        self.assertEqual(fetcher.calls, 0)
        self.assertEqual(briefing["generated_at"], cached["generated_at"])

        forced = self.service(fetcher).refresh(force=True)
        self.assertEqual(forced["generated_at"], cached["generated_at"])
        self.assertTrue(forced["warnings"])

    def test_no_cache_and_no_internet_returns_empty(self):
        fetcher = FakeFetcher(exc=ConnectionError("offline"))
        briefing = self.service(fetcher).refresh(force=True)
        self.assertEqual(briefing["state"], "empty")
        self.assertEqual(self.all_ids(briefing), [])

    def test_llm_failure_uses_fallback(self):
        write_goals(self.goals_path)
        briefing = self.service(summarizer=FakeSummarizer(fail=True)).refresh(force=True)
        entries = [entry for entries in briefing["sections"].values() for entry in entries]
        self.assertTrue(entries)
        for entry in entries:
            self.assertEqual(entry["summary"]["generated_by"], "fallback")
            self.assertTrue(entry["summary"]["what_happened"])

    def test_duplicate_articles_are_collected_once(self):
        first = make_article("p1", "AI model released", "A new model.", "AI & Machine Learning")
        second = make_article("p2", "AI model released", "A new model with more detail.", "AI & Machine Learning")
        first.pop("id")
        second.pop("id")
        second["url"] = "https://example.com/p1?utm_source=feed"
        briefing = self.service(FakeFetcher([first, second])).refresh(force=True)
        self.assertEqual(len(self.store.load_articles()), 1)
        self.assertLessEqual(len(self.all_ids(briefing)), 1)

    def test_cached_briefing_avoids_network(self):
        fetcher = FakeFetcher(default_articles())
        service = self.service(fetcher)
        first = service.refresh(force=True)
        second = service.refresh(force=False)
        self.assertEqual(fetcher.calls, 1)
        self.assertEqual(first["generated_at"], second["generated_at"])

    def test_generation_twice_keeps_one_briefing(self):
        service = self.service()
        service.refresh(force=True)
        service.refresh(force=True)
        self.assertEqual(list(self.store.load_briefings()), ["2026-11-12"])

    def test_disabled_daily_intel(self):
        service = self.service()
        service.set_enabled(False)
        fetcher = FakeFetcher(default_articles())
        service.fetcher = fetcher
        briefing = service.refresh(force=True)
        self.assertEqual(briefing["state"], "disabled")
        self.assertEqual(fetcher.calls, 0)

    def test_feedback_is_saved_and_influences_next_briefing(self):
        service = self.service()
        briefing = service.refresh(force=True)
        target = self.all_ids(briefing)[0]
        topic = next(
            entry["article"]["category"]
            for entries in briefing["sections"].values()
            for entry in entries
            if entry["article"]["id"] == target
        )
        service.record_feedback(target, "dislike", topic=topic)
        self.assertTrue(service.feedback_state(target)["disliked"])

        refreshed = service.refresh(force=True)
        self.assertNotIn(target, self.all_ids(refreshed))

        service.record_feedback(target, "save")
        self.assertTrue(service.feedback_state(target)["saved"])
        service.reset_preferences()
        self.assertEqual(service.feedback_state(target), {})
        self.assertEqual(service.get_config()["preferred_topics"], [])

    def test_topic_preferences_and_source_toggles_persist(self):
        service = self.service()
        service.set_preferred_topics(["AI & Machine Learning"])
        self.assertEqual(service.get_config()["preferred_topics"], ["AI & Machine Learning"])
        service.set_source_enabled(SOURCE.id, False)
        self.assertFalse(service.source_catalog()[0]["enabled"])
        service.set_source_enabled(SOURCE.id, True)
        self.assertTrue(service.source_catalog()[0]["enabled"])

    def test_failed_article_save_does_not_advance_validators(self):
        class ValidatorFetcher:
            def __call__(self, sources, *, state=None, now=None):
                return FetchResult(
                    articles=default_articles(),
                    errors=[],
                    attempted=len(sources),
                    succeeded=len(sources),
                    outcomes=[
                        SourceFetchOutcome(
                            source.id,
                            source.name,
                            "ok",
                            etag='"v1"',
                            last_modified="Wed, 11 Nov 2026 10:00:00 GMT",
                        )
                        for source in sources
                    ],
                )

        service = self.service(ValidatorFetcher())
        self.store.save_articles = lambda articles: False
        briefing = service.refresh(force=True)

        self.assertEqual(briefing["state"], "empty")
        health = self.store.load_source_state()[SOURCE.id]
        self.assertFalse(health.get("etag"))
        self.assertFalse(health.get("last_modified"))
        self.assertGreaterEqual(int(health.get("consecutive_failures") or 0), 1)
        self.assertEqual(self.store.load_articles(), [])

    def test_background_fetch_keeps_a_concurrent_settings_change(self):
        store = self.store

        class MutatingFetcher:
            def __call__(self, sources, *, state=None, now=None):
                store.update_config(preferred_topics=["Space"])
                store.update_config(ai_summaries=False)
                return FetchResult(
                    articles=default_articles(),
                    errors=[],
                    attempted=len(sources),
                    succeeded=len(sources),
                    outcomes=[
                        SourceFetchOutcome(source.id, source.name, "ok")
                        for source in sources
                    ],
                )

        service = self.service(MutatingFetcher())
        service.refresh(force=True)

        config = store.load_config()
        self.assertEqual(config["preferred_topics"], ["Space"])
        self.assertFalse(config["ai_summaries"])
        self.assertTrue(config["enabled"])
        self.assertTrue(config.get("last_fetch"))

    def test_changed_url_drops_stale_validators(self):
        from system_sl.intel.registry import SourceRegistry

        registry = SourceRegistry(self.store, defaults=(SOURCE,))
        service = BriefingService(
            self.store,
            fetcher=FakeFetcher([]),
            summarizer=FakeSummarizer(),
            now=lambda: NOW,
            registry=registry,
        )
        self.store.save_source_state(
            {
                SOURCE.id: {
                    "source_id": SOURCE.id,
                    "etag": '"old"',
                    "last_modified": "Wed, 11 Nov 2026 10:00:00 GMT",
                    "next_attempt": "2030-01-01T00:00:00+00:00",
                }
            }
        )
        service.update_source(SOURCE.id, {"url": "https://example.com/new-feed"})

        health = self.store.load_source_state().get(SOURCE.id) or {}
        self.assertFalse(health.get("etag"))
        self.assertFalse(health.get("last_modified"))

    def test_shortened_interval_clears_the_old_next_attempt(self):
        from system_sl.intel.registry import SourceRegistry

        registry = SourceRegistry(self.store, defaults=(SOURCE,))
        service = BriefingService(
            self.store,
            fetcher=FakeFetcher([]),
            summarizer=FakeSummarizer(),
            now=lambda: NOW,
            registry=registry,
        )
        self.store.save_source_state(
            {
                SOURCE.id: {
                    "source_id": SOURCE.id,
                    "next_attempt": "2030-01-01T00:00:00+00:00",
                }
            }
        )
        service.update_source(SOURCE.id, {"interval_minutes": 30})

        health = self.store.load_source_state().get(SOURCE.id) or {}
        self.assertIsNone(health.get("next_attempt"))

    def test_collect_if_due_refreshes_cache_without_briefing(self):
        fetcher = FakeFetcher(default_articles())
        service = self.service(fetcher)
        self.assertTrue(service.collect_if_due())
        self.assertEqual(fetcher.calls, 1)
        self.assertEqual(len(self.store.load_articles()), len(default_articles()))
        self.assertIsNone(self.store.get_briefing("2026-11-12"))

        # The interval has not elapsed yet, so a second pass is a no-op.
        self.assertFalse(service.collect_if_due())
        self.assertEqual(fetcher.calls, 1)

        service.set_enabled(False)
        self.assertFalse(service.collect_if_due())

    def test_collect_if_due_skips_network_when_disallowed(self):
        fetcher = FakeFetcher(default_articles())
        service = self.service(fetcher)
        self.assertFalse(service.collect_if_due(allow_network=False))
        self.assertEqual(fetcher.calls, 0)


if __name__ == "__main__":
    unittest.main()
