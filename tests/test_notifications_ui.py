"""The reminder is a centred window that stays until the player dismisses it."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from system_sl.utils import notifications_ui  # noqa: E402


def test_notification_is_the_centred_window_with_a_dismiss_button():
    app = QApplication.instance() or QApplication([])
    notifications_ui.play_sound = lambda *a, **k: None
    notifications_ui.get_current_sound = lambda *a, **k: "dummy.wav"

    window = notifications_ui.SystemNotification()
    window.display_message(["First task", "Second task"])

    # The old window, not the corner toast.
    assert window.width() == 800
    assert window.height() == 500
    assert window.header_text.text() == "NOTIFICATION"
    assert window.hint_label.text() == "Select a task, then press C to mark it completed"
    assert window.dismiss_btn.text() == "DISMISS"
    assert window.dismiss_btn.isVisible()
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
