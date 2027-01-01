"""Tests for non-blocking background jobs, corner toasts, and UI decoupling."""

from __future__ import annotations

import os
from pathlib import Path
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from system_sl.frontend.gui.background_tasks_widget import BackgroundTasksWidget  # noqa: E402
from system_sl.frontend.gui.toast import get_corner_overlay, show_toast  # noqa: E402
from system_sl.services.background_tasks import BackgroundTaskManager  # noqa: E402
from system_sl.utils import worker_threads  # noqa: E402


@pytest.fixture
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    assert worker_threads.wait_for_workers(5000)
    _pump(lambda: worker_threads.running_count() == 0, 2.0)


def _pump(cond, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_run_in_background_delivers_result_and_error(qapp):
    seen = []
    errors = []

    worker_threads.run_in_background(lambda: 21 * 2, on_result=seen.append)
    assert _pump(lambda: seen == [42])

    def _boom():
        raise ValueError("broken")

    worker_threads.run_in_background(_boom, on_error=errors.append)
    assert _pump(lambda: len(errors) == 1)
    assert "broken" in errors[0]


def test_background_task_manager_dedup_progress_and_cancel(qapp):
    manager = BackgroundTaskManager()
    gate = threading.Event()
    started = threading.Event()
    finished = []
    added = []
    updated = []

    manager.jobAdded.connect(added.append)
    manager.jobUpdated.connect(updated.append)
    manager.jobFinished.connect(finished.append)

    def _job(ctx):
        ctx.report_bytes(5 * 1024 * 1024, 10 * 1024 * 1024, prefix="Downloading ")
        started.set()
        while not gate.is_set() and not ctx.is_cancelled():
            time.sleep(0.01)
        if ctx.is_cancelled():
            raise RuntimeError("cancelled by user")
        return "ok"

    assert manager.start_job("pkg", "Installing pkg", _job) is True
    assert manager.start_job("pkg", "Duplicate", _job) is False
    assert started.wait(2.0)
    assert _pump(lambda: len(added) == 1 and len(updated) >= 1)
    assert "5.0 / 10.0 MB" in updated[-1].status_text

    assert manager.cancel_job("pkg") is True
    assert _pump(lambda: len(finished) == 1)
    assert finished[0].state == "cancelled"
    assert not manager.is_running("pkg")


def test_background_task_manager_hidden_job_reveals_on_progress(qapp):
    manager = BackgroundTaskManager()
    added = []
    manager.jobAdded.connect(added.append)

    # Warm cache: never emits progress -> never shows a card.
    manager.start_job("warmup-fast", "Warmup", lambda ctx: True, hidden=True)
    assert _pump(lambda: not manager.is_running("warmup-fast"))
    assert added == []

    # Cold cache: emits progress -> reveals card.
    manager.start_job(
        "warmup-slow",
        "Warmup",
        lambda ctx: (ctx.report_bytes(1024, 4096), True)[1],
        hidden=True,
    )
    assert _pump(lambda: not manager.is_running("warmup-slow"))
    assert len(added) == 1
    assert added[0].id == "warmup-slow"


def test_background_tasks_widget_shows_card_and_cancels(qapp):
    manager = BackgroundTaskManager()
    host = QWidget()
    host.resize(800, 600)
    host.show()
    widget = BackgroundTasksWidget(host, manager=manager)
    assert widget.card_count() == 0
    assert not widget.isVisible()

    def _cancellable_job(ctx):
        while not ctx.is_cancelled():
            time.sleep(0.01)
        raise RuntimeError("cancelled")

    try:
        manager.start_job("dl", "Downloading model", _cancellable_job)
        assert _pump(lambda: widget.card_count() == 1)
        assert widget.isVisible()

        card = widget._cards["dl"]
        card.cancel_button.click()
        assert _pump(lambda: widget.card_count() == 0 and not manager.is_running("dl"))
        assert not widget.isVisible()
    finally:
        manager.cancel_all()
        worker_threads.wait_for_workers(2000)
        host.close()
        host.deleteLater()


def test_corner_toast_embeds_in_visible_host_and_caps_stack(qapp):
    host = QWidget()
    host.resize(900, 600)
    host.show()
    QApplication.processEvents()

    for idx in range(6):
        show_toast(host, f"Message {idx}", level="info", duration_ms=0)
    QApplication.processEvents()

    overlay = get_corner_overlay(host)
    toasts = overlay.toasts()
    assert len(toasts) == 4  # stack capped cleanly
    for toast in toasts:
        assert toast.parent() is host
        # Anchored near bottom-right corner inside host.
        assert toast.x() + toast.width() <= host.width()
        assert toast.y() + toast.height() <= host.height()
        assert toast.x() > host.width() // 2

    for toast in list(toasts):
        toast.dismiss()
    QApplication.processEvents()
    assert overlay.toasts() == []
    host.close()
    host.deleteLater()


def test_data_issue_monitor_uses_in_app_toasts(qapp, tmp_path):
    from system_sl.frontend.gui.data_issue_reporter import DataIssueMonitor
    from system_sl.utils.data_health import DataIssue, record_issue

    host = QWidget()
    host.resize(800, 500)
    host.show()
    QApplication.processEvents()

    monitor = DataIssueMonitor(host, interval_ms=60_000)
    try:
        record_issue(DataIssue("unreadable", tmp_path / "settings.json", detail="denied"))
        summary = monitor.check()
        assert "settings.json" in summary
        toasts = get_corner_overlay(host).toasts()
        assert len(toasts) == 1
        assert "settings.json" in toasts[0].message_label.text()
    finally:
        monitor.stop()
        for t in list(get_corner_overlay(host).toasts()):
            t.dismiss()
        host.close()
        host.deleteLater()


def test_no_modal_progress_dialogs_or_non_confirmation_message_boxes():
    gui_dir = Path(__file__).resolve().parents[1] / "src" / "system_sl" / "frontend" / "gui"
    offenders = []
    allowed = {
        "chat_panel.py": {
            "QProgressDialog",
            "WindowModality.WindowModal",
            "QMessageBox.information",
            "QMessageBox.warning",
            "QMessageBox.critical",
        },
        "main.py": {
            "QMessageBox.information",
            "QMessageBox.warning",
        },
        "popup_windows.py": {
            "QMessageBox.warning",
        },
    }
    for path in sorted(gui_dir.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for needle in (
            "QProgressDialog",
            "WindowModality.WindowModal",
            "WindowModality.ApplicationModal",
            "QMessageBox.information",
            "QMessageBox.warning",
            "QMessageBox.critical",
        ):
            if needle in text:
                fname = path.name
                if fname not in allowed or needle not in allowed[fname]:
                    offenders.append(f"{path.name}: {needle}")
    assert offenders == [], f"Found blocking UI primitives: {offenders}"
