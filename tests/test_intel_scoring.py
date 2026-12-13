"""Tests for the explainable Daily Intel scoring engine."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from system_sl.intel.profile import TaskSignal, load_task_signal
from system_sl.intel.scoring import (
    collect_history,
    freshness_score,
    normalized_weights,
    score_article,
    select_briefing,
)
from tests.intel_fixtures import NOW, default_articles, make_article


def tasks() -> TaskSignal:
    return TaskSignal(
        available=True,
        tasks=[
            {
                "title": "Build an AI chatbot",
                "category": "general",
                "terms": {"build", "ai", "chatbot"},
            }
        ],
        keywords={"build": 1.0, "ai": 1.0, "chatbot": 1.0},
        labels=["Build an AI chatbot"],
    )


class ScoringTests(unittest.TestCase):
    def test_weight_renormalization(self):
        with_tasks = normalized_weights(True)
        self.assertAlmostEqual(sum(with_tasks.values()), 1.0)
        self.assertAlmostEqual(with_tasks["T"], 0.5)

        without_tasks = normalized_weights(False)
        self.assertNotIn("T", without_tasks)
        self.assertAlmostEqual(sum(without_tasks.values()), 1.0)

    def test_missing_info_does_not_penalize(self):
        article = make_article("a", "Space telescope discovers exoplanet", "Astronomers found a new world.", "Space")
        no_tasks = score_article(article, TaskSignal(), now=NOW)
        self.assertGreater(no_tasks.R, 20)

    def test_task_match(self):
        article = make_article("a", "New chatbot API for developers", "Build a chatbot with this API.", "Software & Developer Tools")
        matched = score_article(article, tasks(), now=NOW)
        self.assertGreaterEqual(matched.T, 30)
        self.assertEqual(matched.matched_task, "Build an AI chatbot")
        self.assertTrue(any("quest" in reason for reason in matched.reasons))

    def test_freshness_prefers_recent(self):
        recent = make_article("r", "Recent story", "Recent.", "Science & Research", hours_old=1)
        old = make_article("o", "Old story", "Old.", "Science & Research", hours_old=24 * 40)
        self.assertGreater(freshness_score(recent, NOW, 90), freshness_score(old, NOW, 90))

    def test_feedback_hides_disliked_and_known(self):
        article = make_article("a", "AI update", "An AI update.", "AI & Machine Learning")
        feedback = {"articles": {"a": {"disliked": True}}, "topics": {}}
        scored = score_article(article, TaskSignal(), feedback=feedback, now=NOW)
        self.assertTrue(scored.hard_negative)

        feedback = {"articles": {"a": {"known": True}}, "topics": {}}
        scored = score_article(article, TaskSignal(), feedback=feedback, now=NOW)
        self.assertTrue(scored.hard_negative)

    def test_feedback_on_one_publishers_coverage_applies_to_the_story(self):
        article = make_article(
            "primary", "AI update", "An AI update.", "AI & Machine Learning"
        )
        article["story_ids"] = ["other-publisher"]

        disliked = {
            "articles": {"other-publisher": {"disliked": True}},
            "topics": {},
        }
        scored = score_article(article, TaskSignal(), feedback=disliked, now=NOW)
        self.assertTrue(scored.hard_negative)

        saved = {"articles": {"other-publisher": {"saved": True}}, "topics": {}}
        scored = score_article(article, TaskSignal(), feedback=saved, now=NOW)
        self.assertFalse(scored.hard_negative)
        self.assertGreaterEqual(scored.N, 80)

    def test_topic_not_interested_hides(self):
        article = make_article("a", "AI update", "An AI update.", "AI & Machine Learning")
        feedback = {"articles": {}, "topics": {"AI & Machine Learning": -3}}
        scored = score_article(article, TaskSignal(), feedback=feedback, now=NOW)
        self.assertTrue(scored.hard_negative)

    def test_select_briefing_distribution_and_no_duplicates(self):
        articles = default_articles()
        scored = [score_article(article, tasks(), now=NOW) for article in articles]
        sections = select_briefing(scored, has_tasks=True, max_articles=9)
        self.assertNotIn("persona", sections)
        total = sum(len(entries) for entries in sections.values())
        self.assertLessEqual(total, 9)
        ids = [entry["article"]["id"] for entries in sections.values() for entry in entries]
        self.assertEqual(len(ids), len(set(ids)))

    def test_select_general_only(self):
        articles = default_articles()[-2:]
        scored = [score_article(article, TaskSignal(), now=NOW) for article in articles]
        sections = select_briefing(scored, has_tasks=False, max_articles=9)
        self.assertEqual(len(sections["tasks"]), 0)
        self.assertGreater(len(sections["general"]), 0)


class ProfileWiringTests(unittest.TestCase):
    def test_generic_task_terms_do_not_match_unrelated_headline(self):
        with tempfile.TemporaryDirectory() as temporary:
            tasks_path = Path(temporary, "tasks.json")
            tasks_path.write_text(
                json.dumps(
                    [
                        {
                            "title": "Build better habits and learn to work with people",
                            "category": "general",
                            "deadline": None,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            signal = load_task_signal(tasks_path)

        article = make_article(
            "meta",
            "Meta lays off 2,000 people to build better ad tools",
            "The company cut roles to build better advertising tools.",
            "General Technology",
        )
        scored = score_article(article, signal, now=NOW)
        self.assertLess(scored.T, 50)

    def test_active_quest_survives_an_old_completed_entry_with_the_same_title(self):
        title = "Build an AI chatbot"
        with tempfile.TemporaryDirectory() as temporary:
            tasks_path = Path(temporary, "tasks.json")
            completed_path = Path(temporary, "completed_tasks.json")
            tasks_path.write_text(
                json.dumps([{"title": title, "category": "general", "deadline": None}]),
                encoding="utf-8",
            )
            completed_path.write_text(
                json.dumps([{"title": title}]), encoding="utf-8"
            )
            signal = load_task_signal(tasks_path, completed_path)

        self.assertTrue(signal.available)
        self.assertEqual(signal.labels, [title])

    def test_collect_history(self):
        briefings = {
            "2026-11-11": {
                "sections": {
                    "general": [
                        {"article": {"id": "x", "title": "Seen story"}},
                    ]
                }
            }
        }
        ids, titles = collect_history(briefings, {"articles": {"y": {"saved": True}}}, today=NOW)
        self.assertIn("x", ids)
        self.assertIn("y", ids)
        self.assertIn("Seen story", titles)


if __name__ == "__main__":
    unittest.main()
