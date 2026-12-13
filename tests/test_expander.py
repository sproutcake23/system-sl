"""Tests for short-form expansion: dictionary first, ask-don't-guess after."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from system_sl.processing.builder import build_processed_db, pending_clarifications, record_user_alias
from system_sl.processing.expander import expand_title


class DictionaryExpansionTests(unittest.TestCase):
    def test_dictionary_expansions(self):
        cases = [
            ("do DSA daily", "data structures and algorithms"),
            ("train ML models", "machine learning"),
            ("study DL models", "deep learning"),
            ("DBMS joins practice", "database management systems"),
            ("revise OS scheduling", "operating system"),
            ("CN practical file", "computer networks"),
            ("COA formula sheet", "computer organization and architecture"),
            ("OOPs concepts revision", "object-oriented programming"),
            ("stats probability practice", "statistics"),
            ("work on the NLP project", "natural language processing"),
            ("algos daily", "algorithms"),
            ("probablity practice", "probability"),
            ("machin learning project", "machine learning"),
            ("study DBMS unit 3 exprss", "expressions"),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                result = expand_title(title)
                self.assertEqual(result.status, "expanded")
                self.assertEqual(result.source, "dictionary")
                self.assertIn(expected, result.expanded.lower())

    def test_ambiguous_asks_not_guesses(self):
        cases = [
            ("imp topics revision", "imp", "important"),
            ("pyq practice", "pyq", "previous year questions"),
            ("do leetcode daily", "leetcode", "data structures"),
        ]
        for title, token, option_hint in cases:
            with self.subTest(title=title):
                result = expand_title(title)
                self.assertTrue(result.needs_clarification)
                self.assertEqual(result.expanded, result.original)
                self.assertIn(token, result.question.lower())
                self.assertTrue(any(option_hint in o.lower() for o in result.options), result.options)

    def test_cv_context_rules(self):
        resume = expand_title("make CV for placements")
        self.assertEqual(resume.status, "expanded")
        self.assertEqual(resume.source, "dictionary_context")
        self.assertIn("resume", resume.expanded.lower())

        vision = expand_title("CV model training")
        self.assertEqual(vision.status, "expanded")
        self.assertIn("computer vision", vision.expanded.lower())

        bare = expand_title("revise CV")
        self.assertTrue(bare.needs_clarification)
        joined = " ".join(bare.options).lower()
        self.assertIn("resume", joined)
        self.assertIn("computer vision", joined)

    def test_user_alias_wins(self):
        result = expand_title("pyq practice", {"pyq": "previous year questions"})
        self.assertEqual(result.status, "expanded")
        self.assertEqual(result.source, "user_alias")
        self.assertIn("previous year questions", result.expanded.lower())

    def test_plain_title_unchanged(self):
        result = expand_title("buy milk")
        self.assertEqual(result.status, "unchanged")
        self.assertEqual(result.expanded, result.original)


class BuilderIntegrationTests(unittest.TestCase):
    def _write_config(self, cfg: Path) -> None:
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "tasks.json").write_text(json.dumps([
            {"id": "t1", "title": "do DSA daily"},
            {"id": "t2", "title": "pyq practice"},
        ]), encoding="utf-8")
        (cfg / "goals.json").write_text(json.dumps({
            "goals": [{"id": "g1", "text": "Master data structures and algorithms", "impact": 5}]
        }), encoding="utf-8")
        (cfg / "prioritize.json").write_text(json.dumps({"all_tasks_ranked": []}), encoding="utf-8")

    def test_expansions_stored_and_alias_learned(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            self._write_config(cfg)
            db = Path(td) / "processed.db"

            def fake_embed(text):
                low = text.lower()
                return [1.0, 0.0] if ("data structures" in low or "previous year" in low) else [0.0, 1.0]

            stats = build_processed_db(cfg, db, embedder=fake_embed)
            self.assertEqual(stats["expansions"], 3)
            self.assertEqual(stats["pending_clarifications"], 1)

            pending = pending_clarifications(db)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["entity_id"], "t2")
            self.assertIn("pyq", pending[0]["question"].lower())

            conn = sqlite3.connect(db)
            try:
                row = conn.execute(
                    "SELECT expanded_text, status FROM expansions WHERE entity_id = 't1'"
                ).fetchone()
                self.assertEqual(row[1], "expanded")
                self.assertIn("data structures and algorithms", row[0].lower())
            finally:
                conn.close()

            record_user_alias(db, "pyq", "previous year questions")
            build_processed_db(cfg, db, embedder=fake_embed)
            self.assertEqual(pending_clarifications(db), [])
            conn = sqlite3.connect(db)
            try:
                row = conn.execute(
                    "SELECT expanded_text, status, source FROM expansions WHERE entity_id = 't2'"
                ).fetchone()
                self.assertEqual(row[1], "expanded")
                self.assertEqual(row[2], "user_alias")
                self.assertIn("previous year questions", row[0].lower())
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()