"""Tests for the add-time clarification prompt (fake dialog, no GUI loop)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system_sl.frontend.gui import popup_windows
from system_sl.processing.builder import load_user_aliases
from system_sl.processing.expander import expand_title


class _FakeButton:
    def __init__(self, text):
        self._text = text

    def text(self):
        return self._text


class _FakeBox:
    Question = 0
    AcceptRole = 1
    ActionRole = 2
    RejectRole = 3
    choice_index = 0
    created = 0

    def __init__(self, parent=None):
        self.buttons = []

    def setWindowTitle(self, title):
        pass

    def setIcon(self, icon):
        pass

    def setText(self, text):
        self._text = text

    def addButton(self, text, role=None):
        button = _FakeButton(text)
        self.buttons.append(button)
        return button

    def setDefaultButton(self, button):
        pass

    def exec(self):
        type(self).created += 1
        return 0

    def clickedButton(self):
        return self.buttons[type(self).choice_index]


class ClarificationPromptTests(unittest.TestCase):
    def test_option_choice_records_alias(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "processed.db"
            _FakeBox.choice_index = 0  # first option button
            _FakeBox.created = 0
            with mock.patch.object(popup_windows, "QMessageBox", _FakeBox):
                chosen = popup_windows.prompt_for_clarification(None, "pyq practice", db_path=db)
            self.assertEqual(chosen, "previous year questions")
            aliases = load_user_aliases(db)
            self.assertEqual(aliases.get("pyq"), "previous year questions")
            result = expand_title("pyq practice", aliases)
            self.assertEqual(result.source, "user_alias")

    def test_keep_as_is_records_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "processed.db"
            _FakeBox.choice_index = 2  # options(1) + custom(1) -> Keep is index 2
            with mock.patch.object(popup_windows, "QMessageBox", _FakeBox):
                chosen = popup_windows.prompt_for_clarification(None, "pyq practice", db_path=db)
            self.assertIsNone(chosen)
            self.assertEqual(load_user_aliases(db), {})

    def test_clear_title_never_prompts(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "processed.db"
            _FakeBox.created = 0
            with mock.patch.object(popup_windows, "QMessageBox", _FakeBox):
                chosen = popup_windows.prompt_for_clarification(None, "buy milk", db_path=db)
            self.assertIsNone(chosen)
            self.assertEqual(_FakeBox.created, 0)


if __name__ == "__main__":
    unittest.main()