"""Tests for the sandboxed knowledge-folder file tools."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system_sl.knowledge.workspace import KnowledgeWorkspace, WorkspaceError


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "knowledge"
        self.root.mkdir()
        self.workspace = KnowledgeWorkspace(self.root)

    def test_write_read_edit_list(self):
        self.workspace.write("notes/a.md", "# A\n\nhello world\n")
        self.assertIn("# A", self.workspace.read("notes/a.md"))
        self.assertIn("notes/a.md", self.workspace.list_files())
        self.workspace.edit("notes/a.md", "hello world", "hello there")
        self.assertIn("hello there", self.workspace.read("notes/a.md"))
        with self.assertRaises(WorkspaceError):
            self.workspace.edit("notes/a.md", "missing", "x")
        self.workspace.write("notes/b.md", "same same")
        with self.assertRaises(WorkspaceError):
            self.workspace.edit("notes/b.md", "same", "x")

    def test_paths_cannot_escape_the_folder(self):
        outside = Path(self.temp.name) / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        with self.assertRaises(WorkspaceError):
            self.workspace.read("../outside.txt")
        with self.assertRaises(WorkspaceError):
            self.workspace.write(str(outside), "overwrite")
        with self.assertRaises(WorkspaceError):
            self.workspace.write("../escape.md", "x")

        link = self.root / "link.md"
        link.symlink_to(outside)
        with self.assertRaises(WorkspaceError):
            self.workspace.read("link.md")
        with self.assertRaises(WorkspaceError):
            self.workspace.write("link.md", "x")
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret")

    def test_internal_state_is_protected(self):
        with self.assertRaises(WorkspaceError):
            self.workspace.read(".state.json")
        with self.assertRaises(WorkspaceError):
            self.workspace.write(".state.json", "{}")

    def test_tools_use_sandboxed_workspace(self):
        from system_sl.chatbot.system import (
            knowledge_edit,
            knowledge_list,
            knowledge_read,
            knowledge_write,
        )

        with mock.patch.dict(os.environ, {"SYSTEM_SL_KNOWLEDGE_DIR": str(self.root)}):
            result = knowledge_write.func("notes/tool.md", "alpha beta")
            self.assertIn("Wrote notes/tool.md", result)
            self.assertIn("alpha beta", knowledge_read.func("notes/tool.md"))
            self.assertIn("Edited notes/tool.md", knowledge_edit.func("notes/tool.md", "beta", "gamma"))
            self.assertIn("alpha gamma", knowledge_read.func("notes/tool.md"))
            self.assertIn("notes/tool.md", knowledge_list.func(""))
            escaped = knowledge_read.func("../../etc/passwd")
            self.assertTrue(escaped.startswith("Error:"))


if __name__ == "__main__":
    unittest.main()
