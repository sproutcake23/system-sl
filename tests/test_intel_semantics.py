"""Tests for semantic goal/technical classification and block feedback."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from system_sl.intel.semantics import (
    BLOCKS,
    OPPOSITE_BLOCK,
    GoalItem,
    GoalSignal,
    block_preference,
    bump_block,
    classify_article,
    load_goal_signal,
)
from system_sl.intel.storage import IntelStore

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


class SemanticsTests(unittest.TestCase):
    def signal(self):
        goal_vector = bag_embed("machine learning nlp research")
        return GoalSignal(
            available=True,
            goals=[GoalItem("machine learning nlp research", goal_vector, 1.0, "goal", "g1")],
            tasks=[GoalItem("build chatbot software", bag_embed("build chatbot software"), 1.0, "task", "t1")],
        )

    def test_aligned_technical_article(self):
        result = classify_article(
            {
                "title": "New machine learning model for NLP research",
                "description": "software engineering and deep learning",
                "category": "AI & Machine Learning",
            },
            self.signal(),
            embed_fn=bag_embed,
        )
        self.assertEqual(result["alignment"], "aligned")
        self.assertEqual(result["matched_goal"], "machine learning nlp research")
        self.assertTrue(result["is_technical"])
        self.assertEqual(result["block"], "aligned_technical")
        self.assertGreater(result["goal_fit"], 30)

    def test_exploring_nontechnical_article(self):
        result = classify_article(
            {
                "title": "Celebrity fashion film festival",
                "description": "music album and lifestyle news",
                "category": "Culture",
            },
            self.signal(),
            embed_fn=bag_embed,
        )
        self.assertEqual(result["alignment"], "exploring")
        self.assertFalse(result["is_technical"])
        self.assertEqual(result["block"], "exploring_nontechnical")

    def test_lexical_fallback_without_embeddings(self):
        signal = GoalSignal(
            available=True,
            goals=[GoalItem("machine learning research", [], 1.0, "goal", "g1")],
        )
        result = classify_article(
            {
                "title": "Machine learning research update",
                "description": "new paper",
                "category": "AI & Machine Learning",
            },
            signal,
            lexical_only=True,
        )
        self.assertEqual(result["alignment"], "aligned")
        self.assertEqual(result["method"], "lexical")

    def test_no_signal_still_classifies_technicality(self):
        result = classify_article(
            {"title": "Kernel compiler vulnerability", "description": "linux security", "category": ""},
            GoalSignal(),
            lexical_only=True,
        )
        self.assertEqual(result["alignment"], "exploring")
        self.assertTrue(result["is_technical"])

    def test_load_goal_signal_reads_current_goal_file_and_tasks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            goals = root / "goals.json"
            tasks = root / "tasks.json"
            goals.write_text(
                json.dumps(
                    {
                        "model_name": "all-MiniLM-L6-v2",
                        "goals": [
                            {
                                "id": "1",
                                "text": "Learn Rust",
                                "vector": [0.1, 0.2],
                                "impact": 4,
                                "created_at": "2026-12-30",
                            },
                            {
                                "id": "2",
                                "text": "Done thing",
                                "vector": [0.1],
                                "impact": 3,
                                "created_at": "2026-12-30",
                                "status": "completed",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            tasks.write_text(
                json.dumps(
                    [
                        {
                            "id": "t1",
                            "title": "Build CLI",
                            "vector": [0.3, 0.4],
                            "goal_id": "1",
                        },
                        {
                            "id": "t2",
                            "title": "Old finished task",
                            "status": "completed",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            signal = load_goal_signal(goals_path=goals, tasks_path=tasks)
            self.assertTrue(signal.available)
            self.assertIsNone(signal.error)
            self.assertEqual([item.text for item in signal.goals], ["Learn Rust"])
            self.assertEqual(signal.goals[0].weight, 4 / 3)
            self.assertEqual([item.text for item in signal.tasks], ["Build CLI"])
            self.assertEqual(signal.tasks[0].vector, [0.3, 0.4])
            self.assertIn("rust", signal.keywords)

    def test_goal_model_mismatch_keeps_goal_text_and_drops_vectors(self):
        with tempfile.TemporaryDirectory() as temp:
            goals = Path(temp) / "goals.json"
            goals.write_text(
                json.dumps(
                    {
                        "model_name": "some-other-model",
                        "goals": [
                            {
                                "id": "1",
                                "text": "Learn Rust",
                                "vector": [0.1, 0.2],
                                "impact": 4,
                                "created_at": "2026-12-30",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            signal = load_goal_signal(goals_path=goals)
            self.assertEqual(signal.error, "model_mismatch")
            self.assertEqual([item.text for item in signal.goals], ["Learn Rust"])
            self.assertEqual(signal.goals[0].vector, [])

    def test_unreadable_goal_file_reports_error(self):
        with tempfile.TemporaryDirectory() as temp:
            goals = Path(temp) / "goals.json"
            goals.write_text("{broken", encoding="utf-8")
            signal = load_goal_signal(goals_path=goals)
            self.assertEqual(signal.error, "unreadable")
            self.assertFalse(signal.available)

    def test_block_bounds_and_opposites(self):
        feedback = {"blocks": {}}
        bump_block(feedback, "aligned_technical", 1.0)
        self.assertEqual(block_preference(feedback, "aligned_technical"), 1.0)
        for _ in range(20):
            bump_block(feedback, "aligned_technical", 1.0)
        self.assertEqual(block_preference(feedback, "aligned_technical"), 5.0)
        for block in BLOCKS:
            self.assertIn(block, OPPOSITE_BLOCK)
            self.assertNotEqual(OPPOSITE_BLOCK[block], block)

    def test_storage_block_feedback_and_opposite(self):
        with tempfile.TemporaryDirectory() as temp:
            store = IntelStore(Path(temp))
            store.record_feedback("a1", "like", block="aligned_technical")
            feedback = store.load_feedback()
            self.assertEqual(feedback["blocks"]["aligned_technical"], 1.0)
            store.record_feedback("a2", "dislike", block="aligned_technical")
            feedback = store.load_feedback()
            self.assertEqual(feedback["blocks"]["aligned_technical"], 0.0)
            self.assertEqual(feedback["blocks"]["exploring_nontechnical"], 1.0)
            # Toggling the dislike off reverses the opposite boost.
            store.record_feedback("a2", "dislike", block="aligned_technical")
            feedback = store.load_feedback()
            self.assertEqual(feedback["blocks"]["aligned_technical"], 1.0)
            self.assertEqual(feedback["blocks"]["exploring_nontechnical"], 0.0)


if __name__ == "__main__":
    unittest.main()
