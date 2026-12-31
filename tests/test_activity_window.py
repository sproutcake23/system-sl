"""The Activity window renders the stored summaries without touching the network."""

from __future__ import annotations

import os
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _pump_bg(timeout: float = 5.0) -> None:
    from PySide6.QtWidgets import QApplication
    from system_sl.utils import worker_threads

    deadline = time.monotonic() + timeout
    idle_ticks = 0
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if worker_threads.running_count() == 0:
            idle_ticks += 1
            # Wait a few ticks so chained workers (summary -> detail) settle.
            if idle_ticks >= 4:
                return
        else:
            idle_ticks = 0
        time.sleep(0.01)
    QApplication.processEvents()


@pytest.fixture
def window(app, monkeypatch):
    from system_sl.frontend.gui import activity_window as module
    from system_sl.services import activity_store, aw_daemon, aw_env

    week_start = date.today()
    summary = {
        "day": week_start.isoformat(),
        "total_seconds": 3600,
        "active_seconds": 3300,
        "break_seconds": 900,
        "focus_blocks": 2,
        "longest_focus_seconds": 2700,
        "first_activity_utc": 0,
        "last_activity_utc": 3600,
        "breaks": [
            {
                "start": "10:45",
                "end": "11:00",
                "start_utc": 2700,
                "end_utc": 3600,
                "seconds": 900,
            }
        ],
        "apps": [
            {
                "app": "Google Chrome",
                "seconds": 2700,
                "active_seconds": 2400,
                "sessions": 3,
                "share": 0.75,
            },
            {
                "app": "Kitty",
                "seconds": 900,
                "active_seconds": 900,
                "sessions": 1,
                "share": 0.25,
            },
        ],
    }
    detail = {
        "day": week_start.isoformat(),
        "app": "Google Chrome",
        "seconds": 2700,
        "active_seconds": 2400,
        "sessions": [
            {
                "app": "Google Chrome",
                "title": "Gmail",
                "start": "10:00",
                "end": "10:30",
                "start_utc": 0,
                "end_utc": 1800,
                "seconds": 1800,
                "active_seconds": 1500,
                "title_count": 1,
                "title_changes": 0,
                "titles": [
                    {
                        "title": "Gmail",
                        "start": "10:00",
                        "end": "10:30",
                        "start_utc": 0,
                        "end_utc": 1800,
                        "seconds": 1800,
                        "active_seconds": 1500,
                    }
                ],
            },
            {
                "app": "Google Chrome",
                "title": "Docs",
                "start": "11:00",
                "end": "11:15",
                "start_utc": 3600,
                "end_utc": 4500,
                "seconds": 900,
                "active_seconds": 900,
                "title_count": 1,
                "title_changes": 0,
                "titles": [
                    {
                        "title": "Docs",
                        "start": "11:00",
                        "end": "11:15",
                        "start_utc": 3600,
                        "end_utc": 4500,
                        "seconds": 900,
                        "active_seconds": 900,
                    }
                ],
            },
        ],
        "titles": [
            {
                "title": "Gmail",
                "seconds": 1800,
                "active_seconds": 1500,
                "share": 2 / 3,
                "sessions": [
                    {
                        "start": "10:00",
                        "end": "10:30",
                        "start_utc": 0,
                        "end_utc": 1800,
                        "seconds": 1800,
                        "active_seconds": 1500,
                    }
                ],
            },
            {
                "title": "Docs",
                "seconds": 900,
                "active_seconds": 900,
                "share": 1 / 3,
                "sessions": [
                    {
                        "start": "11:00",
                        "end": "11:15",
                        "start_utc": 3600,
                        "end_utc": 4500,
                        "seconds": 900,
                        "active_seconds": 900,
                    }
                ],
            },
        ],
    }
    timeline = {
        "day": week_start.isoformat(),
        "start_utc": 0,
        "end_utc": 4500,
        "day_start_utc": 0,
        "day_end_utc": 86400,
        "breaks": summary["breaks"],
        "lanes": [
            {
                "app": "Google Chrome",
                "seconds": 2700,
                "active_seconds": 2400,
                "sessions": [
                    {
                        "app": "Google Chrome",
                        "title": "Gmail",
                        "start": "10:00",
                        "end": "10:30",
                        "start_utc": 0,
                        "end_utc": 1800,
                        "seconds": 1800,
                        "active_seconds": 1500,
                    },
                    {
                        "app": "Google Chrome",
                        "title": "Docs",
                        "start": "11:00",
                        "end": "11:15",
                        "start_utc": 3600,
                        "end_utc": 4500,
                        "seconds": 900,
                        "active_seconds": 900,
                    },
                ],
            },
            {
                "app": "Kitty",
                "seconds": 900,
                "active_seconds": 900,
                "sessions": [
                    {
                        "app": "Kitty",
                        "title": "shell",
                        "start": "10:30",
                        "end": "10:45",
                        "start_utc": 1800,
                        "end_utc": 2700,
                        "seconds": 900,
                        "active_seconds": 900,
                    }
                ],
            },
        ],
    }

    monkeypatch.setattr(activity_store, "day_summary", lambda day: summary)
    monkeypatch.setattr(activity_store, "day_timeline", lambda day: timeline)
    monkeypatch.setattr(activity_store, "app_detail", lambda day, app: detail)
    monkeypatch.setattr(activity_store, "needs_sync", lambda day: False)
    monkeypatch.setattr(activity_store, "is_tracking_enabled", lambda: True)
    monkeypatch.setattr(aw_daemon, "is_aw_user_enabled", lambda: True)
    monkeypatch.setattr(aw_daemon, "is_daemon_running", lambda: True)
    monkeypatch.setattr(aw_daemon, "configured_break_minutes", lambda: 10)
    monkeypatch.setattr(
        aw_env, "support_status", lambda: SimpleNamespace(supported=True)
    )

    page = module.ActivityWindow()
    page.refresh()
    _pump_bg()
    yield page, activity_store
    page.deleteLater()
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()


