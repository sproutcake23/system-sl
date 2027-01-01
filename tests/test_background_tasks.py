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


def test_progress_toast_updates_and_dismisses(qapp):
    from system_sl.frontend.gui.toast import show_progress_toast

    host = QWidget()
    host.resize(500, 400)
    host.show()
    card = show_progress_toast(host, "Updating THE SYSTEM", "Preparing update…")
    overlay = get_corner_overlay(host)
    assert card in overlay.toasts()
    assert card.title_label.text() == "Updating THE SYSTEM"

    card.set_bytes(5 * 1024 * 1024, 10 * 1024 * 1024)
    assert card.progress.value() == 50
    assert "5.0 / 10.0 MB" in card.status_label.text()

    card.set_status("Verifying update signature and checksum…")
    assert card.progress.minimum() == 0
    assert card.progress.maximum() == 0

    card.dismiss()
    QApplication.processEvents()
    assert card not in overlay.toasts()
    host.close()


def test_manual_update_check_forces_bypass_and_wires_feedback(monkeypatch):
    import system_sl.frontend.gui.main as main_mod

    created = []

    class FakeSignal:
        def __init__(self):
            self.slots = []

        def connect(self, slot):
            self.slots.append(slot)

    class FakeCheckThread:
        def __init__(self, *, force=False, parent=None):
            self.force = force
            self.started = False
            self.update_found = FakeSignal()
            self.up_to_date = FakeSignal()
            self.check_failed = FakeSignal()
            self.finished = FakeSignal()
            created.append(self)

        def start(self):
            self.started = True

        def deleteLater(self):
            pass

    class Dummy:
        _update_check_thread = None
        _update_download_thread = None
        update_thread = None

        def __init__(self):
            self.busy = []

        def _set_update_controls_busy(self, busy, label="Check for Updates"):
            self.busy.append((busy, label))

        def _on_manual_update_found(self, release):
            pass

        def _on_manual_update_up_to_date(self, version):
            pass

        def _on_manual_update_check_failed(self, message):
            pass

        def _on_update_check_finished(self):
            pass

    monkeypatch.setattr(main_mod, "UpdateCheckThread", FakeCheckThread)
    dummy = Dummy()
    main_mod.MainWindow._manual_check_for_updates(dummy)

    assert len(created) == 1
    thread = created[0]
    assert thread.force is True
    assert thread.started is True
    assert len(thread.update_found.slots) == 1
    assert len(thread.up_to_date.slots) == 1
    assert len(thread.check_failed.slots) == 1
    assert dummy._update_check_thread is thread
    assert dummy.busy == [(True, "Checking…")]


def test_manual_update_prompts_before_downloading(monkeypatch):
    import system_sl.frontend.gui.main as main_mod

    release = {
        "tag_name": "v2.0.0",
        "html_url": "https://github.com/sproutcake23/system-sl/releases/tag/v2.0.0",
    }
    downloads = []

    class Dummy:
        _update_download_thread = None

        def _start_update_download(self, rel):
            downloads.append(rel)

    class FakeMessageBox:
        class Icon:
            Information = 0

        class ButtonRole:
            AcceptRole = 1
            RejectRole = 2

        def __init__(self, parent):
            self.buttons = {}
            self.clicked = None
            self.informative = ""

        def setWindowTitle(self, text):
            pass

        def setIcon(self, icon):
            pass

        def setText(self, text):
            self.text = text

        def setInformativeText(self, text):
            self.informative = text

        def addButton(self, text, role):
            button = object()
            self.buttons[text] = button
            return button

        def setDefaultButton(self, button):
            self.default = button

        def exec(self):
            return 0

        def clickedButton(self):
            return self.clicked

    monkeypatch.setattr(main_mod, "QMessageBox", FakeMessageBox)
    monkeypatch.setattr(main_mod, "get_current_version", lambda: "1.0.0")

    dummy = Dummy()
    main_mod.MainWindow._on_manual_update_found(dummy, release)
    assert downloads == []

    # Simulate the user choosing "Update Now" in the same prompt.
    original_exec = FakeMessageBox.exec

    def click_update(self):
        self.clicked = self.buttons["Update Now"]
        return original_exec(self)

    monkeypatch.setattr(FakeMessageBox, "exec", click_update)
    main_mod.MainWindow._on_manual_update_found(dummy, release)
    assert downloads == [release]
