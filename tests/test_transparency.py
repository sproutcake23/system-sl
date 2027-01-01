"""Window transparency helpers and cross-platform clamping."""

import pytest

from system_sl.frontend.gui.transparency import (
    DEFAULT_TRANSPARENCY,
    MAX_TRANSPARENCY,
    MIN_TRANSPARENCY,
    apply_window_transparency,
    clamp_transparency,
    load_transparency,
    opacity_for_transparency,
)


def test_clamp_transparency_handles_bad_and_out_of_range_values():
    assert clamp_transparency(None) == DEFAULT_TRANSPARENCY
    assert clamp_transparency("not-a-number") == DEFAULT_TRANSPARENCY
    assert clamp_transparency(-20) == MIN_TRANSPARENCY
    assert clamp_transparency(999) == MAX_TRANSPARENCY
    assert clamp_transparency("25") == 25
    assert clamp_transparency(25.6) == 26


def test_opacity_for_transparency_converts_percent_to_opacity():
    assert opacity_for_transparency(0) == pytest.approx(1.0)
    assert opacity_for_transparency(MAX_TRANSPARENCY) == pytest.approx(
        1.0 - MAX_TRANSPARENCY / 100.0
    )
    assert opacity_for_transparency(999) == pytest.approx(
        1.0 - MAX_TRANSPARENCY / 100.0
    )


class _SettingsLike:
    def __init__(self, value):
        self._value = value

    def value(self, key, default=None):
        return default if self._value is None else self._value


class _FakeWindow:
    def __init__(self):
        self.opacity = None
        self.properties = {}

    def setWindowOpacity(self, opacity):
        self.opacity = opacity

    def setProperty(self, name, value):
        self.properties[name] = value


def test_load_transparency_clamps_saved_values():
    assert load_transparency(_SettingsLike(None)) == DEFAULT_TRANSPARENCY
    assert load_transparency(_SettingsLike("40")) == 40
    assert load_transparency(_SettingsLike(100)) == MAX_TRANSPARENCY


def test_apply_window_transparency_sets_qt_opacity_and_property():
    window = _FakeWindow()
    assert apply_window_transparency(window, 35) == 35
    assert window.opacity == pytest.approx(0.65)
    assert window.properties["systemSlTransparency"] == 35
