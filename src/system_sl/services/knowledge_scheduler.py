"""Automatic visited-link processing while the GUI app is open.

Follows the Daily Intel scheduler pattern: a QTimer checks due-ness, work
runs on a daemon thread, one run at a time. Runs continue while the app is
minimized to the tray; fully exiting the app stops them (next launch catches
up when overdue).
"""

from __future__ import annotations

import logging
import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal

from system_sl.knowledge.config import (
    load_knowledge_config,
    save_knowledge_config,
)

logger = logging.getLogger(__name__)

CHECK_INTERVAL_MS = 10 * 60 * 1000
FIRST_CHECK_MS = 15 * 1000


class _RunWorker(QObject):
    result = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, fn, parent=None) -> None:
        super().__init__(parent)
        self._fn = fn
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def cancel_event(self) -> threading.Event:
        return self._stop

    def start(self) -> None:
        if self.isRunning():
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def isRunning(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def requestInterruption(self) -> None:
        self._stop.set()

    def wait(self, ms: int = -1) -> bool:
        thread = self._thread
        if thread is None or not thread.is_alive():
            return True
        thread.join(None if ms < 0 else max(0, ms) / 1000.0)
        return not thread.is_alive()

    def _run(self) -> None:
        try:
            result = self._fn(self._stop)
            if not self._stop.is_set():
                self.result.emit(result)
        except Exception as exc:  # noqa: BLE001 - UI needs a state, not a crash
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            self.finished.emit()


class KnowledgeScheduler(QObject):
    """Runs ``process_links`` on the configured interval when enabled."""

    started = Signal()
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, parent=None, *, process_fn=None, interval_ms: int = CHECK_INTERVAL_MS):
        super().__init__(parent)
        self._process_fn = process_fn
        self._worker: _RunWorker | None = None
        self.timer = QTimer(self)
        self.timer.setInterval(interval_ms)
        self.timer.timeout.connect(self.check)
        self.timer.start()
        # First check soon after startup so an overdue run catches up without
        # blocking first paint.
        QTimer.singleShot(FIRST_CHECK_MS, self.check)

    def is_running(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def reload(self) -> None:
        """Re-read config from disk (Settings save calls this)."""
        self.check()

    def check(self) -> None:
        try:
            config = load_knowledge_config()
            if config.enabled and (
                config.is_due() or config.chat_summary_due() is not None
            ):
                self.start_run(manual=False)
        except Exception:
            logger.debug("knowledge scheduler check failed", exc_info=True)

    def _default_process(self, cancel_event: threading.Event) -> dict:
        from system_sl.knowledge.pipeline import process_chats, process_links

        config = load_knowledge_config()
        start_ts, end_ts = config.run_window()
        result = process_links(
            start_ts=start_ts,
            end_ts=end_ts,
            include_exploring=config.include_exploring,
            allow_remote=config.allow_remote,
            max_links=config.max_links,
            cancel_event=cancel_event,
        )
        chat_day = config.chat_summary_due()
        if chat_day is not None and not cancel_event.is_set():
            try:
                chats = process_chats(
                    day=chat_day,
                    allow_remote=config.allow_remote,
                    cancel_event=cancel_event,
                )
                result["chats_written"] = 1 if chats.get("written") else 0
                result["chat_day"] = chats.get("day")
                result["chat_path"] = chats.get("path")
                result["chat_conversations"] = chats.get("conversations") or 0
            except Exception:
                logger.debug("daily chat summary failed", exc_info=True)
                result["chats_written"] = 0
                result["chat_day"] = chat_day
        return result

    def start_run(self, *, manual: bool = False) -> bool:
        if self.is_running():
            return False
        fn = self._process_fn or self._default_process
        worker = _RunWorker(fn, self)
        worker.result.connect(self._on_result)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_finished)
        self._worker = worker
        self.started.emit()
        worker.start()
        return True

    def stop(self) -> None:
        self.timer.stop()
        if self._worker is not None and self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.wait(150)

    def _record(self, status: dict) -> None:
        try:
            config = load_knowledge_config()
            config.record_run(time.time(), status)
            chat_day = status.get("chat_day")
            if isinstance(chat_day, str) and chat_day:
                config.last_chat_summary_day = chat_day
            save_knowledge_config(config)
        except Exception:
            logger.debug("could not persist knowledge run status", exc_info=True)

    def _on_result(self, result) -> None:
        result = result if isinstance(result, dict) else {}
        status = {
            "ok": not result.get("cancelled"),
            "cancelled": bool(result.get("cancelled")),
            "considered": int(result.get("considered") or 0),
            "notes_written": len(result.get("notes_written") or []),
            "skipped": int(result.get("skipped") or 0),
            "failed": len(result.get("failed") or []),
            "index_path": str(result.get("index_path") or ""),
            "chats_written": int(result.get("chats_written") or 0),
            "chat_day": result.get("chat_day"),
            "chat_conversations": int(result.get("chat_conversations") or 0),
            "error": "",
        }
        self._record(status)
        self.finished.emit(status)

    def _on_failed(self, message: str) -> None:
        self._record({"ok": False, "error": message})
        self.failed.emit(message)

    def _on_finished(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.deleteLater()
