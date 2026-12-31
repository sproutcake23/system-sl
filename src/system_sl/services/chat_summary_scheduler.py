"""End-of-day chat summary scheduling.

Mirrors ``DailyIntelScheduler``: a GUI QTimer checks periodically and runs the
slow work (loading checkpoints, calling the LLM) on a daemon Python thread.
A day's summary is generated once, after a late-evening cutoff or as a
catch-up on the next launch.
"""

from __future__ import annotations

import threading
from datetime import datetime, time, timedelta

from PySide6.QtCore import QObject, QTimer, Signal

from system_sl.knowledge.chat_summary import summarize_day
from system_sl.knowledge.pipeline import default_knowledge_dir

CHECK_INTERVAL_MS = 10 * 60 * 1000
DEFAULT_CUTOFF = time(23, 30)


class ChatSummaryScheduler(QObject):
    """Writes one daily chat summary per local day when it is missing."""

    summaryReady = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        cutoff: time = DEFAULT_CUTOFF,
        interval_ms: int = CHECK_INTERVAL_MS,
        knowledge_dir=None,
        summarize_fn=None,
    ) -> None:
        super().__init__(parent)
        self.cutoff = cutoff
        self.knowledge_dir = knowledge_dir
        self._summarize = summarize_fn or summarize_day
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._checking = False
        self.timer = QTimer(self)
        self.timer.setInterval(interval_ms)
        self.timer.timeout.connect(self.check)
        self.timer.start()

    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def due_day(self, now: datetime | None = None):
        """Return the local date whose summary should exist by now."""
        now = now or datetime.now().astimezone()
        if now.tzinfo is None:
            now = now.replace(tzinfo=datetime.now().astimezone().tzinfo)
        if now.timetz().replace(tzinfo=None) >= self.cutoff:
            return now.date()
        return (now - timedelta(days=1)).date()

    def check(self) -> None:
        if self._checking or self.is_running():
            return
        day = self.due_day()
        directory = self.knowledge_dir or default_knowledge_dir()
        summary_path = directory / "chats" / f"{day.isoformat()}.md"
        if summary_path.is_file():
            return
        self._checking = True
        self._stop.clear()
        target = self

        def work() -> None:
            try:
                result = target._summarize(day=day, knowledge_dir=target.knowledge_dir)
                if result.get("written"):
                    target.summaryReady.emit(result)
            except Exception as exc:  # noqa: BLE001 - a background job must not crash the GUI
                target.failed.emit(f"{type(exc).__name__}: {exc}")
            finally:
                target._checking = False

        self._thread = threading.Thread(target=work, name="chat-summary", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.timer.stop()
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(0.15)
