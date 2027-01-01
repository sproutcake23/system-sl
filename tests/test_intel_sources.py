"""Tests for feed discovery, goal source planning and suggestions."""

from __future__ import annotations

import unittest

from system_sl.intel.feed_discovery import discover_feed
from system_sl.intel.semantics import GoalItem, GoalSignal
from system_sl.intel.source_planner import plan_goal_sources
from system_sl.intel.sources import NewsSource
from system_sl.intel.suggestions import expert_suggestions, suggest_source

FEED_XML = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Example Feed</title>
<item><title>Hello world</title><link>https://example.com/post-1</link>
<description>An article</description></item></channel></rss>"""

PAGE_HTML = b"""<html><head><title>Example Site</title>
<link rel="alternate" type="application/rss+xml" title="Feed" href="/feed.xml">
</head><body>hi</body></html>"""


def fake_fetcher(responses):
    def fetch(url):
        value = responses.get(url)
        if value is None:
            return 404, "text/html", b""
        return value

    return fetch


class FeedDiscoveryTests(unittest.TestCase):
    def test_discovers_alternate_link(self):
        responses = {
            "https://example.com": (200, "text/html", PAGE_HTML),
            "https://example.com/feed.xml": (200, "application/rss+xml", FEED_XML),
        }
        result = discover_feed(
            "https://example.com",
            fetcher=fake_fetcher(responses),
            guard=lambda url: True,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["url"], "https://example.com/feed.xml")
        self.assertEqual(result["item_count"], 1)
        self.assertEqual(result["title"], "Example Feed")

    def test_direct_feed_url(self):
        responses = {"https://example.com/rss.xml": (200, "application/rss+xml", FEED_XML)}
        result = discover_feed(
            "https://example.com/rss.xml",
            fetcher=fake_fetcher(responses),
            guard=lambda url: True,
        )
        self.assertEqual(result["url"], "https://example.com/rss.xml")

    def test_guard_blocks_private_targets(self):
        called = []
        result = discover_feed(
            "https://internal.example",
            fetcher=lambda url: called.append(url) or (200, "application/rss+xml", FEED_XML),
            guard=lambda url: False,
        )
        self.assertIsNone(result)
        self.assertEqual(called, [])

    def test_non_feed_returns_none(self):
        responses = {"https://example.com": (200, "text/html", b"<html><body>nothing</body></html>")}
        result = discover_feed(
            "https://example.com",
            fetcher=fake_fetcher(responses),
            guard=lambda url: True,
        )
        self.assertIsNone(result)


class PlannerTests(unittest.TestCase):
    def signal(self):
        return GoalSignal(
            available=True,
            goals=[GoalItem("Learn machine learning research", [0.1, 0.2], 1.0, "goal", "g1")],
            tasks=[GoalItem("Build a compiler", [0.2, 0.1], 1.0, "task", "t1")],
        )

    def test_plan_parses_llm_json_and_discovers_feed(self):
        existing = [NewsSource("a", "Existing", "https://existing.com/feed", "https://existing.com", "Tech", 80)]

        def llm(prompt):
            self.assertIn("Learn machine learning research", prompt)
            return (
                '```json\n{"domains": ['
                '{"domain": "newblog.com", "reason": "ML research", "goal": "Learn machine learning"},'
                '{"domain": "existing.com", "reason": "dup", "goal": "x"},'
                '{"domain": "no-feed.com", "reason": "none", "goal": "x"}'
                "]}\n```"
            )

        def discover(url):
            if "newblog.com" in url:
                return {
                    "url": "https://newblog.com/feed.xml",
                    "homepage": "https://newblog.com",
                    "title": "New Blog",
                    "item_count": 5,
                }
            return None

        result = plan_goal_sources(
            self.signal(),
            ["machine learning"],
            existing,
            llm_invoke=llm,
            discover_fn=discover,
        )
        self.assertEqual(len(result["domains"]), 2)
        first = result["domains"][0]
        self.assertEqual(first["feed_url"], "https://newblog.com/feed.xml")
        self.assertEqual(first["payload"]["name"], "New Blog")
        self.assertIsNone(result["domains"][1]["payload"])

    def test_no_llm_without_consent(self):
        result = plan_goal_sources(
            self.signal(),
            [],
            [],
            discover_fn=lambda url: None,
        )
        self.assertEqual(result["domains"], [])
        self.assertEqual(result["skipped"], "remote_consent_required")


class SuggestionTests(unittest.TestCase):
    def test_expert_suggestions_mark_installed(self):
        existing = [
            NewsSource(
                "hn", "Hacker News", "https://hnrss.org/frontpage",
                "https://news.ycombinator.com", "Software", 72,
            )
        ]
        picks = expert_suggestions(existing, None)
        hacker = next(item for item in picks if item["name"] == "Hacker News")
        self.assertTrue(hacker["installed"])
        self.assertTrue(any(not item["installed"] for item in picks))

    def test_suggest_by_name_uses_catalog(self):
        result = suggest_source("Hacker News")
        self.assertIsNotNone(result)
        self.assertEqual(result["via"], "expert_pick")
        self.assertEqual(result["payload"]["url"], "https://hnrss.org/frontpage")

    def test_suggest_by_domain_uses_discovery(self):
        result = suggest_source(
            "https://newblog.com",
            discover_fn=lambda url: {
                "url": "https://newblog.com/feed.xml",
                "homepage": "https://newblog.com",
                "title": "New Blog",
                "item_count": 3,
            },
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["payload"]["url"], "https://newblog.com/feed.xml")

    def test_unresolvable_returns_none(self):
        result = suggest_source("Some Unknown Publication")
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
