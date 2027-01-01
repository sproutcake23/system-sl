"""Tests for the ActivityWatch/browser-history -> notes + index pipeline."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from system_sl.intel.semantics import GoalItem, GoalSignal
from system_sl.knowledge.collector import collect_links
from system_sl.knowledge.pipeline import _format_time, process_links

DIM = 512


def bag_embed(text: str) -> list[float]:
    vector = [0.0] * DIM
    for word in str(text).lower().split():
        word = "".join(ch for ch in word if ch.isalnum())
        if not word or word in {"and", "or", "of", "to", "a", "in", "for", "with", "the", "on"}:
            continue
        vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIM] += 1.0
    norm = sum(value * value for value in vector) ** 0.5
    return [value / norm for value in vector] if norm else vector


class FakePage:
    def __init__(self, title, text, links=()):
        self.title = title
        self.text = text
        self.final_url = ""
        self.links = tuple(links)
        self.error = ""


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.signal = GoalSignal(
            available=True,
            goals=[GoalItem("machine learning research", bag_embed("machine learning research"), 1.0, "goal", "g1")],
        )

    def test_writes_note_connections_and_index(self):
        links = [
            {
                "url": "https://example.com/ml-post",
                "title": "Machine learning research update",
                "first_seen": 1700000000.0,
            },
            {
                "url": "https://example.com/ml-post-2",
                "title": "Machine learning paper",
                "first_seen": 1700000100.0,
            },
        ]
        pages = {
            "https://example.com/ml-post": FakePage(
                "Machine learning research update",
                "machine learning research new paper about neural networks. " * 10,
                links=("https://paper.example/ref",),
            ),
            "https://example.com/ml-post-2": FakePage(
                "Machine learning paper",
                "machine learning research neural networks study. " * 10,
            ),
        }

        def fetch(url):
            return pages[url]

        def llm(prompt):
            self.assertIn("SECURITY", prompt)
            self.assertIn("machine learning research", prompt)
            return "## Summary\nA note about machine learning research.\n\n## Key points\n- Point one\n\n## Why it matters for your goals\nDirectly matches the goal."

        now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        expected = _format_time(now.isoformat())
        result = process_links(
            links=links,
            knowledge_dir=self.root,
            goal_signal=self.signal,
            embed_fn=bag_embed,
            llm_invoke=llm,
            fetch_fn=fetch,
            now=now,
        )
        self.assertEqual(len(result["notes_written"]), 2)
        index = Path(result["index_path"]).read_text(encoding="utf-8")
        self.assertIn("# Knowledge Index", index)
        self.assertIn(f"Last updated: {expected}", index)
        self.assertIn("## Goal", index)
        self.assertIn("notes/example-com-machine-learning-research-update-", index)
        self.assertIn("example.com", index)

        notes = list((self.root / "notes").glob("*.md"))
        self.assertEqual(len(notes), 2)
        note_texts = [path.read_text(encoding="utf-8") for path in notes]
        self.assertTrue(any("## References" in text and "https://example.com/ml-post" in text for text in note_texts))
        self.assertTrue(any("https://paper.example/ref" in text for text in note_texts))
        # The second note connects to the first one.
        self.assertTrue(any("## Connections" in text and "ml-post" in text for text in note_texts))

    def test_incremental_skip_and_rewrite(self):
        link = [{"url": "https://example.com/ml", "title": "Machine learning", "first_seen": 1.0}]
        text = "machine learning research neural networks " * 10

        def fetch(url):
            return FakePage("Machine learning", text)

        kwargs = dict(
            links=link,
            knowledge_dir=self.root,
            goal_signal=self.signal,
            embed_fn=bag_embed,
            llm_invoke=lambda prompt: "## Summary\nSummary text for the note.\n" + "x" * 60,
            fetch_fn=fetch,
            now=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        first = process_links(**kwargs)
        self.assertEqual(len(first["notes_written"]), 1)
        second = process_links(**kwargs)
        self.assertEqual(second["notes_written"], [])
        self.assertEqual(second["skipped"], 1)

        text = "machine learning research neural networks updated content " * 10
        later = datetime(2026, 12, 31, 13, 0, tzinfo=timezone.utc)
        third = process_links(**{**kwargs, "now": later})
        self.assertEqual(len(third["notes_written"]), 1)
        index = Path(third["index_path"]).read_text(encoding="utf-8")
        self.assertIn(f"Last updated: {_format_time(later.isoformat())}", index)

    def test_exploring_link_skipped_unless_enabled(self):
        links = [{"url": "https://example.com/fashion", "title": "Celebrity fashion", "first_seen": 1.0}]

        def fetch(url):
            return FakePage("Celebrity fashion", "celebrity fashion film music album lifestyle " * 10)

        base = dict(
            links=links,
            knowledge_dir=self.root,
            goal_signal=self.signal,
            embed_fn=bag_embed,
            llm_invoke=lambda prompt: "## Summary\nA note body that is long enough to keep. " + "x" * 60,
            fetch_fn=fetch,
        )
        skipped = process_links(**base)
        self.assertEqual(skipped["notes_written"], [])
        self.assertEqual(skipped["skipped"], 1)
        included = process_links(**{**base, "include_exploring": True})
        self.assertEqual(len(included["notes_written"]), 1)
        index = Path(included["index_path"]).read_text(encoding="utf-8")
        self.assertIn("## Exploring", index)

    def test_llm_authored_connections_and_references_are_kept(self):
        links = [
            {"url": "https://example.com/ml-a", "title": "Machine learning research A", "first_seen": 1.0},
            {"url": "https://example.com/ml-b", "title": "Machine learning research B", "first_seen": 2.0},
        ]
        prompts = []

        def fetch(url):
            return FakePage(
                "Machine learning research",
                "machine learning research neural networks " * 10,
                links=("https://paper.example/ref",),
            )

        def llm(prompt):
            prompts.append(prompt)
            return (
                "## Summary\nA clear note about machine learning research and what it means.\n\n"
                "## Key points\n- Point one\n\n"
                "## Why it matters for your goals\nDirectly matches the goal.\n\n"
                "## Connections\n- [Machine learning research A](ml-a.md) — related work.\n\n"
                "## References\n- <https://example.com/ml-a>\n"
            )

        result = process_links(
            links=links,
            knowledge_dir=self.root,
            goal_signal=self.signal,
            embed_fn=bag_embed,
            llm_invoke=llm,
            fetch_fn=fetch,
            now=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(len(result["notes_written"]), 2)
        note_texts = [Path(path).read_text(encoding="utf-8") for path in result["notes_written"]]
        for text in note_texts:
            self.assertEqual(text.count("## Connections"), 1)
            self.assertEqual(text.count("## References"), 1)
            self.assertIn("related work.", text)
        # The prompt gives the model the related note files and site links.
        self.assertTrue(any("SITE LINKS FOUND ON THE PAGE" in prompt for prompt in prompts))
        self.assertTrue(any("https://paper.example/ref" in prompt for prompt in prompts))
        self.assertTrue(any("file:" in prompt and ".md" in prompt for prompt in prompts))

    def test_failed_fetch_recorded(self):
        result = process_links(
            links=[{"url": "https://example.com/broken", "title": "Broken"}],
            knowledge_dir=self.root,
            goal_signal=self.signal,
            embed_fn=bag_embed,
            fetch_fn=lambda url: {"error": "timeout", "text": "", "title": ""},
        )
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["notes_written"], [])


    def test_max_links_zero_means_no_limit(self):
        links = [
            {"url": f"https://example.com/ml-{index}", "title": f"Machine learning research {index}"}
            for index in range(3)
        ]
        result = process_links(
            links=links,
            knowledge_dir=self.root,
            goal_signal=self.signal,
            embed_fn=bag_embed,
            llm_invoke=lambda prompt: "## Summary\nA note body that is long enough to keep. " + "x" * 60,
            fetch_fn=lambda url: FakePage(
                "Machine learning research", "machine learning research neural networks " * 10
            ),
            max_links=0,
        )
        self.assertEqual(result["considered"], 3)
        self.assertEqual(len(result["notes_written"]), 3)


class CollectorTests(unittest.TestCase):
    def test_chromium_history_filtering(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "History"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT)")
            connection.execute(
                "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER)"
            )
            offset = 11_644_473_600
            seen = 1_700_000_000 + offset
            rows = [
                ("https://example.com/a?utm_source=x", "Example A"),
                ("https://example.com/a", "Example A"),
                ("chrome://settings", "Settings"),
                ("http://localhost:8080/x", "Local"),
                ("https://example.com/b", "Example B"),
            ]
            for index, (url, title) in enumerate(rows):
                connection.execute("INSERT INTO urls (id, url, title) VALUES (?, ?, ?)", (index + 1, url, title))
                connection.execute(
                    "INSERT INTO visits (url, visit_time, visit_duration) VALUES (?, ?, ?)",
                    (index + 1, seen * 1_000_000 + index, 5_000_000),
                )
            connection.commit()
            connection.close()

            links = collect_links(
                1_700_000_000 - 10,
                1_700_000_000 + 10,
                chromium_files=[path],
                firefox_files=[],
                include_activitywatch=False,
            )
            urls = {link["url"] for link in links}
            canonical = {link["canonical_url"] for link in links}
            self.assertIn("https://example.com/b", urls)
            self.assertFalse(any(url.startswith("chrome://") for url in urls))
            self.assertFalse(any("localhost" in url for url in urls))
            # utm variant canonicalizes to the same link.
            self.assertEqual(len(links), 2)
            self.assertIn("https://example.com/a", canonical)


if __name__ == "__main__":
    unittest.main()
