"""App-wide registry for non-blocking background jobs (installs, downloads, syncs).

Jobs run on tracked worker threads (via :mod:`system_sl.utils.worker_threads`)
and live independently of whichever tab or dialog started them, so the player
can close dialogs, switch tabs, or keep working while anything installs or
downloads.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import logging
import threading
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal

from system_sl.utils.worker_threads import new_worker_thread

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BackgroundJob:
    """Immutable snapshot of one background job's state."""

    id: str
    label: str
    kind: str = "install"
    status_text: str = "Starting…"
    done: int = 0
    total: int = 0
    cancellable: bool = True
    state: str = "running"  # running | succeeded | failed | cancelled
    error: str = ""


class JobContext:
    """Handle passed into a background job callable for progress & cancellation."""

    def __init__(
        self,
        job_id: str,
        cancel_event: threading.Event,
        emit_progress: Callable[[str, int, int], None],
    ) -> None:
        self.job_id = job_id
        self.cancel_event = cancel_event
        self._emit_progress = emit_progress

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def report_bytes(
        self,
        done: int,
        total: int | None = None,
        *,
        prefix: str = "",
    ) -> None:
        total_int = int(total or 0)
        done_int = int(done or 0)
        done_mb = done_int / (1024 * 1024)
        if total_int > 0:
            total_mb = total_int / (1024 * 1024)
            text = f"{prefix}{done_mb:.1f} / {total_mb:.1f} MB"
        elif done_int > 0:
            text = f"{prefix}{done_mb:.1f} MB"
        else:
            text = prefix.rstrip() or "Downloading…"
        self._emit_progress(text, done_int, total_int)

    def report_status(self, message: str, done: int = 0, total: int = 0) -> None:
        self._emit_progress(str(message or ""), int(done or 0), int(total or 0))


