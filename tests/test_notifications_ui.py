"""The reminder is a centred window that stays until the player dismisses it."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from system_sl.utils import notifications_ui  # noqa: E402


def test_notification_is_the_centred_window_with_a_dismiss_button():
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QWidget

    app = QApplication.instance() or QApplication([])
    notifications_ui.play_sound = lambda *a, **k: None
    notifications_ui.get_current_sound = lambda *a, **k: "dummy.wav"

    # Exact centering math holds across resolutions and multi-monitor offsets.
    pos_1080 = notifications_ui.compute_center_position(360, 220, QRect(0, 0, 1920, 1080))
    assert (pos_1080.x(), pos_1080.y()) == (780, 430)
    pos_4k_offset = notifications_ui.compute_center_position(
        360, 220, QRect(1920, 40, 3840, 2120)
    )
    assert (pos_4k_offset.x(), pos_4k_offset.y()) == (3660, 990)

    window = notifications_ui.SystemNotification()
    window.display_message(["First task", "Second task"])

    # Wide mock-up style card, capped to the host/screen bounds.
    assert window.width() == 760
    assert window.height() <= notifications_ui._MAX_CARD_HEIGHT
    assert window.header_text.text() == "NOTIFICATION"
    assert window.hint_label.text() == (
        "Select a task, then press C to mark it completed"
    )
    assert window.dismiss_btn.text() == "DISMISS"
    assert window.dismiss_btn.isVisible()
    # DISMISS sits at the bottom now, not in the centred header box;
    # the snooze actions remain available underneath it.
    assert not window.header_frame.isAncestorOf(window.dismiss_btn)
    assert window.snooze_1h_btn.isVisible()
    assert window.snooze_tomorrow_btn.isVisible()
    assert window.mute_btn.isVisible()
    # Calm styling: hairline border, 14px radius, Inter font, 36px buttons.
    qss = window.styleSheet()
    assert "sys_color_border_hairline" in qss or "rgba(255,255,255,0.10)" in qss
    assert "border-radius: 14px" in qss
    assert "'Inter'" in qss
    assert window.dismiss_btn.height() == 36
    assert window.snooze_1h_btn.height() == 36
    # It stays open until dismissed: no auto-dismiss timer.
    assert not hasattr(window, "_auto_dismiss")

    # Appearing never takes focus away from what the player is doing.
    assert window.testAttribute(
        notifications_ui.Qt.WidgetAttribute.WA_ShowWithoutActivating
    )
    assert not window.isActiveWindow()
    assert not hasattr(window, "complete_btn")

    assert window.content_layout.count() == 2
    window.display_message(["First task", "Second task"])
    assert window.content_layout.count() == 2  # rebuilt, not appended twice
    window.close()

    # When a visible host window is attached, the reminder renders inside it,
    # centered mathematically inside the host rect.
    host = QWidget()
    host.resize(1000, 700)
    host.show()
    app.processEvents()
    embedded = notifications_ui.SystemNotification(host=host)
    embedded.display_message(["In-app task"])
    assert embedded.parent() is host
    assert embedded._in_app_mode is True
    expected = notifications_ui.compute_center_position(
        embedded.width(), embedded.height(), host.rect()
    )
    assert embedded.pos() == expected
    embedded.close()
    host.close()
    app.processEvents()


def test_notification_complete_button_completes_that_task(monkeypatch):
    app = QApplication.instance() or QApplication([])
    notifications_ui.play_sound = lambda *a, **k: None
    notifications_ui.get_current_sound = lambda *a, **k: "dummy.wav"
    completed = []
    monkeypatch.setattr(
        notifications_ui,
        "mark_task_completed",
        lambda **kwargs: completed.append(kwargs),
    )

    window = notifications_ui.SystemNotification()
    seen = []
    window.task_completed.connect(lambda key, title: seen.append((key, title)))
    window.display_message(
        [
            {"id": "a1", "title": "First task"},
            {"id": "b2", "title": "Second task"},
        ]
    )

    assert [row.text() for row in window.task_rows] == ["First task", "Second task"]
    assert [row.task_key for row in window.task_rows] == ["a1", "b2"]
    assert not hasattr(window, "complete_btn")

    # Pressing C without selecting a task does nothing.
    QTest.keyClick(window, Qt.Key.Key_C)
    assert seen == []

    window.task_rows[0].click()
    QTest.keyClick(window, Qt.Key.Key_C)
    app.processEvents()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert seen == [("a1", "First task")]
    assert window.content_layout.count() == 1
    assert [row.task_key for row in window.task_rows] == ["b2"]
    assert window.task_rows[0].isChecked()

    QTest.keyClick(window, Qt.Key.Key_C)
    app.processEvents()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert seen[-1] == ("b2", "Second task")
    assert completed == [{"task_id": "a1"}, {"task_id": "b2"}]
    assert not window.isVisible()
    window.close()
    app.processEvents()


def test_controller_marks_notified_task_completed(monkeypatch):
    from system_sl.services import background_service

    app = QApplication.instance() or QApplication([])
    notifications_ui.play_sound = lambda *a, **k: None
    notifications_ui.get_current_sound = lambda *a, **k: "dummy.wav"
    calls = []
    monkeypatch.setattr(
        background_service,
        "mark_task_completed",
        lambda **kwargs: calls.append(kwargs),
    )

    window = notifications_ui.SystemNotification()
    controller = background_service.BackgroundServiceController(window)
    refreshed = []
    monkeypatch.setattr(controller, "poll_and_render_task", lambda: refreshed.append(True))
    window.display_message([{"id": "a1", "title": "First task"}])
    window.task_rows[0].click()
    QTest.keyClick(window, Qt.Key.Key_C)
    app.processEvents()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    assert calls == [{"task_id": "a1"}]
    assert refreshed == [True]
    controller.stop()
    window.close()
    app.processEvents()
    controller.deleteLater()
    window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_notification_shows_connected_context_badges_and_why_here():
    app = QApplication.instance() or QApplication([])
    notifications_ui.play_sound = lambda *a, **k: None
    notifications_ui.get_current_sound = lambda *a, **k: "dummy.wav"

    window = notifications_ui.SystemNotification()
    window.display_message(
        [
            {
                "id": "t1",
                "title": "Submit capstone draft",
                "rank": 1,
                "quadrant": "Q1",
                "importance": 1.0,
                "urgency": 0.85,
                "imminent": True,
                "goal_name": "Finish capstone",
                "goal_source": "auto",
                "cognitive_weight": "heavy",
                "fits_now": False,
                "reason": "due soon / overdue, goal: Finish capstone",
            },
            {
                "id": "t2",
                "title": "Review graph notes",
                "rank": 2,
                "quadrant": "Q4",
                "importance": 0.19,
                "urgency": 0.10,
                "suggested_goal_name": "Finish capstone",
                "suggested_goal_score": 0.29,
                "cognitive_weight": "light",
                "reason": "no deadline, weight: light",
            },
        ],
        context={
            "context": "pressure",
            "importance_weight": 0.35,
            "urgency_weight": 0.65,
            "low_energy": True,
        },
    )

    assert window.content_layout.count() == 2
    assert not window.context_strip.isHidden()
    assert "PRESSURE MODE — Deadlines lead today (65% U · 35% I)" in window.context_strip.text()
    assert "Low-Energy ON" in window.context_strip.text()
    assert "1 pending goal" in window.context_strip.text()

    window.task_rows[0].click()
    app.processEvents()
    assert not window.reason_label.isHidden()
    assert "Why DO NOW: Due soon, aligned to Finish capstone" in window.reason_label.text()

    window.task_rows[1].click()
    app.processEvents()
    assert "Why BACKLOG: Pending goal match (0.29)" in window.reason_label.text()

    # Plain legacy call hides ranked strips.
    window.display_message(["Legacy task"])
    assert window.context_strip.isHidden()
    assert window.reason_label.isHidden()

    window.close()
    app.processEvents()


def test_background_worker_passes_enriched_ranked_tasks_and_meta(monkeypatch):
    from system_sl.services import background_service

    monkeypatch.setattr(background_service, "get_topn_tasks", None)
    monkeypatch.setattr(background_service, "get_topn_task", None)
    monkeypatch.setattr(
        background_service,
        "run_prioritization",
        lambda display=False: {
            "context": "growth",
            "importance_weight": 0.6,
            "urgency_weight": 0.4,
            "low_energy": False,
            "all_tasks_ranked": [
                {"id": "x1", "title": "Top 1", "rank": 1, "quadrant": "Q1"},
                {"id": "x2", "title": "Top 2", "rank": 2, "quadrant": "Q2"},
                {"id": "x3", "title": "Top 3", "rank": 3, "quadrant": "Q3"},
                {"id": "x4", "title": "Top 4", "rank": 4, "quadrant": "Q4"},
            ],
        },
    )
    worker = background_service._NotificationWorker()
    emitted = []
    worker.finished.connect(emitted.append)
    worker.run()

    assert len(emitted) == 1
    assert [t["id"] for t in emitted[0]] == ["x1", "x2", "x3"]
    assert worker.ranking_meta == {
        "context": "growth",
        "importance_weight": 0.6,
        "urgency_weight": 0.4,
        "low_energy": False,
    }


def test_notification_width_capped_on_narrow_host():
    from PySide6.QtWidgets import QWidget

    app = QApplication.instance() or QApplication([])
    notifications_ui.play_sound = lambda *a, **k: None
    notifications_ui.get_current_sound = lambda *a, **k: "dummy.wav"

    host = QWidget()
    host.resize(400, 700)
    host.show()
    app.processEvents()
    window = notifications_ui.SystemNotification(host=host)
    window.display_message([{"id": "a1", "title": "In-app task"}])
    # 400px host minus the centring margins; never the full 760px card.
    assert window.width() < 400
    assert window.width() == window._target_width(host.rect())
    expected = notifications_ui.compute_center_position(
        window.width(), window.height(), host.rect()
    )
    assert window.pos() == expected
    window.close()
    host.close()
    app.processEvents()


def test_notification_card_shows_four_chips_and_rank():
    app = QApplication.instance() or QApplication([])
    notifications_ui.play_sound = lambda *a, **k: None
    notifications_ui.get_current_sound = lambda *a, **k: "dummy.wav"

    window = notifications_ui.SystemNotification()
    window.display_message(
        [
            {
                "id": "t3",
                "title": "Build autonomous research agent prototype for resume",
                "rank": 3,
                "quadrant": "Q2",
                "importance": 0.9,
                "urgency": 0.2,
                "stalled_boost_applied": True,
                "deadline": "2027-01-04",
                "goal_name": "Autonomous Research Agent",
                "goal_source": "auto",
                "cognitive_weight": "heavy",
            }
        ],
        context={
            "context": "pressure",
            "importance_weight": 0.35,
            "urgency_weight": 0.65,
            "low_energy": False,
        },
    )
    row = window.task_rows[0]
    assert row.rank_label.text() == "#3"
    assert row.quad_label.text() == "PLAN AHEAD"
    chip_texts = [chip.text() for chip, _kind in row.badge_labels]
    # Goal, STALLED, deadline and weight all fit on the meta row.
    assert len(chip_texts) == 4
    assert "01-04" in chip_texts
    assert "STALLED" in chip_texts
    assert "H" in chip_texts
    # Selecting the card restyles it (brighter tint) without losing chips.
    row.click()
    app.processEvents()
    assert "QFrame#notifTaskCard" in row.card_widget.styleSheet()
    assert "border-left: 3px" in row.card_widget.styleSheet()
    window.close()
    app.processEvents()
