"""Sessionisation and storage for the Activity window."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone

import pytest

from system_sl.services import activity_store as store

DAY = date(2026, 1, 5)


@pytest.fixture
def data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path / "data"


@pytest.fixture(autouse=True)
def fixed_break_threshold(monkeypatch):
    """Keep tests independent of the real aw_settings.json on this machine."""
    monkeypatch.setattr(store, "break_gap_seconds", lambda: 600.0)


def iso(day: date, hour: int, minute: int = 0, second: int = 0) -> str:
    """Local wall-clock time as the UTC timestamp the API returns."""
    local = datetime(day.year, day.month, day.day, hour, minute, second).astimezone()
    return local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def window(app: str, title: str, day: date, hour: int, minute: int, seconds: float):
    return {
        "timestamp": iso(day, hour, minute),
        "duration": seconds,
        "data": {"app": app, "title": title},
    }


def afk(status: str, day: date, hour: int, minute: int, seconds: float):
    return {
        "timestamp": iso(day, hour, minute),
        "duration": seconds,
        "data": {"status": status},
    }


def test_same_title_is_merged_and_ordered():
    events = [
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 0, 600),
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 10, 600),
        window("kitty", "shell", DAY, 10, 20, 300),
    ]
    sessions = store.build_sessions(events, [], DAY)

    assert [session.app for session in sessions] == ["Google Chrome", "Kitty"]
    assert sessions[0].title == "Gmail"
    assert sessions[0].seconds == pytest.approx(1200)
    assert sessions[0].start < sessions[1].start


def test_title_changes_stay_inside_one_app_session():
    events = [
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 0, 600),
        window("google-chrome", "Docs - Google Chrome", DAY, 10, 10, 300),
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 15, 300),
    ]
    sessions = store.build_sessions(events, [], DAY)

    assert len(sessions) == 1
    assert sessions[0].seconds == pytest.approx(1200)
    assert [span.title for span in sessions[0].spans] == ["Gmail", "Docs", "Gmail"]
    assert sessions[0].title == "Gmail"
    assert sessions[0].title_changes == 2


def test_another_app_in_between_splits_the_same_app():
    events = [
        window("kitty", "shell", DAY, 10, 0, 300),
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 5, 300),
        window("kitty", "shell", DAY, 10, 10, 300),
    ]
    sessions = store.build_sessions(events, [], DAY)

    assert [session.app for session in sessions] == [
        "Kitty",
        "Google Chrome",
        "Kitty",
    ]
    assert all(len(session.spans) == 1 for session in sessions)


def test_afk_gap_is_excluded_and_splits_the_session():
    events = [window("google-chrome", "Docs - Google Chrome", DAY, 10, 0, 3600)]
    away = [
        afk("not-afk", DAY, 10, 0, 900),
        afk("afk", DAY, 10, 15, 1800),
        afk("not-afk", DAY, 10, 45, 900),
    ]
    sessions = store.build_sessions(events, away, DAY)

    assert len(sessions) == 2
    assert sum(session.seconds for session in sessions) == pytest.approx(1800)
    assert sum(session.active for session in sessions) == pytest.approx(1800)


def test_short_afk_blip_stays_inside_one_session():
    events = [window("google-chrome", "Docs - Google Chrome", DAY, 10, 0, 3600)]
    away = [
        afk("not-afk", DAY, 10, 0, 900),
        afk("afk", DAY, 10, 15, 120),
        afk("not-afk", DAY, 10, 17, 2580),
    ]
    sessions = store.build_sessions(events, away, DAY)

    assert len(sessions) == 1
    assert sessions[0].seconds == pytest.approx(3600)
    # Focus keeps the blip; active excludes it.
    assert sessions[0].active == pytest.approx(3480)


def test_short_gap_between_heartbeats_is_stitched():
    events = [
        window("kitty", "shell", DAY, 10, 0, 300),
        window("kitty", "shell", DAY, 10, 8, 300),
    ]
    sessions = store.build_sessions(events, [], DAY)

    assert len(sessions) == 1
    assert sessions[0].seconds == pytest.approx(780)


def test_gap_at_the_threshold_is_a_break():
    events = [
        window("kitty", "shell", DAY, 10, 0, 300),
        window("kitty", "shell", DAY, 10, 15, 300),
    ]
    sessions = store.build_sessions(events, [], DAY)

    assert len(sessions) == 2


def test_break_gap_argument_overrides_the_configured_threshold():
    events = [
        window("kitty", "shell", DAY, 10, 0, 300),
        window("kitty", "shell", DAY, 10, 15, 300),
    ]

    assert len(store.build_sessions(events, [], DAY, break_gap=3600)) == 1
    assert len(store.build_sessions(events, [], DAY, break_gap=600)) == 2


def test_session_crossing_midnight_is_split_per_day():
    events = [window("kitty", "late", DAY, 23, 50, 1200)]

    first = store.build_sessions(events, [], DAY)
    second = store.build_sessions(events, [], DAY + timedelta(days=1))

    assert len(first) == 1 and len(second) == 1
    assert first[0].seconds == pytest.approx(600)
    assert second[0].seconds == pytest.approx(600)


def test_chrome_web_apps_roll_up_under_chrome():
    events = [
        window("chrome-web.whatsapp.com__-Default", "", DAY, 9, 0, 600),
        window("google-chrome", "ActivityWatch - Google Chrome", DAY, 9, 10, 600),
    ]
    sessions = store.build_sessions(events, [], DAY)

    assert len(sessions) == 1
    assert sessions[0].app == "Google Chrome"
    assert [span.title for span in sessions[0].spans] == [
        "web.whatsapp.com",
        "ActivityWatch",
    ]


def test_focus_flickers_are_dropped():
    events = [
        window("google-chrome", "Gmail - Google Chrome", DAY, 9, 0, 600),
        window("kitty", "shell", DAY, 9, 10, 1),
    ]
    sessions = store.build_sessions(events, [], DAY)

    assert [session.app for session in sessions] == ["Google Chrome"]


def test_empty_titles_are_labelled():
    sessions = store.build_sessions(
        [window("kitty", "", DAY, 9, 0, 60)], [], DAY
    )
    assert sessions[0].title == "(untitled)"


def test_normalize_app_and_duration():
    assert store.normalize_app("google-chrome") == "Google Chrome"
    assert store.normalize_app("chrome-web.gmail.com__-Default") == "Google Chrome"
    assert store.normalize_app("some-unknown-app") == "Some Unknown App"
    assert store.normalize_app("") == "Unknown"


def test_reverse_dns_ids_become_readable_names():
    assert store.normalize_app("org.gnome.Papers") == "Papers"
    assert store.normalize_app("org.kde.filelight") == "Filelight"
    assert store.normalize_app("com.spotify.Client") == "Spotify"
    assert store.normalize_app("md.obsidian.Obsidian") == "Obsidian"
    assert store.normalize_app("org.telegram.desktop") == "Telegram"
    assert store.normalize_app("com.example.Widget.desktop") == "Widget"

    assert store.format_duration(0) == "0m"
    assert store.format_duration(30) == "<1m"
    assert store.format_duration(48 * 60) == "48m"
    assert store.format_duration(3 * 3600 + 12 * 60) == "3h 12m"
    assert store.format_duration(2 * 3600) == "2h"


def test_rebuild_is_idempotent_and_queries_group_titles(data_home):
    events = [
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 0, 1200),
        window("google-chrome", "Docs - Google Chrome", DAY, 10, 20, 600),
        window("kitty", "shell", DAY, 10, 30, 600),
    ]

    assert store.rebuild_day(DAY, events, []) == 2
    assert store.rebuild_day(DAY, events, []) == 2

    summary = store.day_summary(DAY)
    assert summary["total_seconds"] == 2400
    assert [(app["app"], app["seconds"]) for app in summary["apps"]] == [
        ("Google Chrome", 1800),
        ("Kitty", 600),
    ]
    assert summary["apps"][0]["share"] == pytest.approx(0.75)

    detail = store.app_detail(DAY, "Google Chrome")
    assert detail["seconds"] == 1800
    assert len(detail["sessions"]) == 1
    assert [span["title"] for span in detail["sessions"][0]["titles"]] == [
        "Gmail",
        "Docs",
    ]
    assert [title["title"] for title in detail["titles"]] == ["Gmail", "Docs"]
    assert detail["titles"][0]["sessions"][0]["start"] == "10:00"
    assert detail["titles"][0]["sessions"][0]["end"] == "10:20"


def test_summary_reports_focus_active_and_breaks(data_home):
    events = [
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 0, 1800),
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 45, 900),
    ]
    away = [afk("afk", DAY, 10, 10, 300)]

    store.rebuild_day(DAY, events, away)
    summary = store.day_summary(DAY)

    # Focus spans both sessions including the short away blip; active removes it.
    assert summary["total_seconds"] == 2700
    assert summary["active_seconds"] == 2400
    assert summary["focus_blocks"] == 2
    assert summary["longest_focus_seconds"] == 1800
    assert len(summary["breaks"]) == 1
    assert summary["break_seconds"] == 900
    assert summary["breaks"][0]["start"] == "10:30"
    assert summary["breaks"][0]["end"] == "10:45"
    assert summary["apps"][0]["active_seconds"] == 2400


def test_short_pause_does_not_create_a_break(data_home):
    events = [
        window("kitty", "shell", DAY, 10, 0, 300),
        window("kitty", "shell", DAY, 10, 8, 300),
    ]

    store.rebuild_day(DAY, events, [])
    summary = store.day_summary(DAY)

    assert summary["total_seconds"] == 780
    assert summary["focus_blocks"] == 1
    assert summary["breaks"] == []
    assert summary["longest_focus_seconds"] == 780


def test_timeline_groups_sessions_into_app_lanes(data_home):
    events = [
        window("google-chrome", "Gmail - Google Chrome", DAY, 10, 0, 600),
        window("kitty", "shell", DAY, 10, 10, 600),
        window("google-chrome", "Docs - Google Chrome", DAY, 10, 30, 600),
    ]

    store.rebuild_day(DAY, events, [])
    timeline = store.day_timeline(DAY)

    assert [lane["app"] for lane in timeline["lanes"]] == [
        "Google Chrome",
        "Kitty",
    ]
    assert len(timeline["lanes"][0]["sessions"]) == 2
    assert timeline["lanes"][0]["sessions"][0]["title"] == "Gmail"
    assert timeline["start_utc"] < timeline["end_utc"]
    assert timeline["day_start_utc"] < timeline["day_end_utc"]
    assert len(timeline["breaks"]) == 1


def test_changing_the_break_threshold_rebuilds_the_index(data_home, monkeypatch):
    events = [
        window("kitty", "shell", DAY, 10, 0, 300),
        window("kitty", "shell", DAY, 10, 15, 300),
    ]
    store.rebuild_day(DAY, events, [])
    assert store.day_summary(DAY)["total_seconds"] == 600

    # A longer threshold stitches the same day differently, and the stored
    # index is invalidated because metadata no longer matches.
    monkeypatch.setattr(store, "break_gap_seconds", lambda: 1200.0)
    assert store.day_summary(DAY)["total_seconds"] == 0

    store.rebuild_day(DAY, events, [])
    summary = store.day_summary(DAY)
    assert summary["total_seconds"] == 1200
    assert summary["focus_blocks"] == 1


def test_invalidate_index_keeps_the_raw_database_but_drops_sessions(data_home):
    base = data_home / "system-sl" / "activitywatch"
    base.mkdir(parents=True, exist_ok=True)
    (base / "sqlite.db").write_text("raw", encoding="utf-8")
    store.rebuild_day(DAY, [window("kitty", "shell", DAY, 9, 0, 600)], [])

    store.invalidate_index()

    assert (base / "sqlite.db").read_text(encoding="utf-8") == "raw"
    assert store.day_summary(DAY)["total_seconds"] == 0


def test_sync_marks_day_and_skips_immutable_days(data_home, monkeypatch):
    calls = []
    events = [window("kitty", "shell", DAY, 9, 0, 600)]

    def fake_fetch(low, high, port=None):
        calls.append((low, high))
        return events, []

    monkeypatch.setattr(store, "fetch_events", fake_fetch)

    result = store.sync_days([DAY])
    assert result == {"synced_days": 1, "sessions": 1}
    assert store.is_synced(DAY)
    assert store.needs_sync(DAY) is False

    # A second sync of the same past day does not hit the server again.
    assert store.sync_days([DAY]) == {"synced_days": 0, "sessions": 0}
    assert len(calls) == 1
    assert store.day_summary(DAY)["total_seconds"] == 600


def test_sync_fetches_before_the_day_to_catch_midnight_sessions(data_home, monkeypatch):
    low_requested = []
    events = [window("kitty", "late", DAY, 23, 50, 1200)]

    def fake_fetch(low, high, port=None):
        low_requested.append(low)
        return events, []

    monkeypatch.setattr(store, "fetch_events", fake_fetch)

    store.sync_days([DAY + timedelta(days=1)])

    day_start, _ = store.day_bounds(DAY + timedelta(days=1))
    assert low_requested == [day_start - store.FETCH_LOOKBACK_SECONDS]
    detail = store.app_detail(DAY + timedelta(days=1), "Kitty")
    assert detail["seconds"] == 600


def test_sync_raises_when_the_server_is_down(data_home, monkeypatch):
    def fail(low, high, port=None):
        raise store.ActivityUnavailable("down")

    monkeypatch.setattr(store, "fetch_events", fail)
    with pytest.raises(store.ActivityUnavailable):
        store.sync_days([DAY])


def test_fetch_events_reads_every_window_and_afk_bucket(monkeypatch):
    def fake_http(port, path, timeout=5.0):
        if path == "/api/0/buckets":
            return {
                "aw-watcher-window_one": {"type": "currentwindow"},
                "aw-watcher-window_two": {"type": "currentwindow"},
                "aw-watcher-afk_one": {"type": "afkstatus"},
                "aw-watcher-web_one": {"type": "web.tab.current"},
            }
        if "window_one" in path or "window_two" in path:
            return [{"timestamp": "2026-01-05T09:00:00Z", "duration": 60}]
        if "afk_one" in path:
            return [{"timestamp": "2026-01-05T09:00:00Z", "duration": 60}]
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(store, "_http_json", fake_http)

    window_events, afk_events = store.fetch_events(0, 1, port=1234)

    assert len(window_events) == 2
    assert len(afk_events) == 1


def test_fetch_events_reports_an_unreachable_server(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(store, "_http_json", fail)
    with pytest.raises(store.ActivityUnavailable):
        store.fetch_events(0, 1, port=1234)



@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_database_is_private_to_the_owner(data_home):
    store.rebuild_day(DAY, [window("kitty", "shell", DAY, 9, 0, 60)], [])

    assert (store.derived_dir().stat().st_mode & 0o777) == 0o700
    assert (store.database_path().stat().st_mode & 0o777) == 0o600


def test_delete_turns_tracking_off_and_removes_both_databases(data_home, monkeypatch):
    from system_sl.services import aw_daemon

    base = data_home / "system-sl" / "activitywatch"
    base.mkdir(parents=True, exist_ok=True)
    (base / "sqlite.db").write_text("raw", encoding="utf-8")
    (base / "sqlite.db-wal").write_text("wal", encoding="utf-8")
    store.rebuild_day(DAY, [window("kitty", "shell", DAY, 9, 0, 60)], [])

    calls = []
    monkeypatch.setattr(
        aw_daemon, "disable_activitywatch", lambda: calls.append("disabled")
    )

    store.delete_all_data()

    assert calls == ["disabled"]
    assert not (base / "sqlite.db").exists()
    assert not (base / "sqlite.db-wal").exists()
    assert not store.derived_dir().exists()


def test_normalize_windows_executable_names():
    assert store.normalize_app("Code.exe") == "Visual Studio Code"
    assert store.normalize_app("chrome.exe") == "Google Chrome"
    assert store.normalize_app("msedge.exe") == "Microsoft Edge"
    assert store.normalize_app("explorer.exe") == "File Explorer"
    assert store.normalize_app("WT.exe") == "Windows Terminal"
    assert store.normalize_app(
        r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    ) == "Google Chrome"
    assert store.normalize_app(r"C:\Program Files\Microsoft Teams\Microsoft Teams.exe") == "Microsoft Teams"
    assert store.normalize_app("some-tool.exe") == "Some Tool"
