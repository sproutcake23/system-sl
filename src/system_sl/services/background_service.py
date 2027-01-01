"""Module for managing the background service orchestration engine."""

import logging

from PySide6.QtCore import QLockFile, QObject, QThread, QTimer, Signal
from system_sl.utils import SystemNotification

# Resolved on first worker run (see _NotificationWorker.run): importing
# core.tasks/core.priority_engine_new here drags goal_engine/priority_engine
# into GUI start-up, although ranking only happens on the notification timer.
# Module attributes stay patchable for tests.
get_topn_task = None
get_topn_tasks = None
mark_task_completed = None
run_prioritization = None

from system_sl.utils.data_health import combine_messages, pop_issues
from system_sl.utils.paths import get_tasks_file_path
from system_sl.utils.notification_settings import (
    load_notification_interval_minutes,
    load_notifications_enabled,
)
from system_sl.utils.worker_threads import new_worker_thread


log = logging.getLogger(__name__)


def _fetch_topn_tasks() -> list:
    """Return the top tasks, preferring ids but accepting title-only overrides."""
    if get_topn_tasks is not None:
        tasks = get_topn_tasks()
    elif get_topn_task is not None:
        tasks = [{"title": title} for title in get_topn_task()]
    else:
        from system_sl.core.tasks import get_topn_tasks as _get_topn_tasks

        tasks = _get_topn_tasks()
    return list(tasks or [])


class _NotificationWorker(QObject):
    """Ranks tasks off the event loop, then reports what to show."""

    finished = Signal(list)
    failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.ranking_meta: dict | None = None

    def run(self) -> None:
        global run_prioritization
        if run_prioritization is None:
            from system_sl.core.priority_engine_new import (
                run_prioritization as _run_prioritization,
            )

            run_prioritization = _run_prioritization
        try:
            result = run_prioritization(display=False)
            if isinstance(result, dict) and result.get("all_tasks_ranked"):
                self.ranking_meta = {
                    "context": result.get("context", "growth"),
                    "importance_weight": float(result.get("importance_weight", 0.6)),
                    "urgency_weight": float(result.get("urgency_weight", 0.4)),
                    "low_energy": bool(result.get("low_energy", False)),
                }
            if get_topn_tasks is None and get_topn_task is None:
                if isinstance(result, dict) and result.get("all_tasks_ranked"):
                    tasks = list(result["all_tasks_ranked"][:3])
                else:
                    tasks = _fetch_topn_tasks()
            else:
                tasks = _fetch_topn_tasks()
        except Exception as e:
            self.failed.emit(f"{type(e).__name__}: {e}")
            return
        self.finished.emit(tasks)


