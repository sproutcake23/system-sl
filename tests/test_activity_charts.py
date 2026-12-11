"""The custom Activity charts group and select apps consistently."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _app(name: str, seconds: int) -> dict:
    return {
        "app": name,
        "seconds": seconds,
        "active_seconds": seconds,
        "sessions": 1,
        "share": 0.0,
    }


def test_app_color_is_stable_and_other_is_neutral():
    from system_sl.frontend.gui.activity_charts import app_color

    assert app_color("Google Chrome").name() == app_color("Google Chrome").name()
    assert app_color("Other").name() == "#64748b"
    assert app_color("Kitty") != app_color("Spotify")


def test_donut_groups_small_apps_into_other(app):
    from system_sl.frontend.gui.activity_charts import DonutChart

    apps = [_app(f"App {index}", 1000 - index * 100) for index in range(9)]
    chart = DonutChart()

    chart.set_data(apps, active_seconds=5000)

    shown = chart._display_apps()
    assert [entry["app"] for entry in shown][:6] == [
        f"App {index}" for index in range(6)
    ]
    assert shown[-1]["app"] == "Other"
    assert shown[-1]["seconds"] == sum(
        entry["seconds"] for entry in apps[6:]
    )


def test_donut_keeps_a_selected_app_outside_the_top_six(app):
    from system_sl.frontend.gui.activity_charts import DonutChart

    apps = [_app(f"App {index}", 1000 - index * 100) for index in range(9)]
    chart = DonutChart()

    chart.set_data(apps, selected_app="App 8")

    names = [entry["app"] for entry in chart._display_apps()]
    assert "App 8" in names
    assert "Other" in names
    assert len(names) == 7


def test_timeline_collapses_extra_lanes_into_other(app):
    from system_sl.frontend.gui.activity_charts import TimelineWidget

    lanes = []
    for index in range(10):
        lane = _app(f"App {index}", 1000 - index * 50)
        lane["sessions"] = []
        lanes.append(lane)
    timeline = TimelineWidget()

    timeline.set_data(
        {
            "lanes": lanes,
            "breaks": [],
            "start_utc": 0,
            "end_utc": 3600,
            "day_start_utc": 0,
            "day_end_utc": 86400,
        }
    )

    names = [lane["app"] for lane in timeline._lanes]
    assert len(names) == TimelineWidget.MAX_LANES
    assert names[-1] == "Other"
    assert "App 0" in names


def test_timeline_paints_a_day_band_and_continuous_blocks(app):
    from system_sl.frontend.gui.activity_charts import TimelineWidget

    session = {
        "app": "Google Chrome",
        "title": "Gmail",
        "start": "10:00",
        "end": "10:30",
        "start_utc": 0,
        "end_utc": 1800,
        "seconds": 1800,
        "active_seconds": 1500,
        "title_count": 3,
        "titles": [],
    }
    timeline = TimelineWidget()
    timeline.resize(760, 300)
    timeline.set_data(
        {
            "lanes": [
                {
                    "app": "Google Chrome",
                    "seconds": 1800,
                    "active_seconds": 1500,
                    "sessions": [session],
                }
            ],
            "breaks": [
                {
                    "start": "10:30",
                    "end": "11:00",
                    "start_utc": 1800,
                    "end_utc": 3600,
                    "seconds": 1800,
                }
            ],
            "start_utc": 0,
            "end_utc": 4500,
            "day_start_utc": 0,
            "day_end_utc": 86400,
        }
    )

    timeline.grab()

    assert timeline._band_regions
    assert timeline._regions
    assert timeline._break_regions


def test_day_band_uses_a_dominant_app_per_five_minute_slice(app):
    from system_sl.frontend.gui.activity_charts import TimelineWidget

    timeline = TimelineWidget()
    timeline.set_data(
        {
            "lanes": [
                {
                    "app": "Kitty",
                    "seconds": 570,
                    "active_seconds": 570,
                    "sessions": [
                        {"app": "Kitty", "start_utc": 0, "end_utc": 240, "seconds": 240},
                        {"app": "Kitty", "start_utc": 270, "end_utc": 600, "seconds": 330},
                    ],
                },
                {
                    "app": "Google Chrome",
                    "seconds": 30,
                    "active_seconds": 30,
                    "sessions": [
                        {"app": "Google Chrome", "start_utc": 240, "end_utc": 270, "seconds": 30},
                    ],
                },
            ],
            "breaks": [],
            "start_utc": 0,
            "end_utc": 600,
            "day_start_utc": 0,
            "day_end_utc": 86400,
        }
    )

    runs = timeline._band_runs(0, 600)

    assert len(runs) == 1
    assert runs[0]["app"] == "Kitty"
    assert runs[0]["start"] == 0
    assert runs[0]["end"] == 600