class _JobWorker(QObject):
    progress = Signal(str, str, int, int)  # job_id, text, done, total
    finished = Signal(str, object)  # job_id, result
    failed = Signal(str, str, bool)  # job_id, error, cancelled

    def __init__(
        self,
        job_id: str,
        fn: Callable[[JobContext], Any],
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self._job_id = job_id
        self._fn = fn
        self._cancel_event = cancel_event

    def run(self) -> None:
        ctx = JobContext(
            self._job_id,
            self._cancel_event,
            lambda text, done, total: self.progress.emit(
                self._job_id, text, done, total
            ),
        )
        try:
            result = self._fn(ctx)
        except Exception as exc:
            message = str(exc) or f"{type(exc).__name__}"
            cancelled = self._cancel_event.is_set() or "cancel" in message.lower()
            self.failed.emit(self._job_id, message, cancelled)
            return
        if self._cancel_event.is_set():
            self.failed.emit(self._job_id, "Cancelled", True)
            return
        self.finished.emit(self._job_id, result)


class BackgroundTaskManager(QObject):
    """Singleton coordinator for long-running background jobs."""

    jobAdded = Signal(object)  # BackgroundJob
    jobUpdated = Signal(object)  # BackgroundJob
    jobFinished = Signal(object)  # BackgroundJob

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._jobs: dict[str, BackgroundJob] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._threads: dict[str, QThread] = {}
        self._workers: dict[str, _JobWorker] = {}
        self._callbacks: dict[
            str, tuple[Callable[[Any], None] | None, Callable[[str, bool], None] | None]
        ] = {}

    def is_running(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        return job is not None and job.state == "running"

    def active_jobs(self) -> list[BackgroundJob]:
        return [job for job in self._jobs.values() if job.state == "running"]

    def get_job(self, job_id: str) -> BackgroundJob | None:
        return self._jobs.get(job_id)

    def start_job(
        self,
        job_id: str,
        label: str,
        fn: Callable[[JobContext], Any],
        *,
        kind: str = "install",
        status_text: str = "Starting…",
        cancellable: bool = True,
        on_done: Callable[[Any], None] | None = None,
        on_error: Callable[[str, bool], None] | None = None,
        hidden: bool = False,
    ) -> bool:
        """Start ``fn(ctx)`` as a tracked job. Returns False if already running."""
        if self.is_running(job_id):
            return False

        cancel_event = threading.Event()
        job = BackgroundJob(
            id=job_id,
            label=label,
            kind=kind,
            status_text=status_text,
            cancellable=cancellable,
            state="running",
        )
        worker = _JobWorker(job_id, fn, cancel_event)
        worker.progress.connect(self._on_progress)
        worker.finished.connect(self._on_finished)
        worker.failed.connect(self._on_failed)
        thread = new_worker_thread(worker)

        self._jobs[job_id] = job
        self._cancel_events[job_id] = cancel_event
        self._workers[job_id] = worker
        self._threads[job_id] = thread
        self._callbacks[job_id] = (on_done, on_error)
        self._hidden = getattr(self, "_hidden", set())
        if hidden:
            self._hidden.add(job_id)
        else:
            self._hidden.discard(job_id)
            self.jobAdded.emit(job)

        thread.start()
        return True

    def cancel_job(self, job_id: str) -> bool:
        """Request cooperative cancellation for ``job_id``."""
        event = self._cancel_events.get(job_id)
        job = self._jobs.get(job_id)
        if event is None or job is None or job.state != "running" or not job.cancellable:
            return False
        event.set()
        updated = replace(job, status_text="Cancelling…")
        self._jobs[job_id] = updated
        if job_id not in getattr(self, "_hidden", set()):
            self.jobUpdated.emit(updated)
        return True

    def cancel_all(self) -> None:
        """Signal all running cancellable jobs to stop (used on quit)."""
        for job_id, event in list(self._cancel_events.items()):
            job = self._jobs.get(job_id)
            if job is None or job.state != "running" or not job.cancellable:
                continue
            event.set()
            self._jobs[job_id] = replace(job, status_text="Cancelling…")

    def _on_progress(self, job_id: str, text: str, done: int, total: int) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.state != "running":
            return
        updated = replace(job, status_text=text, done=done, total=total)
        self._jobs[job_id] = updated
        hidden = getattr(self, "_hidden", set())
        if job_id in hidden:
            # Reveal a lazily-hidden job (e.g. model warmup) once progress arrives.
            hidden.discard(job_id)
            self.jobAdded.emit(updated)
        else:
            self.jobUpdated.emit(updated)

    def _cleanup(self, job_id: str) -> None:
        self._cancel_events.pop(job_id, None)
        self._workers.pop(job_id, None)
        self._threads.pop(job_id, None)
        self._callbacks.pop(job_id, None)
        getattr(self, "_hidden", set()).discard(job_id)

    def _on_finished(self, job_id: str, result: Any) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            self._cleanup(job_id)
            return
        was_hidden = job_id in getattr(self, "_hidden", set())
        on_done, _on_error = self._callbacks.get(job_id, (None, None))
        finished = replace(job, state="succeeded", status_text="Done")
        self._jobs[job_id] = finished
        self._cleanup(job_id)
        if on_done is not None:
            try:
                on_done(result)
            except Exception:
                log.warning("background job %r on_done callback failed", job_id, exc_info=True)
        if not was_hidden:
            self.jobFinished.emit(finished)
        self._jobs.pop(job_id, None)

    def _on_failed(self, job_id: str, error: str, cancelled: bool) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            self._cleanup(job_id)
            return
        was_hidden = job_id in getattr(self, "_hidden", set())
        _on_done, on_error = self._callbacks.get(job_id, (None, None))
        state = "cancelled" if cancelled else "failed"
        finished = replace(job, state=state, error=error, status_text=error)
        self._jobs[job_id] = finished
        self._cleanup(job_id)
        if on_error is not None:
            try:
                on_error(error, cancelled)
            except Exception:
                log.warning("background job %r on_error callback failed", job_id, exc_info=True)
        if not was_hidden:
            self.jobFinished.emit(finished)
        self._jobs.pop(job_id, None)


_manager: BackgroundTaskManager | None = None


def get_background_task_manager() -> BackgroundTaskManager:
    """Return the process-wide ``BackgroundTaskManager`` instance."""
    global _manager
    if _manager is None:
        _manager = BackgroundTaskManager()
    return _manager


def reset_background_task_manager_for_tests() -> None:
    """Drop the cached singleton so tests get a clean manager."""
    global _manager
    _manager = None
