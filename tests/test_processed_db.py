"""Tests for the derived processed-DB prototype (sources are read-only)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from system_sl.processing.builder import build_processed_db, search_resources, top_rankings


def _write(path: Path, payload) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


class ProcessedDbTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Path(self.temp.name) / "config"
        self.cfg.mkdir()
        self.db = Path(self.temp.name) / "processed.db"
        _write(self.cfg / "tasks.json", [
            {
                "id": "t1", "title": "Learn Docker", "goal_id": "g1",
                "goal_match_score": 0.82, "goal_source": "auto",
                "category": "study", "deadline": None, "vector": [1.0, 0.0],
            }
        ])
        _write(self.cfg / "goals.json", {
            "model_name": "fake",
            "goals": [{"id": "g1", "text": "Learn Docker", "impact": 5, "vector": [1.0, 0.0]}],
        })
        _write(self.cfg / "prioritize.json", {
            "all_tasks_ranked": [
                {"id": "t1", "title": "Learn Docker", "quadrant": "Q1", "rank": 1,
                 "score": 75.0, "importance": 80.0, "urgency": 70.0, "goal_id": "g1"}
            ]
        })
        _write(self.cfg / "intel_articles.json", {
            "version": 1,
            "articles": [
                {"id": "a1", "title": "Docker containers guide", "category": "Software & Developer Tools",
                 "source_id": "src1", "source_name": "Test Source", "reliability": 90,
                 "url": "https://example.com/a1", "published_at": "2026-12-01T00:00:00+00:00",
                 "description": "All about containers."},
                {"id": "a2", "title": "Gardening in autumn", "category": "General Technology",
                 "source_id": "src1", "source_name": "Test Source", "reliability": 80,
                 "url": "https://example.com/a2", "published_at": "2026-12-01T00:00:00+00:00",
                 "description": "Plant bulbs."},
            ],
        })
        _write(self.cfg / "intel_content.json", {
            "version": 1,
            "articles": {"a1": {"text": "Deep dive into Docker containers and images.", "status": "full"}},
        })
        _write(self.cfg / "intel_briefings.json", {
            "version": 1,
            "briefings": {
                "2026-12-01": {
                    "date": "2026-12-01",
                    "sections": {
                        "tasks": [
                            {"article": {"id": "a1"}, "score": {"R": 88.0, "T": 70.0, "reasons": ["Related to your quest"]}}
                        ],
                        "general": [],
                    },
                }
            },
        })

    def test_build_populates_tables_and_fts(self):
        before = (self.cfg / "tasks.json").read_bytes()
        stats = build_processed_db(self.cfg, self.db)
        self.assertEqual(stats["rankings"], 1)
        self.assertEqual(stats["goal_matches"], 1)
        self.assertEqual(stats["resources"], 2)
        self.assertEqual(stats["briefing_items"], 1)
        self.assertEqual(stats["embeddings"], 2)  # stored goal+task vectors only

        self.assertEqual(top_rankings(self.db)[0]["quadrant"], "Q1")
        hits = search_resources(self.db, "Docker")
        self.assertEqual([h["article_id"] for h in hits], ["a1"])
        self.assertEqual((self.cfg / "tasks.json").read_bytes(), before, "sources must be read-only")

        conn = sqlite3.connect(self.db)
        try:
            meta = dict(conn.execute("SELECT key, value FROM build_meta").fetchall())
            self.assertEqual(meta["schema_version"], "1")
            self.assertEqual(meta["latest_briefing_date"], "2026-12-01")
        finally:
            conn.close()

    def test_rebuild_is_idempotent(self):
        first = build_processed_db(self.cfg, self.db)
        second = build_processed_db(self.cfg, self.db)
        for key in ("rankings", "goal_matches", "embeddings", "resources", "briefing_items"):
            self.assertEqual(first[key], second[key], key)

    def test_fake_embedder_creates_resource_goal_links(self):
        def fake_embed(text: str):
            return [1.0, 0.0] if "Docker" in text else [0.0, 1.0]

        stats = build_processed_db(self.cfg, self.db, embedder=fake_embed)
        self.assertGreaterEqual(stats["resource_goal_links"], 1)
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(
                "SELECT article_id, goal_id FROM resource_goal_links"
            ).fetchall()
            self.assertIn(("a1", "g1"), rows)
        finally:
            conn.close()

    def test_missing_sources_builds_empty_db(self):
        empty = Path(self.temp.name) / "empty"
        empty.mkdir()
        stats = build_processed_db(empty, self.db)
        self.assertEqual(stats["resources"], 0)
        self.assertEqual(stats["rankings"], 0)
        self.assertTrue(self.db.is_file())


if __name__ == "__main__":
    unittest.main()