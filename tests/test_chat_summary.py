"""Tests for the daily chat summary stored in the knowledge folder."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from system_sl.knowledge.chat_summary import summarize_day


def msg(kind, content):
    return SimpleNamespace(type=kind, content=content)


DAY = date(2026, 12, 31)


class ChatSummaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.conversations = [
            {
                "id": "thread-1",
                "title": "Learning Rust",
                "created": "2026-12-31T08:00:00+00:00",
                "updated": "2026-12-31T10:00:00+00:00",
            },
            {
                "id": "thread-old",
                "title": "Old thread",
                "created": "2026-12-30T08:00:00+00:00",
                "updated": "2026-12-30T10:00:00+00:00",
            },
        ]
        self.messages = {
            "thread-1": [
                msg("human", "[Today's date: 2026-12-31]\nHelp me plan Rust study."),
                msg("ai", "Start with ownership and build a small CLI."),
                msg("tool", "ignored tool output"),
            ],
            "thread-old": [msg("human", "Old conversation")],
        }

    def _messages(self, thread_id):
        return self.messages.get(thread_id, [])

    def test_writes_summary_and_index_section(self):
        prompts = []

        def llm(prompt):
            prompts.append(prompt)
            return (
                "## Overview\nA conversation about learning Rust.\n\n"
                "## Key topics\n- Rust ownership\n\n"
                "## Decisions and insights\n- Build a small CLI.\n\n"
                "## Tasks, goals and follow-ups\n- Start the CLI project.\n"
            )

        now = datetime(2026, 12, 31, 23, 35, tzinfo=timezone.utc)
        result = summarize_day(
            day=DAY,
            knowledge_dir=self.root,
            llm_invoke=llm,
            conversations=self.conversations,
            messages_fn=self._messages,
            now=now,
        )
        self.assertTrue(result["written"])
        self.assertEqual(result["conversations"], 1)
        summary = Path(result["file"]).read_text(encoding="utf-8")
        self.assertIn('date: "2026-12-31"', summary)
        self.assertIn("# Daily Chat Summary — 2026-12-31", summary)
        self.assertIn("Rust ownership", summary)
        self.assertNotIn("Old thread", summary)
        self.assertNotIn("ignored tool output", summary)
        self.assertTrue(any("Help me plan Rust study." in prompt for prompt in prompts))

        index = (self.root / "index.md").read_text(encoding="utf-8")
        self.assertIn("## Daily Chats", index)
        self.assertIn("[2026-12-31](chats/2026-12-31.md)", index)
        self.assertIn("updated", index)

        again = summarize_day(
            day=DAY,
            knowledge_dir=self.root,
            llm_invoke=llm,
            conversations=self.conversations,
            messages_fn=self._messages,
            force=False,
        )
        self.assertFalse(again["written"])
        self.assertEqual(again["skipped"], "already_exists")

    def test_force_rewrites_and_falls_back_without_llm(self):
        first = summarize_day(
            day=DAY,
            knowledge_dir=self.root,
            llm_invoke=lambda prompt: "## Overview\nFirst summary of the day with enough text.",
            conversations=self.conversations,
            messages_fn=self._messages,
            force=False,
        )
        self.assertTrue(first["written"])
        forced = summarize_day(
            day=DAY,
            knowledge_dir=self.root,
            llm_invoke=lambda prompt: "",
            conversations=self.conversations,
            messages_fn=self._messages,
            force=True,
            now=datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc),
        )
        self.assertTrue(forced["written"])
        text = Path(forced["file"]).read_text(encoding="utf-8")
        self.assertIn("One conversation: Learning Rust.", text)
        state = (self.root / ".state.json").read_text(encoding="utf-8")
        self.assertIn('"created_at"', state)
        self.assertIn('"updated_at"', state)

    def test_no_conversations_writes_nothing(self):
        result = summarize_day(
            day=date(2026, 1, 1),
            knowledge_dir=self.root,
            conversations=self.conversations,
            messages_fn=self._messages,
            llm_invoke=lambda prompt: "unused",
        )
        self.assertFalse(result["written"])
        self.assertEqual(result["skipped"], "no_conversations")
        self.assertFalse((self.root / "chats").exists())
        self.assertFalse((self.root / "index.md").exists())


if __name__ == "__main__":
    unittest.main()
