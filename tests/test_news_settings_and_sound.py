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
    user_sound = "dragon-studio-notification-ping-372479.mp3"
    (sounds_dir / user_sound).write_bytes(b"user sound")

    page = NotificationSettingsPage()
    # Bundled sounds stay available alongside user copies, deduplicated by
    # filename so the user's version wins.
    assert page.sound_combo.count() >= 2
    names = [
        os.path.basename(page.sound_combo.itemData(i))
        for i in range(page.sound_combo.count())
    ]
    assert len(names) == len({name.casefold() for name in names})
    idx = page.sound_combo.findData(str(sounds_dir / user_sound))
    assert idx >= 0

    # Selecting by index (not currentTextChanged with a bare filename) saves.
    page.sound_combo.setCurrentIndex(idx)
    settings = json.loads((tmp_path / ".config" / "system-sl" / "settings.json").read_text())
    assert settings["notification_sound"] == user_sound
    assert get_current_sound() == str(sounds_dir / user_sound)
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
    in_place = sounds_dir / "universfield-new-notification-040-493469.mp3"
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


def test_add_custom_sound_copies_selects_and_persists(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from system_sl.frontend.gui import notification_settings_page as page_mod
    from system_sl.utils.audio_manager import get_current_sound

    page = page_mod.NotificationSettingsPage()
    external = tmp_path / "downloads" / "my bell.ogg"
    external.parent.mkdir()
    external.write_bytes(b"custom bell")
    monkeypatch.setattr(
        page_mod.QFileDialog,
        "getOpenFileName",
        lambda *args, **kwargs: (str(external), "Audio files"),
    )
    saved: list[bool] = []
    page.saved.connect(lambda: saved.append(True))

    page.add_sound_btn.click()

    copied = tmp_path / ".config" / "system-sl" / "sounds" / "my bell.ogg"
    assert copied.read_bytes() == b"custom bell"
    assert get_current_sound() == str(copied)
    assert page.sound_combo.currentData() == str(copied)
    assert page.sound_combo.currentText() == "my bell.ogg"
    settings = json.loads(
        (tmp_path / ".config" / "system-sl" / "settings.json").read_text()
    )
    assert settings["notification_sound"] == "my bell.ogg"
    assert saved
    page.deleteLater()


def test_list_available_sounds_merges_user_and_bundled_without_duplicates(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from system_sl.utils.audio_manager import list_available_sounds

    sounds_dir = tmp_path / ".config" / "system-sl" / "sounds"
    sounds_dir.mkdir(parents=True)
    (sounds_dir / "custom.wav").write_bytes(b"custom")
    (sounds_dir / "default.mp3").write_bytes(b"override")

    sounds = list_available_sounds()
    by_name: dict[str, list[str]] = {}
    for path in sounds:
        by_name.setdefault(os.path.basename(path).casefold(), []).append(path)
    assert all(len(paths) == 1 for paths in by_name.values())
    assert "custom.wav" in by_name
    # User copy wins over the bundled default.mp3.
    assert by_name["default.mp3"] == [str(sounds_dir / "default.mp3")]
    # Bundled sounds remain available even when the user folder has files.
    assert len(by_name) > 2


def test_removed_sounds_are_deleted_and_selection_falls_back(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from pathlib import Path

    from system_sl.utils import audio_manager

    sounds_dir = tmp_path / ".config" / "system-sl" / "sounds"
    sounds_dir.mkdir(parents=True)
    for name in sorted(audio_manager.REMOVED_SOUNDS):
        (sounds_dir / name).write_bytes(b"obsolete")
    settings_file = tmp_path / ".config" / "system-sl" / "settings.json"
    settings_file.write_text(json.dumps({"notification_sound": "gtasa_notification.mp3"}))

    audio_manager._cleanup_removed_sounds()

    for name in audio_manager.REMOVED_SOUNDS:
        assert not (sounds_dir / name).exists()
        assert audio_manager._resolve_sound_path(name) is None
        assert not (
            Path(audio_manager.__file__).parent.parent / "assets" / "sounds" / name
        ).exists()
    settings = json.loads(settings_file.read_text())
    assert settings["notification_sound"] == "default.mp3"


def test_cleanup_deletes_death_mp3_and_resets_notification_sound(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from system_sl.utils import audio_manager

    sounds_dir = tmp_path / ".config" / "system-sl" / "sounds"
    sounds_dir.mkdir(parents=True)
    stale = sounds_dir / "death.mp3"
    stale.write_bytes(b"obsolete")
    settings_file = tmp_path / ".config" / "system-sl" / "settings.json"
    settings_file.write_text(json.dumps({"notification_sound": "death.mp3"}))

    audio_manager._cleanup_removed_sounds()

    assert not stale.exists()
    assert audio_manager._resolve_sound_path("death.mp3") is None
    assert json.loads(settings_file.read_text())["notification_sound"] == "default.mp3"


def test_play_sound_routes_to_current_default_output(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from system_sl.utils import audio_manager

    class FakeAudioOutput:
        def __init__(self):
            self.devices = []

        def setDevice(self, device):  # noqa: N802 - Qt naming
            self.devices.append(device)

    class FakePlayer:
        def __init__(self):
            self.sources = []
            self.plays = 0

        def setSource(self, source):  # noqa: N802 - Qt naming
            self.sources.append(source)

        def play(self):
            self.plays += 1

    class FakeMediaDevices:
        current = object()

        @staticmethod
        def defaultAudioOutput():  # noqa: N802 - Qt naming
            return FakeMediaDevices.current

    output = FakeAudioOutput()
    player = FakePlayer()
    monkeypatch.setattr(audio_manager, "_initialized", True)
    monkeypatch.setattr(audio_manager, "_player", player)
    monkeypatch.setattr(audio_manager, "_audio_output", output)
    monkeypatch.setattr(audio_manager, "QMediaDevices", FakeMediaDevices)

    first = object()
    second = object()
    FakeMediaDevices.current = first
    audio_manager.play_sound(str(tmp_path / "one.mp3"))
    FakeMediaDevices.current = second
    audio_manager.play_sound(str(tmp_path / "two.mp3"))

    assert output.devices == [first, second]
    assert player.plays == 2
    assert len(player.sources) == 2


def test_topic_chips_reflow_without_overlap(qapp):
    from system_sl.frontend.gui.intel_window import DailyIntelWindow

    window = DailyIntelWindow(_FakeIntelService())
    window.resize(780, 620)
    window.show()
    qapp.processEvents()

    def assert_clean_layout():
        buttons = list(window._topic_buttons.values())
        assert len(buttons) > 4
        rects = [button.geometry() for button in buttons]
        assert all(rect.width() > 0 and rect.height() > 0 for rect in rects)
        for index, first in enumerate(rects):
            for second in rects[index + 1:]:
                assert not first.intersects(second), (first, second)
            assert first.left() >= 0
            assert first.right() <= window.topic_container.width()
        # Every wrapped row starts at the same left edge and shares a height.
        rows: dict[int, list[object]] = {}
        for button in buttons:
            rows.setdefault(button.geometry().top(), []).append(button)
        assert len(rows) >= 2
        assert {min(b.geometry().left() for b in row) for row in rows.values()} == {0}
        heights = {b.geometry().height() for b in buttons}
        assert len(heights) == 1
        # The container grows to hold every wrapped row.
        assert max(b.geometry().bottom() for b in buttons) < window.topic_container.height()

    assert_clean_layout()
    window.resize(360, 620)
    qapp.processEvents()
    assert_clean_layout()
    window.shutdown()
    window.deleteLater()
