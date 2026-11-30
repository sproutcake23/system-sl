"""Text-escaping regression tests for the Daily Intel window."""

from __future__ import annotations

from system_sl.frontend.gui.intel_window import _button_text, _tooltip_text


def test_button_text_escapes_ampersands_as_mnemonics():
    assert _button_text("AI & Machine Learning") == "AI && Machine Learning"
    assert _button_text("Software & Developer Tools") == "Software && Developer Tools"


def test_tooltip_text_is_literal_not_rich_text():
    assert _tooltip_text("<b>Feed</b>") == "&lt;b&gt;Feed&lt;/b&gt;"
    assert _tooltip_text("https://example.com/a?b=1&c=2") == (
        "https://example.com/a?b=1&amp;c=2"
    )
    assert _tooltip_text(None) == ""