class BackgroundServiceController(QObject):
    """Orchestrates the background monitoring lifecycle and links business logic to the view layer."""

    task_completed = Signal(str, str)

    def __init__(self, view: SystemNotification) -> None:
        """Configures the automation timer loop and stores the targeted view window interface.

        Args:
            view (SystemNotification): The UI window element instance to manipulate.
        """

        super().__init__()
        self.view: SystemNotification = view

        # Only one notifier may run per user. The autostart --bg process and
        # the main window each start one, and with close-to-tray both stay
        # alive, so every notification used to arrive twice. Whichever
        # process holds the lock notifies; the other takes over if it exits.
        self.lock = QLockFile(get_tasks_file_path("notifier.lock"))
        # A held lock is stale only when its process is gone, never by age.
        self.lock.setStaleLockTime(0)

        self._worker_thread: QThread | None = None
        self._worker: _NotificationWorker | None = None
        self._stopped = False

        if hasattr(view, "set_completion_callback"):
            view.set_completion_callback(self._on_task_completed)
        else:
            completed_signal = getattr(view, "task_completed", None)
            if completed_signal is not None:
                completed_signal.connect(self._on_task_completed)
        if hasattr(view, "set_snooze_callback"):
            view.set_snooze_callback(self._on_task_snoozed)
        else:
            snoozed_signal = getattr(view, "task_snoozed", None)
            if snoozed_signal is not None:
                snoozed_signal.connect(self._on_task_snoozed)

        self._pending_silent = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll_and_render_task)
        self.timer.start(load_notification_interval_minutes() * 60000)

    def poll_and_render_task(self, *, silent: bool = False) -> None:
        """Queries core task modules and passes data changes directly to the UI panel.

        ``silent`` suppresses the notification sound for this popup (used
        for the immediate login popup from the ``--bg`` notifier).
        """
        if self._stopped:
            return
        # The user may have changed the interval in Settings since the
        # timer started; follow the saved value on every tick.
        desired_ms = load_notification_interval_minutes() * 60000
        if self.timer.interval() != desired_ms:
            self.timer.setInterval(desired_ms)
        # The preference can change while this process is alive (the GUI
        # writes it), so re-read it on every tick rather than only at startup.
        # Otherwise a notifier started at login would keep interrupting a user
        # who has since switched reminders off.
        if not load_notifications_enabled():
            return
        if not self.lock.isLocked() and not self.lock.tryLock(0):
            return
        if self._worker_thread is not None:
            # The previous tick is still ranking; do not stack workers.
            return
        self._pending_silent = silent
        self._start_worker()

    def _start_worker(self) -> None:
        """Run ranking and lookup in a worker so the event loop stays free.

        The thread has no Qt parent and is kept alive by ``worker_threads``
        until the pass ends, so this controller can be stopped and deleted
        mid-pass without destroying a running QThread.
        """
        self._worker = _NotificationWorker()
        self._worker_thread = new_worker_thread(self._worker)
        self._worker.finished.connect(self._on_tasks_ready)
        self._worker.failed.connect(self._on_ranking_failed)
        self._worker_thread.finished.connect(self._cleanup_worker)
        self._worker_thread.start()

    def _on_tasks_ready(self, tasks: list) -> None:
        if self._stopped:
            return  # stopped mid-pass: the result is no longer wanted
        # A --bg process has no window to explain a damaged file, but silently
        # dropping it hides why the task list looks empty. Record it in the log
        # before the reminder itself.
        issues = pop_issues()
        if issues:
            summary = combine_messages(issues)
            log.warning("Data file problems: %s", summary)
        tasks = self._filter_due(tasks)
        if len(tasks) > 0:
            meta = getattr(self._worker, "ranking_meta", None) if self._worker else None
            silent = getattr(self, "_pending_silent", False)
            try:
                self.view.display_message(tasks, context=meta, silent=silent)
            except TypeError:
                try:
                    self.view.display_message(tasks, context=meta)
                except TypeError:
                    self.view.display_message(tasks)
            self._stamp_notified(tasks)
        else:
            hide = getattr(self.view, "hide", None)
            if hide is not None:
                hide()

    def _filter_due(self, tasks: list) -> list:
        """Drop snoozed / not-yet-due tasks using their stored reminder fields.

        Ranked payloads carry the fields; test doubles and legacy title-only
        entries have none and count as due (never notified yet).
        """
        try:
            from system_sl.core.tasks import is_task_notification_due

            interval = load_notification_interval_minutes()
            return [
                task
                for task in tasks
                if not isinstance(task, dict)
                or is_task_notification_due(task, interval_minutes=interval)
            ]
        except Exception:
            log.debug("notification due-filter unavailable; showing all", exc_info=True)
            return list(tasks)

    def _stamp_notified(self, tasks: list) -> None:
        """Record shown tasks so the next popup waits a full interval."""
        try:
            from system_sl.core.tasks import mark_task_notified

            for task in tasks:
                if isinstance(task, dict):
                    key = str(task.get("id") or task.get("title") or "")
                else:
                    key = str(task or "")
                if key:
                    try:
                        mark_task_notified(key)
                    except Exception:
                        log.debug("could not stamp notified for %r", key, exc_info=True)
        except Exception:
            log.debug("notification stamp unavailable", exc_info=True)

    def _on_task_snoozed(self, task_key: str, title: str = "", until=None) -> None:
        """Persist a per-task snooze from the popup and refresh what is shown."""
        if self._stopped:
            return
        try:
            from system_sl.core.tasks import snooze_task

            snooze_task(task_key or title, until)
        except Exception:
            log.warning(
                "Could not snooze task %r from notification: %s",
                task_key or title,
                exc_info=True,
            )
        self.poll_and_render_task(silent=True)

    def _on_task_completed(self, task_key: str, title: str = "") -> None:
        """Mark a task completed from the reminder and refresh what is shown."""
        if self._stopped:
            return
        mark = mark_task_completed
        if mark is None:
            from system_sl.core.tasks import mark_task_completed as mark
        try:
            if task_key:
                mark(task_id=task_key)
            else:
                mark(task_title=title)
        except (ValueError, OSError) as e:
            log.warning(
                "Could not complete task %r from notification: %s",
                title or task_key,
                e,
            )
            self.poll_and_render_task()
            return
        log.info("Completed task from notification: %s", title or task_key)
        self.task_completed.emit(task_key, title)
        self.poll_and_render_task()

    def _on_ranking_failed(self, message: str) -> None:
        # The next tick retries. A notifier must not crash over a bad read.
        log.warning("Ranking failed: %s", message)

    def _cleanup_worker(self) -> None:
        # The thread and worker are released by worker_threads once finished.
        self._worker = None
        self._worker_thread = None

    def is_running(self) -> bool:
        """True while a ranking pass started by this controller is running."""
        return self._worker_thread is not None and self._worker_thread.isRunning()

    def stop(self) -> None:
        """Stop the reminder loop and release the lock for another notifier.

        Returns immediately. A ranking pass is one blocking call that cannot be
        interrupted, and waiting for it here froze the GUI until it finished.
        Instead the pass finishes in the background and its result is
        discarded; ``worker_threads`` keeps the thread alive until then, and
        the application's quit path waits for it.
        """
        self._stopped = True
        self.timer.stop()
        if self._worker is not None:
            try:
                self._worker.finished.disconnect(self._on_tasks_ready)
            except (RuntimeError, TypeError):
                pass
        if self.lock.isLocked():
            self.lock.unlock()