def test_apps_are_listed_with_totals_and_share(window):
    page, _ = window

    assert page.table.rowCount() == 2
    assert page.table.item(0, 0).text() == "Google Chrome"
    assert page.table.item(0, 1).text() == "45m"
    assert page.focus_label.text() == "Focus 1h"
    assert page.active_label.text() == "Active 55m"
    assert page.longest_label.text() == "Longest 45m"
    assert "Breaks 1" in page.breaks_label.text()
    assert page._selected_app == "Google Chrome"
    assert page.donut is not None
    assert len(page.timeline._lanes) == 2


def test_titles_and_time_ranges_are_rendered(window):
    page, _ = window

    assert page._detail["titles"][0]["title"] == "Gmail"
    texts = []
    for index in range(page.detail_layout.count()):
        widget = page.detail_layout.itemAt(index).widget()
        if widget is not None:
            from PySide6.QtWidgets import QLabel

            texts.extend(label.text() for label in widget.findChildren(QLabel))
    joined = " | ".join(texts)

    assert "Gmail" in joined
    assert "10:00–10:30 · 30m" in joined
    assert "Docs" in joined


def test_detail_starts_with_sessions_and_collapses_titles(window):
    page, _ = window

    assert page.detail_heading.text() == "Google Chrome"
    assert "2 sessions" in page.detail_meta.text()
    assert "Gmail" in page._title_widgets
    assert "Docs" in page._title_widgets
    assert page._title_rows == {}


def test_expanding_window_titles_renders_title_rows(window):
    page, _ = window

    page._show_titles = True
    page._render_detail()
    _pump_bg()

    assert set(page._title_rows) == {"Gmail", "Docs"}


def test_selecting_another_app_switches_the_detail(window, monkeypatch):
    page, _ = window
    from system_sl.services import activity_store as store

    monkeypatch.setattr(
        store,
        "app_detail",
        lambda day, app: {"day": day.isoformat(), "app": app, "seconds": 900, "titles": []},
    )
    page.table.selectRow(1)
    _pump_bg()

    assert page._selected_app == "Kitty"
    assert page._detail["titles"] == []


def test_choosing_a_donut_segment_switches_the_app(window):
    page, _ = window

    page._on_donut_app("Kitty")
    _pump_bg()

    assert page._selected_app == "Kitty"
    assert page.donut._selected == "Kitty"
    assert page.timeline._selected == "Kitty"


def test_choosing_a_timeline_session_highlights_its_title(window):
    page, _ = window

    page._on_timeline_session("Google Chrome", "Docs")
    _pump_bg()

    assert page._selected_app == "Google Chrome"
    assert page._selected_title == "Docs"
    assert "Docs" in page._title_widgets


def test_footer_describes_the_configured_break_threshold(window):
    page, _ = window

    assert "Pauses under 10 min stay in a session" in page.footer_label.text()


def test_date_navigation_stops_at_today(window):
    page, _ = window
    today = date.today()

    page._set_day(today - timedelta(days=1))
    assert page.date_label.text() != today.strftime("%A, %d %B %Y")
    assert page.next_button.isEnabled()

    page._shift_day(1)
    assert page.date_label.text() == today.strftime("%A, %d %B %Y")
    assert not page.next_button.isEnabled()


def test_delete_asks_first_and_clears_the_selection(window, monkeypatch):
    page, activity_store = window
    from PySide6.QtWidgets import QMessageBox

    calls = []
    monkeypatch.setattr(
        activity_store, "delete_all_data", lambda: calls.append("deleted")
    )
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes
    )

    page._delete_history()
    _pump_bg()

    assert calls == ["deleted"]
    assert page._selected_app == "Google Chrome"
