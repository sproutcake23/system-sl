"""News settings tab and notification-sound persistence regressions."""

from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QScrollArea  # noqa: E402


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


class _Store:
    def load_source_plan(self):
        return {"domains": []}


class _FakeIntelService:
    """Minimal BriefingService surface used by the News settings page."""

    def __init__(self):
        self.calls: list[tuple[str, object]] = []
        self.store = _Store()
        self._config = {
            "enabled": False,
            "ai_summaries": False,
            "exploration_percent": 12,
            "goal_source_remote_consent": False,
            "preferred_topics": [],
        }
        self._sources = [
            {"id": "src1", "name": "Example Feed", "url": "https://example.com/rss",
             "enabled": True, "interval_minutes": 60, "reliability": 1.0,
             "type": "rss", "health": {"availability": "ok"}}
        ]

    def get_config(self):
        return dict(self._config)

    def source_catalog(self):
        return [dict(source) for source in self._sources]

    def set_enabled(self, value):
        self.calls.append(("enabled", value))

    def set_ai_summaries(self, value):
        self.calls.append(("ai_summaries", value))

    def set_exploration_percent(self, value):
        self.calls.append(("exploration_percent", value))

    def set_goal_source_remote_consent(self, value):
        self.calls.append(("goal_source_remote_consent", value))

    def set_preferred_topics(self, value):
        self.calls.append(("preferred_topics", list(value)))

    def set_source_enabled(self, source_id, value):
        self.calls.append((f"source:{source_id}", value))


def test_sound_selection_persists_for_both_test_paths(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from system_sl.frontend.gui.notification_settings_page import NotificationSettingsPage
    from system_sl.utils.audio_manager import get_current_sound

    sounds_dir = tmp_path / ".config" / "system-sl" / "sounds"
    sounds_dir.mkdir(parents=True)
    (sounds_dir / "default.mp3").write_bytes(b"default")
    (sounds_dir / "death.mp3").write_bytes(b"death")

    page = NotificationSettingsPage()
    assert page.sound_combo.count() == 2
    idx = page.sound_combo.findData(str(sounds_dir / "death.mp3"))
    assert idx >= 0

    # Selecting by index (not currentTextChanged with a bare filename) saves.
    page.sound_combo.setCurrentIndex(idx)
    settings = json.loads((tmp_path / ".config" / "system-sl" / "settings.json").read_text())
    assert settings["notification_sound"] == "death.mp3"
    assert get_current_sound() == str(sounds_dir / "death.mp3")
    assert page.sound_combo.currentData() == get_current_sound()
    page.deleteLater()


def test_set_sound_setting_does_not_rename_in_place_or_copy_external(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from system_sl.utils.audio_manager import get_current_sound, set_sound_setting

    sounds_dir = tmp_path / ".config" / "system-sl" / "sounds"
    sounds_dir.mkdir(parents=True)
    in_place = sounds_dir / "perilous_attach.mp3"
    in_place.write_bytes(b"in place")
    set_sound_setting(str(in_place))
    assert list(sounds_dir.glob("*.mp3")) == [in_place]
    assert get_current_sound() == str(in_place)

    external = tmp_path / "elsewhere" / "custom.mp3"
    external.parent.mkdir()
    external.write_bytes(b"external")
    set_sound_setting(str(external))
    assert external.exists()  # source was copied, not moved
    assert (sounds_dir / "custom.mp3").read_bytes() == b"external"
    assert get_current_sound() == str(sounds_dir / "custom.mp3")


def test_news_page_saves_preferences_and_emits(qapp):
    from system_sl.frontend.gui.intel_window import IntelPreferencesPage

    service = _FakeIntelService()
    page = IntelPreferencesPage(service)
    events = []
    page.preferences_changed.connect(lambda: events.append(True))

    source_scroll = page.findChildren(QScrollArea)[0]
    assert source_scroll.maximumHeight() <= 300

    page.enabled_check.setChecked(True)
    page.ai_summaries_check.setChecked(True)
    page.exploration_spin.setValue(14)
    page.goal_remote_check.setChecked(True)
    topic = next(iter(page._topic_checks))
    page._topic_checks[topic].setChecked(True)
    page._source_checks["src1"].setChecked(False)
    page.save_button.click()

    assert ("enabled", True) in service.calls
    assert ("ai_summaries", True) in service.calls
    assert ("exploration_percent", 14) in service.calls
    assert ("goal_source_remote_consent", True) in service.calls
    assert ("preferred_topics", [topic]) in service.calls
    assert ("source:src1", False) in service.calls
    assert events == [True]
    page.shutdown()
    page.deleteLater()


def test_intel_buttons_request_news_settings_tab(qapp):
    from system_sl.frontend.gui.intel_window import DailyIntelWindow

    window = DailyIntelWindow(_FakeIntelService())
    requested = []
    window.news_settings_requested.connect(lambda: requested.append(True))
    window.preferences_button.click()
    window.state_preferences_button.click()
    assert requested == [True, True]
    window.deleteLater()
