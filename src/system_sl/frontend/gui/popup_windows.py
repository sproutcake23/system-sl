import logging
from datetime import date, datetime, timedelta
from pathlib import Path

from goal_engine import (
    GoalState,
    GoalStatus,
    MatchOutcome,
    evaluate_goal,
    is_snoozed,
)
from PySide6.QtCore import (
    QDate,
    QObject,
    QRegularExpression,
    QSize,
    Qt,
    QThread,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from system_sl.core.goals import (
    add_goal,
    get_low_energy_since,
    is_low_energy_active,
    load_goal_settings,
    load_goals,
    load_priority_settings,
    remove_goal,
    set_low_energy,
    snooze_goal,
    update_goal,
)
from system_sl.core.onboarding import ONBOARDING_QUESTIONS, PersonaStorageHandler
from system_sl.core.priority_engine_new import QUADRANTS, run_prioritization
from system_sl.core.tasks import (
    confirm_task_goal,
    create_task_with_goal_match,
    edit_task,
    load_all_goal_tasks,
    load_tasks,
    mark_task_completed,
    remove_tasks,
    set_task_goal,
)
from system_sl.frontend.gui.data_issue_reporter import (
    drain_data_issues,
    latest_data_issue_summary,
)
from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import get_current_theme_tokens
from system_sl.utils.data_health import DataIssue, record_issue
from system_sl.utils.i18n import tr
from system_sl.utils.paths import get_tasks_file_path
from system_sl.utils.worker_threads import new_worker_thread

# GUI-added tasks no longer carry a user-chosen category — the model assigns one
# later. Until then they land in this default bucket.
DEFAULT_CATEGORY = "general"

log = logging.getLogger(__name__)

_QUADRANT_ORDER = ("Q1", "Q2", "Q3", "Q4")

# Extra item roles. Qt.UserRole holds the stable task id/key.
_ROW_KIND_ROLE = Qt.UserRole + 1
_QUADRANT_ROLE = Qt.UserRole + 2
_REASON_ROLE = Qt.UserRole + 3

_WEIGHT_OPTIONS = (
    ("Light", "light"),
    ("Medium", "medium"),
    ("Heavy", "heavy"),
)

_IMPACT_OPTIONS = (
    ("5 — Core / highest impact", 5),
    ("4 — High impact", 4),
    ("3 — Medium impact", 3),
    ("2 — Supporting", 2),
    ("1 — Low impact", 1),
)

_CONTEXT_COLORS = {
    "growth": "#22c55e",
    "pressure": "#ef4444",
    "recovery": "#c084fc",
}

_GOAL_STATE_DISPLAY = {
    GoalState.ON_TRACK: ("ON TRACK", "#22c55e"),
    GoalState.STALLED: ("STALLED", "#f59e0b"),
    GoalState.EMPTY: ("EMPTY", "#ef4444"),
}


def _select_combo_value(combo: QComboBox, value) -> None:
    index = combo.findData(value)
    combo.setCurrentIndex(index if index >= 0 else 0)


def _make_weight_combo(value: str = "medium") -> QComboBox:
    combo = QComboBox()
    for label, weight in _WEIGHT_OPTIONS:
        combo.addItem(label, weight)
    normalized = str(value or "medium").lower()
    if normalized not in ("light", "medium", "heavy"):
        normalized = "medium"
    _select_combo_value(combo, normalized)
    return combo


def _make_impact_combo(value: int = 3) -> QComboBox:
    combo = QComboBox()
    for label, level in _IMPACT_OPTIONS:
        combo.addItem(label, level)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 5:
        value = 3
    _select_combo_value(combo, value)
    return combo


class _TaskRowDelegate(QStyledItemDelegate):
    """Draw a task as a bold title+badges line plus a smaller muted metrics line."""

    def paint(self, painter, option, index):
        if index.data(_ROW_KIND_ROLE) != "task":
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)

        rect = opt.rect.adjusted(10, 4, -10, -4)
        selected = bool(opt.state & QStyle.State_Selected)
        title = str(index.data(Qt.DisplayRole) or "")
        reason = str(index.data(_REASON_ROLE) or "")

        title_font = QFont(opt.font)
        title_font.setBold(True)
        title_colour = opt.palette.color(
            QPalette.HighlightedText if selected else QPalette.Text
        )
        painter.save()
        painter.setFont(title_font)
        painter.setPen(title_colour)
        metrics = QFontMetrics(title_font)
        painter.drawText(rect, Qt.AlignLeft | Qt.AlignTop, title)

        if reason:
            reason_font = QFont(opt.font)
            if reason_font.pointSizeF() > 0:
                reason_font.setPointSizeF(max(7.0, reason_font.pointSizeF() - 1.5))
            painter.setFont(reason_font)
            tokens = get_current_theme_tokens()
            reason_colour = tokens.get(
                "sys_color_text_muted" if not selected else "sys_color_text_main",
                "#7a7a7a",
            )
            painter.setPen(QColor(reason_colour))
            reason_rect = rect.adjusted(0, metrics.height(), 0, 0)
            painter.drawText(reason_rect, Qt.AlignLeft | Qt.AlignTop, reason)
        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.data(_ROW_KIND_ROLE) == "task":
            metrics = QFontMetrics(option.font)
            size.setHeight(max(size.height(), metrics.height() * 2 + 12))
        return size


class _RankingWorker(QObject):
    """Runs the priority engine away from the GUI thread."""

    finished = Signal(object)  # ranking result dict
    failed = Signal(str)

    def run(self) -> None:
        try:
            result = run_prioritization(display=False)
        except Exception as e:
            self.failed.emit(f"{type(e).__name__}: {e}")
            return
        self.finished.emit(result)


class TasksWindow(QWidget):
    """Priority-ranked task window powered by ``goal_engine`` and ``priority_engine``."""

    def __init__(self, *, embedder=None):
        super().__init__()
        self.setWindowTitle("Tasks")
        self.setMinimumSize(QSize(860, 480))
        self._embedder = embedder

        self._order = []
        self._text_to_task = {}
        self._pending_goal_suggestion = None  # (task_id, task_title, GoalMatch, goal_text)

        self._status_message = ""
        self._priority_note = ""

        self._ranking_thread: QThread | None = None
        self._ranking_worker: _RankingWorker | None = None
        self._refresh_pending = False
        self._shut_down = False

        root = QVBoxLayout(self)

        # Header: title + Context badge + Low-Energy toggle
        header_row = QHBoxLayout()
        header_title = QLabel("Priority Tasks")
        title_font = QFont(header_title.font())
        title_font.setBold(True)
        title_font.setPointSize(max(11, title_font.pointSize() + 1))
        header_title.setFont(title_font)
        header_row.addWidget(header_title)

        self.context_badge = QLabel("GROWTH")
        self.context_badge.setObjectName("contextBadge")
        header_row.addWidget(self.context_badge)

        header_row.addStretch(1)

        self.low_energy_button = QPushButton()
        self.low_energy_button.setIcon(get_icon("energy"))
        self.low_energy_button.setCheckable(True)
        self.low_energy_button.setCursor(Qt.PointingHandCursor)
        self.low_energy_button.clicked.connect(self._on_toggle_low_energy)
        header_row.addWidget(self.low_energy_button)
        root.addLayout(header_row)

        # Quadrant summary strip
        self.quadrant_summary_label = QLabel("")
        self.quadrant_summary_label.setTextFormat(Qt.PlainText)
        self.quadrant_summary_label.setStyleSheet("font-size: 11px;")
        root.addWidget(self.quadrant_summary_label)

        # Strict rank_tasks() list (no manual drag-reordering)
        self.tasks_list_widget = QListWidget()
        self.tasks_list_widget.setItemDelegate(_TaskRowDelegate(self.tasks_list_widget))
        self.tasks_list_widget.setSelectionMode(QAbstractItemView.SingleSelection)
        root.addWidget(self.tasks_list_widget, stretch=1)

        # Action row
        action_row = QHBoxLayout()
        self.complete_button = QPushButton()
        self.complete_button.setIcon(get_icon("complete"))
        self.complete_button.setText("Mark Complete")
        self.complete_button.clicked.connect(self._on_complete)

        self.remove_button = QPushButton()
        self.remove_button.setIcon(get_icon("remove_task"))
        self.remove_button.setText("Remove")
        self.remove_button.clicked.connect(self._on_remove)

        self.edit_button = QPushButton()
        self.edit_button.setIcon(get_icon("edit"))
        self.edit_button.setText("Edit")
        self.edit_button.clicked.connect(self._on_edit)

        self.refresh_button = QPushButton()
        self.refresh_button.setIcon(get_icon("refresh"))
        self.refresh_button.setText("Refresh")
        self.refresh_button.clicked.connect(self._refresh_list)

        action_row.addWidget(self.complete_button)
        action_row.addWidget(self.remove_button)
        action_row.addWidget(self.edit_button)
        action_row.addWidget(self.refresh_button)
        action_row.addStretch(1)
        root.addLayout(action_row)

        # Non-blocking 1-click confirmation banner for MatchOutcome.SUGGEST
        self.goal_suggest_bar = QFrame()
        self.goal_suggest_bar.setObjectName("goalSuggestBar")
        self.goal_suggest_bar.setFrameShape(QFrame.StyledPanel)
        suggest_layout = QHBoxLayout(self.goal_suggest_bar)
        suggest_layout.setContentsMargins(8, 6, 8, 6)
        self.goal_suggest_label = QLabel("")
        self.goal_suggest_label.setTextFormat(Qt.PlainText)
        self.goal_suggest_label.setWordWrap(True)
        self.suggest_link_button = QPushButton("Link")
        self.suggest_link_button.setIcon(get_icon("complete"))
        self.suggest_link_button.clicked.connect(self._on_confirm_suggested_goal)
        self.suggest_dismiss_button = QPushButton("Dismiss")
        self.suggest_dismiss_button.setIcon(get_icon("close"))
        self.suggest_dismiss_button.clicked.connect(self._dismiss_goal_suggestion)
        suggest_layout.addWidget(self.goal_suggest_label, stretch=1)
        suggest_layout.addWidget(self.suggest_link_button)
        suggest_layout.addWidget(self.suggest_dismiss_button)
        self.goal_suggest_bar.setVisible(False)
        root.addWidget(self.goal_suggest_bar)

        # Minimal-friction Add Task row: title + cognitive_weight + optional deadline
        root.addWidget(QLabel("Add task"))
        add_row = QHBoxLayout()
        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText("Title")
        self.title_input.returnPressed.connect(self._on_add)

        self.weight_combo = _make_weight_combo("medium")

        self.deadline_checkbox = QCheckBox("Deadline:")
        self.deadline_edit = QDateEdit()
        self.deadline_edit.setCalendarPopup(True)
        self.deadline_edit.setDisplayFormat("yyyy-MM-dd")
        self.deadline_edit.setDate(QDate.currentDate())
        self.deadline_edit.setMinimumDate(QDate.currentDate())
        self.deadline_edit.setEnabled(False)
        self.deadline_checkbox.toggled.connect(self.deadline_edit.setEnabled)

        self.add_button = QPushButton()
        self.add_button.setIcon(get_icon("add"))
        self.add_button.setText("Add")
        self.add_button.clicked.connect(self._on_add)

        add_row.addWidget(self.title_input, stretch=1)
        add_row.addWidget(QLabel("Weight:"))
        add_row.addWidget(self.weight_combo)
        add_row.addWidget(self.deadline_checkbox)
        add_row.addWidget(self.deadline_edit)
        add_row.addWidget(self.add_button)
        root.addLayout(add_row)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self._sync_context_badge("growth", 0.6, 0.4)
        self._sync_low_energy_button()
        self._refresh_list()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_low_energy_button()
        self._refresh_list()

    def _sync_context_badge(
        self, context_name: str, w_i: float = 0.6, w_u: float = 0.4
    ) -> None:
        key = str(context_name or "growth").lower()
        color = _CONTEXT_COLORS.get(key, "#22c55e")
        label = key.upper()
        self.context_badge.setText(label)
        self.context_badge.setToolTip(
            f"Context: {label} (Importance {int(round(w_i * 100))}% · Urgency {int(round(w_u * 100))}%)"
        )
        self.context_badge.setStyleSheet(
            f"padding: 2px 8px; border-radius: 4px; font-weight: bold; "
            f"font-size: 11px; color: #04121a; background-color: {color};"
        )

    def _sync_low_energy_button(self, now: datetime | None = None) -> None:
        current_now = now or datetime.now()
        active = is_low_energy_active(now=current_now)
        since = get_low_energy_since()
        hours_limit = load_priority_settings().low_energy_hours
        self.low_energy_button.blockSignals(True)
        try:
            self.low_energy_button.setChecked(active)
        finally:
            self.low_energy_button.blockSignals(False)

        if active and since is not None:
            expires_at = since + timedelta(hours=hours_limit)
            remaining = max(timedelta(0), expires_at - current_now)
            total_mins = int(remaining.total_seconds() // 60)
            hrs, mins = divmod(total_mins, 60)
            self.low_energy_button.setText(f"Low-Energy: ON ({hrs}h {mins:02d}m left)")
            self.low_energy_button.setToolTip(
                f"Low-Energy mode active (Strength 1.5, auto-expires in {hrs}h {mins:02d}m)"
            )
        else:
            self.low_energy_button.setText("Low-Energy: OFF")
            self.low_energy_button.setToolTip(
                f"Switch on for {hours_limit:g}h to prioritize lighter cognitive tasks (Strength 1.5)"
            )

    def _on_toggle_low_energy(self) -> None:
        now = datetime.now()
        active = is_low_energy_active(now=now)
        set_low_energy(not active, now=now)
        self._sync_low_energy_button(now=now)
        if not active:
            hours = load_priority_settings().low_energy_hours
            self._set_status(
                f"Low-Energy Mode ON ({hours:g}h) — prioritizing lighter tasks."
            )
        else:
            self._set_status("Low-Energy Mode OFF — full strength restored.")
        self._refresh_list()

    def _set_status(self, message: str) -> None:
        self._status_message = message
        self._apply_status()

    def _apply_status(self) -> None:
        text = self._status_message
        if self._priority_note:
            text = f"{text} · {self._priority_note}" if text else self._priority_note
        self.status_label.setText(text)

    def _report_data_issues(self) -> None:
        from system_sl.utils.data_health import has_issues

        if has_issues():
            drain_data_issues(self)
        summary = latest_data_issue_summary()
        if summary:
            self._status_message = summary
        self._apply_status()

    def _refresh_list(self):
        if self._shut_down:
            return
        if self._ranking_thread is not None:
            self._refresh_pending = True
            return

        self._priority_note = "ranking…"
        self._apply_status()
        self._start_ranking()

    def _start_ranking(self) -> None:
        self._ranking_worker = _RankingWorker()
        self._ranking_thread = new_worker_thread(self._ranking_worker)
        self._ranking_worker.finished.connect(self._on_ranking_done)
        self._ranking_worker.failed.connect(self._on_ranking_failed)
        self._ranking_thread.finished.connect(self._cleanup_ranking)
        self._ranking_thread.start()

    def _on_ranking_done(self, result: dict) -> None:
        if self._refresh_pending or self._shut_down:
            return
        self._render_ranking(result)

    def _on_ranking_failed(self, message: str) -> None:
        if self._refresh_pending or self._shut_down:
            return
        self._priority_note = ""
        self._set_status(f"Ranking failed: {message}")
        if not self._order:
            self._order = self._unranked_tasks()
            self._render(self._order)
        self._report_data_issues()

    def _cleanup_ranking(self) -> None:
        self._ranking_worker = None
        self._ranking_thread = None
        if self._refresh_pending and not self._shut_down:
            self._refresh_pending = False
            self._refresh_list()

    def is_ranking(self) -> bool:
        """True while a ranking pass is still running."""
        return self._ranking_thread is not None and self._ranking_thread.isRunning()

    def shutdown(self, timeout_ms: int = 0) -> bool:
        """Stop reacting to ranking and optionally wait for the running pass."""
        self._shut_down = True
        self._refresh_pending = False
        if self._ranking_thread is None:
            return True
        return self._ranking_thread.wait(max(0, timeout_ms))

    def closeEvent(self, event):
        self._refresh_pending = False
        super().closeEvent(event)

    def _render_ranking(self, result: dict) -> None:
        """Apply a ranking result in strict ``rank_tasks()`` order."""
        self._sync_context_badge(
            result.get("context", "growth"),
            float(result.get("importance_weight", 0.6)),
            float(result.get("urgency_weight", 0.4)),
        )
        self._sync_low_energy_button()

        counts = result.get("quadrant_counts") or {}
        summary_parts = [
            f"{q} {QUADRANTS[q]['icon']} {QUADRANTS[q]['name']}: {counts.get(q, 0)}"
            for q in _QUADRANT_ORDER
        ]
        self.quadrant_summary_label.setText("   ·   ".join(summary_parts))

        ranked = result.get("all_tasks_ranked") or []
        if not ranked:
            self._priority_note = self._explain(result.get("_reason"))
            self._order = self._unranked_tasks()
        else:
            self._priority_note = (
                self._explain(result.get("_reason")) if result.get("_reason") else ""
            )
            # Strict rank_tasks() ordering: imminent tier first, then do_now_score.
            self._order = list(ranked)

        self._apply_status()
        self._render(self._order)
        self._report_data_issues()

    @staticmethod
    def _explain(reason: str | None) -> str:
        if not reason or reason == "No tasks found":
            return ""
        return f"Showing tasks unranked — {reason}"

    def _unranked_tasks(self) -> list:
        try:
            return [t for t in load_tasks() if isinstance(t, dict)]
        except Exception as e:
            self._status_message = f"Could not load tasks: {e}"
            return []

    def _render(self, tasks):
        self.tasks_list_widget.clear()
        self._text_to_task = {}
        for task in tasks:
            self._add_task_row(task)

    def _add_task_row(self, task: dict) -> None:
        title = str(task.get("title") or "untitled")
        rank = task.get("rank")
        quad = str(task.get("quadrant") or "")
        quad_icon = QUADRANTS.get(quad, {}).get("icon", "")
        prefix = f"#{rank}  " if rank is not None else ""
        quad_badge = f"[{quad} {quad_icon}]  " if quad else ""

        flags: list[str] = []
        if task.get("imminent"):
            flags.append("[IMMINENT]")
        if task.get("stalled_boost_applied"):
            flags.append("[STALLED BOOST]")
        if task.get("fits_now") is False:
            flags.append("[HEAVY FIT]")
        flag_suffix = f"  {' '.join(flags)}" if flags else ""

        display = f"{prefix}{quad_badge}{title}{flag_suffix}"

        meta_parts: list[str] = []
        if "do_now_score" in task:
            meta_parts.append(f"do-now {float(task['do_now_score']):.2f}")
        meta_parts.append(f"weight: {task.get('cognitive_weight', 'medium')}")
        if task.get("goal_name"):
            meta_parts.append(f"goal: {task['goal_name']}")
        if task.get("deadline"):
            meta_parts.append(f"due {task['deadline']}")
        if task.get("fits_now") is False:
            meta_parts.append("heavy for low-energy")
        meta_line = " · ".join(meta_parts)

        item = QListWidgetItem(display)
        key = task.get("id") or title
        item.setData(Qt.UserRole, key)
        item.setData(_ROW_KIND_ROLE, "task")
        item.setData(_QUADRANT_ROLE, quad or None)
        item.setData(_REASON_ROLE, meta_line)
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        tooltip = str(task.get("reason") or meta_line)
        if tooltip:
            item.setToolTip(tooltip)
        self.tasks_list_widget.addItem(item)
        self._text_to_task[key] = task

    def _selected(self):
        item = self.tasks_list_widget.currentItem()
        if item is None or item.data(_ROW_KIND_ROLE) != "task":
            self._set_status("Select a task first.")
            return None
        return item.data(Qt.UserRole)

    def _on_complete(self):
        task_id = self._selected()
        if task_id is None:
            return
        task = self._text_to_task.get(task_id) or {}
        title = task.get("title", "")
        try:
            mark_task_completed(task_id=task_id)
            self._set_status(f"Completed: {title}")
        except ValueError as e:
            self._set_status(str(e))
        except OSError as e:
            self._report_write_failure(get_tasks_file_path("tasks.json"), e)
        self._refresh_list()

    def _on_remove(self):
        task_id = self._selected()
        if task_id is None:
            return
        task = self._text_to_task.get(task_id) or {}
        title = task.get("title", "")
        try:
            remove_tasks(task_id=task_id)
            if (
                self._pending_goal_suggestion is not None
                and self._pending_goal_suggestion[0] == task_id
            ):
                self._dismiss_goal_suggestion()
            self._set_status(f"Removed: {title}")
        except ValueError as e:
            self._set_status(str(e))
        except OSError as e:
            self._report_write_failure(get_tasks_file_path("tasks.json"), e)
        self._refresh_list()

    def _report_write_failure(self, path: str, error: OSError) -> None:
        record_issue(DataIssue("write_failed", Path(path), detail=str(error)))
        self._set_status(f"Changes could not be saved: {error}")

    def _on_edit(self):
        """Open a dialog to edit title, deadline, cognitive weight, and linked goal."""
        task_id = self._selected()
        if task_id is None:
            return

        task = self._text_to_task.get(task_id)
        if task is None:
            self._set_status("Could not find task data.")
            return
        title = task.get("title", "")
        current_deadline = task.get("deadline")
        current_weight = task.get("cognitive_weight", "medium")
        current_goal_id = task.get("goal_id")

        dialog = QDialog(self)
        dialog.setWindowTitle(tr("Edit Task"))
        dialog.setModal(True)
        form = QFormLayout(dialog)

        title_edit = QLineEdit(title)
        form.addRow(tr("Title:"), title_edit)

        deadline_check = QCheckBox(tr("Set deadline:"))
        deadline_edit = QDateEdit()
        deadline_edit.setCalendarPopup(True)
        deadline_edit.setDisplayFormat("yyyy-MM-dd")
        current_deadline = current_deadline if isinstance(current_deadline, str) else ""
        deadline_date = current_deadline[:10]
        deadline_time = current_deadline[10:]
        parsed = QDate.fromString(deadline_date, "yyyy-MM-dd")
        has_deadline = parsed.isValid()
        deadline_check.setChecked(has_deadline)
        deadline_edit.setEnabled(has_deadline)
        deadline_edit.setDate(parsed if has_deadline else QDate.currentDate())
        deadline_check.toggled.connect(deadline_edit.setEnabled)
        form.addRow(deadline_check, deadline_edit)

        weight_combo = _make_weight_combo(current_weight)
        form.addRow(tr("Cognitive weight:"), weight_combo)

        goal_combo = QComboBox()
        goal_combo.addItem(tr("No goal (unlinked)"), None)
        for goal in load_goals():
            goal_combo.addItem(f"{goal.text} (impact {goal.impact}/5)", goal.id)
        _select_combo_value(goal_combo, current_goal_id)
        form.addRow(tr("Goal:"), goal_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)

        if dialog.exec() != QDialog.Accepted:
            return

        new_title = title_edit.text().strip()
        if not new_title:
            self._set_status(tr("Title is required."))
            return

        if deadline_check.isChecked():
            picked = deadline_edit.date().toString("yyyy-MM-dd")
            new_deadline = (
                None
                if has_deadline and picked == deadline_date
                else picked + (deadline_time if has_deadline else "")
            )
        else:
            new_deadline = "" if current_deadline else None

        new_weight = weight_combo.currentData() or "medium"
        chosen_goal_id = goal_combo.currentData()

        try:
            edit_task(
                task_id=task_id,
                old_title=title,
                new_title=new_title,
                new_deadline=new_deadline,
                cognitive_weight=new_weight,
            )
            if chosen_goal_id != current_goal_id:
                set_task_goal(task_id, chosen_goal_id)
            self._set_status(f"Edited: {new_title}")
        except ValueError as e:
            self._set_status(str(e))
        except OSError as e:
            self._report_write_failure(get_tasks_file_path("tasks.json"), e)
        self._refresh_list()

    def _show_goal_suggestion_banner(
        self, task_id: str, task_title: str, match, goal_text: str
    ) -> None:
        self._pending_goal_suggestion = (task_id, task_title, match, goal_text)
        self.goal_suggest_label.setText(f"Suggested goal: '{goal_text}'")
        self.goal_suggest_bar.setVisible(True)

    def _dismiss_goal_suggestion(self) -> None:
        self._pending_goal_suggestion = None
        self.goal_suggest_label.clear()
        self.goal_suggest_bar.setVisible(False)

    def _on_confirm_suggested_goal(self) -> None:
        pending = self._pending_goal_suggestion
        if pending is None:
            return
        task_id, task_title, match, goal_text = pending
        try:
            confirm_task_goal(task_id, match)
            self._set_status(f"Linked '{task_title}' to goal: {goal_text}")
        except (ValueError, OSError) as e:
            self._set_status(f"Could not link goal: {e}")
        self._dismiss_goal_suggestion()
        self._refresh_list()

    def _on_add(self):
        title = self.title_input.text().strip()
        if not title:
            self._set_status(tr("Title is required."))
            return

        weight = self.weight_combo.currentData() or "medium"
        deadline = (
            self.deadline_edit.date().toString("yyyy-MM-dd")
            if self.deadline_checkbox.isChecked()
            else None
        )

        try:
            saved, match = create_task_with_goal_match(
                title,
                weight,
                deadline=deadline,
                task_type=DEFAULT_CATEGORY,
                embedder=self._embedder,
            )
        except ValueError as e:
            self._set_status(str(e))
            return
        except OSError as e:
            self._report_write_failure(get_tasks_file_path("tasks.json"), e)
            return

        self.title_input.clear()
        self.deadline_checkbox.setChecked(False)
        self.deadline_edit.setDate(QDate.currentDate())
        _select_combo_value(self.weight_combo, "medium")

        goals_by_id = {g.id: g for g in load_goals()}
        if match.outcome is MatchOutcome.AUTO and match.goal_id in goals_by_id:
            self._dismiss_goal_suggestion()
            goal = goals_by_id[match.goal_id]
            self._set_status(
                f"Added '{saved['title']}' (auto-linked to goal: {goal.text})"
            )
        elif match.outcome is MatchOutcome.SUGGEST and match.goal_id in goals_by_id:
            goal = goals_by_id[match.goal_id]
            self._show_goal_suggestion_banner(
                saved["id"], saved["title"], match, goal.text
            )
            self._set_status(f"Added '{saved['title']}'")
        else:
            self._dismiss_goal_suggestion()
            self._set_status(f"Added '{saved['title']}'")

        self._refresh_list()


class GoalsManagerWindow(QWidget):
    """Atomic persona goals manager backed by ``goal_engine`` and ``src/system_sl/core/goals.py``."""

    goals_changed = Signal()

    def __init__(self, *, embedder=None):
        super().__init__()
        self.setWindowTitle("Atomic Goals Manager")
        self.setMinimumSize(QSize(740, 460))
        self._embedder = embedder

        root = QVBoxLayout(self)

        self.header_label = QLabel("Atomic Persona Goals")
        header_font = QFont(self.header_label.font())
        header_font.setBold(True)
        header_font.setPointSize(max(11, header_font.pointSize() + 1))
        self.header_label.setFont(header_font)
        root.addWidget(self.header_label)

        self.subtitle_label = QLabel(
            "Define concrete goals (impact 1–5). Tasks automatically align to your goals."
        )
        self.subtitle_label.setWordWrap(True)
        root.addWidget(self.subtitle_label)

        # Add goal bar
        add_row = QHBoxLayout()
        self.goal_input = QLineEdit()
        self.goal_input.setPlaceholderText("Atomic goal (e.g. 'Learn Docker')")
        self.goal_input.returnPressed.connect(self._on_add_goal)

        self.impact_combo = _make_impact_combo(3)

        self.add_goal_button = QPushButton()
        self.add_goal_button.setIcon(get_icon("add"))
        self.add_goal_button.setText("Add Goal")
        self.add_goal_button.clicked.connect(self._on_add_goal)

        add_row.addWidget(self.goal_input, stretch=1)
        add_row.addWidget(QLabel("Impact:"))
        add_row.addWidget(self.impact_combo)
        add_row.addWidget(self.add_goal_button)
        root.addLayout(add_row)

        # Goals table
        self.goals_table = QTableWidget(0, 6)
        self.goals_table.setHorizontalHeaderLabels(
            ["Goal", "Impact", "Status", "Pending", "Last Done", "Snoozed"]
        )
        self.goals_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.goals_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.goals_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.goals_table.verticalHeader().setVisible(False)
        self.goals_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in range(1, 6):
            self.goals_table.horizontalHeader().setSectionResizeMode(
                col, QHeaderView.ResizeToContents
            )
        root.addWidget(self.goals_table, stretch=1)

        # Actions row
        actions_row = QHBoxLayout()
        self.edit_impact_button = QPushButton()
        self.edit_impact_button.setIcon(get_icon("edit"))
        self.edit_impact_button.setText("Edit Goal / Impact")
        self.edit_impact_button.clicked.connect(self._on_edit_goal)

        self.snooze_button = QPushButton()
        self.snooze_button.setIcon(get_icon("snooze"))
        self.snooze_button.setText("Snooze / Unsnooze")
        self.snooze_button.clicked.connect(self._on_snooze_goal)

        self.delete_button = QPushButton()
        self.delete_button.setIcon(get_icon("remove_task"))
        self.delete_button.setText("Delete")
        self.delete_button.clicked.connect(self._on_delete_goal)

        self.refresh_button = QPushButton()
        self.refresh_button.setIcon(get_icon("refresh"))
        self.refresh_button.setText("Refresh")
        self.refresh_button.clicked.connect(self.refresh_goals)

        actions_row.addWidget(self.edit_impact_button)
        actions_row.addWidget(self.snooze_button)
        actions_row.addWidget(self.delete_button)
        actions_row.addWidget(self.refresh_button)
        actions_row.addStretch(1)
        root.addLayout(actions_row)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.refresh_theme()
        self.refresh_goals()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_goals()

    def refresh_theme(self, tokens=None):
        if tokens is None:
            tokens = get_current_theme_tokens()
        primary = tokens.get("sys_color_primary", "#00d9ff")
        text_secondary = tokens.get("sys_color_text_secondary", "#b3d4ff")
        self.header_label.setStyleSheet(f"font-size: 16px; font-weight: bold; color: {primary};")
        self.subtitle_label.setStyleSheet(f"font-size: 12px; color: {text_secondary};")

    def refresh_goals(self, *, today: date | None = None) -> None:
        current_day = today or date.today()
        goals = load_goals()
        settings = load_goal_settings()
        all_tasks = load_all_goal_tasks(default_date=current_day)

        self.goals_table.setRowCount(len(goals))
        for row, goal in enumerate(goals):
            status = evaluate_goal(goal, all_tasks, current_day, settings)
            state_label, state_color = _GOAL_STATE_DISPLAY.get(
                status.state, (status.state.value.upper(), "#d6e7ff")
            )

            goal_item = QTableWidgetItem(goal.text)
            goal_item.setData(Qt.UserRole, goal.id)

            impact_item = QTableWidgetItem(f"{goal.impact}/5")
            impact_item.setTextAlignment(Qt.AlignCenter)

            status_item = QTableWidgetItem(state_label)
            status_item.setTextAlignment(Qt.AlignCenter)
            status_item.setForeground(QColor(state_color))
            if status.message:
                status_item.setToolTip(status.message)
                goal_item.setToolTip(status.message)

            pending_item = QTableWidgetItem(str(status.pending_count))
            pending_item.setTextAlignment(Qt.AlignCenter)

            last_done_item = QTableWidgetItem(f"{status.days_since_completion}d ago")
            last_done_item.setTextAlignment(Qt.AlignCenter)

            snoozed_text = (
                goal.snooze_until.isoformat()
                if is_snoozed(goal, current_day) and goal.snooze_until
                else "—"
            )
            snoozed_item = QTableWidgetItem(snoozed_text)
            snoozed_item.setTextAlignment(Qt.AlignCenter)

            self.goals_table.setItem(row, 0, goal_item)
            self.goals_table.setItem(row, 1, impact_item)
            self.goals_table.setItem(row, 2, status_item)
            self.goals_table.setItem(row, 3, pending_item)
            self.goals_table.setItem(row, 4, last_done_item)
            self.goals_table.setItem(row, 5, snoozed_item)

    def _selected_goal_id(self) -> str | None:
        row = self.goals_table.currentRow()
        if row < 0:
            self.status_label.setText("Select a goal first.")
            return None
        item = self.goals_table.item(row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    def _on_add_goal(self) -> None:
        text = self.goal_input.text().strip()
        if not text:
            self.status_label.setText("Goal text is required.")
            return
        impact = int(self.impact_combo.currentData() or 3)
        try:
            created = add_goal(text, impact, embedder=self._embedder)
        except (ValueError, OSError) as exc:
            self.status_label.setText(f"Could not add goal: {exc}")
            return
        self.goal_input.clear()
        _select_combo_value(self.impact_combo, 3)
        self.status_label.setText(
            f"Added goal '{created.text}' (impact {created.impact}/5)."
        )
        self.refresh_goals()
        self.goals_changed.emit()

    def _on_edit_goal(self) -> None:
        goal_id = self._selected_goal_id()
        if not goal_id:
            return
        goal = next((g for g in load_goals() if g.id == goal_id), None)
        if goal is None:
            self.status_label.setText("Goal not found.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Edit Goal")
        dialog.setModal(True)
        form = QFormLayout(dialog)

        text_edit = QLineEdit(goal.text)
        impact_combo = _make_impact_combo(goal.impact)
        form.addRow("Goal:", text_edit)
        form.addRow("Impact (1–5):", impact_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)

        if dialog.exec() != QDialog.Accepted:
            return
        new_text = text_edit.text().strip()
        if not new_text:
            self.status_label.setText("Goal text is required.")
            return
        new_impact = int(impact_combo.currentData() or goal.impact)
        try:
            updated = update_goal(
                goal_id,
                text=new_text,
                impact=new_impact,
                embedder=self._embedder,
            )
            self.status_label.setText(
                f"Updated '{updated.text}' (impact {updated.impact}/5)."
            )
            self.refresh_goals()
            self.goals_changed.emit()
        except (ValueError, OSError) as exc:
            self.status_label.setText(f"Could not update goal: {exc}")

    def _on_snooze_goal(self) -> None:
        goal_id = self._selected_goal_id()
        if not goal_id:
            return
        goal = next((g for g in load_goals() if g.id == goal_id), None)
        if goal is None:
            self.status_label.setText("Goal not found.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Snooze Goal Reminders")
        dialog.setModal(True)
        form = QFormLayout(dialog)

        duration_combo = QComboBox()
        duration_combo.addItem("3 days", 3)
        duration_combo.addItem("7 days", 7)
        duration_combo.addItem("14 days", 14)
        duration_combo.addItem("Clear snooze", 0)
        form.addRow(f"Goal '{goal.text}':", duration_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)

        if dialog.exec() != QDialog.Accepted:
            return
        days = int(duration_combo.currentData())
        try:
            if days == 0:
                cleared = update_goal(goal_id, clear_snooze=True)
                self.status_label.setText(f"Cleared snooze for '{cleared.text}'.")
            else:
                snoozed = snooze_goal(goal_id, days)
                self.status_label.setText(
                    f"Snoozed '{snoozed.text}' until {snoozed.snooze_until}."
                )
            self.refresh_goals()
            self.goals_changed.emit()
        except (ValueError, OSError) as exc:
            self.status_label.setText(f"Could not snooze goal: {exc}")

    def _on_delete_goal(self) -> None:
        goal_id = self._selected_goal_id()
        if not goal_id:
            return
        goal = next((g for g in load_goals() if g.id == goal_id), None)
        if goal is None:
            self.status_label.setText("Goal not found.")
            return
        answer = QMessageBox.question(
            self,
            "Delete Goal",
            f"Delete goal '{goal.text}'? Any linked tasks will be unlinked.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.delete_goal_by_id(goal_id)

    def delete_goal_by_id(self, goal_id: str) -> None:
        """Remove ``goal_id``, refresh the table, and emit ``goals_changed``."""
        try:
            removed = remove_goal(goal_id)
            self.status_label.setText(f"Deleted goal '{removed.text}'.")
            self.refresh_goals()
            self.goals_changed.emit()
        except (ValueError, OSError) as exc:
            self.status_label.setText(f"Could not delete goal: {exc}")


class GoalRemindersDialog(QDialog):
    """Non-modal startup dialog presenting due ``STALLED`` / ``EMPTY`` goal reminders."""

    manage_goals_requested = Signal()
    snoozed = Signal()

    def __init__(
        self,
        reminders: list[tuple],
        *,
        today: date | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Goal Neglect Reminders")
        self.setMinimumSize(QSize(560, 260))
        self._today = today or date.today()
        self._row_status_labels: dict[str, QLabel] = {}

        root = QVBoxLayout(self)
        heading = QLabel("Goals needing attention")
        heading_font = QFont(heading.font())
        heading_font.setBold(True)
        heading_font.setPointSize(max(11, heading_font.pointSize() + 1))
        heading.setFont(heading_font)
        root.addWidget(heading)

        for goal, status in reminders:
            row_frame = QFrame()
            row_frame.setFrameShape(QFrame.StyledPanel)
            row_layout = QHBoxLayout(row_frame)
            row_layout.setContentsMargins(8, 6, 8, 6)

            state_label, state_color = _GOAL_STATE_DISPLAY.get(
                status.state, (status.state.value.upper(), "#f59e0b")
            )
            badge = QLabel(state_label)
            badge.setStyleSheet(
                f"padding: 2px 6px; border-radius: 3px; font-weight: bold; "
                f"font-size: 11px; color: #04121a; background-color: {state_color};"
            )
            row_layout.addWidget(badge)

            msg_label = QLabel(f"{status.message} (impact {goal.impact}/5)")
            msg_label.setTextFormat(Qt.PlainText)
            msg_label.setWordWrap(True)
            row_layout.addWidget(msg_label, stretch=1)
            self._row_status_labels[goal.id] = msg_label

            snooze_3 = QPushButton("Snooze 3d")
            snooze_3.clicked.connect(
                lambda _checked=False, gid=goal.id: self.snooze_goal_for(gid, 3)
            )
            snooze_7 = QPushButton("Snooze 7d")
            snooze_7.clicked.connect(
                lambda _checked=False, gid=goal.id: self.snooze_goal_for(gid, 7)
            )
            row_layout.addWidget(snooze_3)
            row_layout.addWidget(snooze_7)
            root.addWidget(row_frame)

        root.addStretch(1)

        footer = QHBoxLayout()
        manage_btn = QPushButton("Manage Goals")
        manage_btn.setIcon(get_icon("goals"))
        manage_btn.clicked.connect(self._on_manage_goals)

        dismiss_btn = QPushButton("Dismiss")
        dismiss_btn.setIcon(get_icon("close"))
        dismiss_btn.clicked.connect(self.close)

        footer.addWidget(manage_btn)
        footer.addStretch(1)
        footer.addWidget(dismiss_btn)
        root.addLayout(footer)

    def snooze_goal_for(self, goal_id: str, days: int) -> None:
        updated = snooze_goal(goal_id, days, today=self._today)
        label = self._row_status_labels.get(goal_id)
        if label is not None:
            label.setText(
                f"Snoozed '{updated.text}' until {updated.snooze_until}."
            )
        self.snoozed.emit()

    def _on_manage_goals(self) -> None:
        self.manage_goals_requested.emit()
        self.close()


class OnboardingWindow(QWidget):
    onboarding_complete = Signal(bool)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("System Awakening")
        self.setMinimumSize(QSize(640, 520))

        self.storage = PersonaStorageHandler()
        self.responses = []
        self.current_index = 0
        self._done = False

        self.questions = ONBOARDING_QUESTIONS

        self.stack = QStackedWidget()
        root = QVBoxLayout(self)
        root.addWidget(self.stack)

        self.welcome_page = self._build_welcome_page()
        self.question_page = self._build_question_page()
        self.completion_page = self._build_completion_page()

        self.stack.addWidget(self.welcome_page)
        self.stack.addWidget(self.question_page)
        self.stack.addWidget(self.completion_page)

        self.stack.setCurrentIndex(0)

        # Apply theme colors based on the selected theme mode.
        self._tokens = get_current_theme_tokens()
        self.refresh_theme()

    def _build_welcome_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(40, 40, 40, 40)

        self.welcome_title = QLabel("THE SYSTEM AWAKENS")
        self.welcome_title.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.welcome_title)

        body = QLabel(
            '"Arise, Player."\n\n'
            "Before you begin your journey, the SYSTEM must understand "
            "who you are and what you seek to achieve.\n\n"
            "The SYSTEM will ask you 10 questions to build your Player Profile. "
            "This profile will help prioritize quests aligned with YOUR goals.\n\n"
            "Answer with KEYWORDS, not sentences. "
            "Rate each answer's IMPACT on your journey (1-3)."
        )
        body.setWordWrap(True)
        body.setStyleSheet("font-size: 14px;")
        layout.addWidget(body)

        layout.addStretch(1)

        button_row = QHBoxLayout()
        begin_btn = QPushButton()
        begin_btn.setIcon(get_icon("begin"))
        begin_btn.setText("Begin")
        begin_btn.clicked.connect(self._on_begin)
        skip_btn = QPushButton()
        skip_btn.setIcon(get_icon("skip"))
        skip_btn.setText("Skip")
        skip_btn.clicked.connect(self._on_skip)
        button_row.addStretch(1)
        button_row.addWidget(begin_btn)
        button_row.addWidget(skip_btn)
        layout.addLayout(button_row)

        return page

    def _build_question_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 20, 30, 20)

        self.progress_bar = QProgressBar()
        layout.addWidget(self.progress_bar)

        self.quest_label = QLabel()
        self.quest_label.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(self.quest_label)

        self.question_label = QLabel()
        self.question_label.setWordWrap(True)
        self.question_label.setStyleSheet("font-size: 15px; padding: 10px 0;")
        layout.addWidget(self.question_label)

        self.hint_label = QLabel()
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet("font-size: 13px;")
        layout.addWidget(self.hint_label)

        self.answer_input = QLineEdit()
        self.answer_input.setPlaceholderText("Your Answer")
        self.answer_input.textChanged.connect(self._validate_input)
        layout.addWidget(self.answer_input)

        impact_label = QLabel("Impact Level:")
        impact_label.setStyleSheet("font-size: 13px; margin-top: 10px;")
        layout.addWidget(impact_label)

        impact_row = QHBoxLayout()
        self.impact_buttons = []
        for i, label in enumerate(["Low (1)", "Medium (2)", "High (3)"]):
            btn = QPushButton(label)
            btn.setProperty("impact", i + 1)
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.toggled.connect(self._validate_input)
            self.impact_buttons.append(btn)
            impact_row.addWidget(btn)
        self.impact_group = QButtonGroup()
        for i, btn in enumerate(self.impact_buttons):
            self.impact_group.addButton(btn, i + 1)
        impact_row.addStretch(1)
        layout.addLayout(impact_row)

        layout.addStretch(1)

        button_row = QHBoxLayout()
        self.back_button = QPushButton()
        self.back_button.setIcon(get_icon("back"))
        self.back_button.setText("Back")
        self.back_button.setMinimumHeight(36)
        self.back_button.clicked.connect(self._on_back)
        self.next_button = QPushButton()
        self.next_button.setIcon(get_icon("next"))
        self.next_button.setText("Next")
        self.next_button.setEnabled(False)
        self.next_button.setMinimumHeight(36)
        self.next_button.clicked.connect(self._on_next)
        button_row.addWidget(self.back_button)
        button_row.addStretch(1)
        button_row.addWidget(self.next_button)
        layout.addLayout(button_row)

        return page

    def _build_completion_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(40, 40, 40, 40)

        self.completion_title = QLabel("PLAYER PROFILE CREATED")
        self.completion_title.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.completion_title)

        self.completion_subtitle = QLabel('"The System has acknowledged your potential."')
        self.completion_subtitle.setAlignment(Qt.AlignCenter)
        self.completion_subtitle.setStyleSheet("font-size: 14px; margin-bottom: 20px;")
        layout.addWidget(self.completion_subtitle)

        summary_label = QLabel("Review and edit your answers before saving:")
        summary_label.setStyleSheet("font-size: 13px;")
        layout.addWidget(summary_label)

        # The summary is editable: the Player can correct a keyword or change
        # an impact rating before the profile is written.
        self.summary_table = QTableWidget(0, 3)
        self.summary_table.setHorizontalHeaderLabels(
            ["Category", "Answer", "Impact (1-3)"]
        )
        self.summary_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        self.summary_table.verticalHeader().setVisible(False)
        self.summary_table.setEditTriggers(
            QAbstractItemView.EditTrigger.AllEditTriggers
        )
        layout.addWidget(self.summary_table, 1)

        self.stats_label = QLabel()
        self.stats_label.setStyleSheet("font-size: 14px;")
        layout.addWidget(self.stats_label)

        completion_buttons = QHBoxLayout()
        completion_back = QPushButton()
        completion_back.setIcon(get_icon("back"))
        completion_back.setText("Back")
        completion_back.clicked.connect(self._on_completion_back)
        finish_btn = QPushButton()
        finish_btn.setIcon(get_icon("finish"))
        finish_btn.setText("Save Profile")
        finish_btn.setMinimumHeight(36)
        finish_btn.clicked.connect(self._on_finish)
        completion_buttons.addWidget(completion_back)
        completion_buttons.addStretch(1)
        completion_buttons.addWidget(finish_btn)
        layout.addLayout(completion_buttons)

        self.path_label = QLabel()
        self.path_label.setStyleSheet("font-size: 12px; margin-top: 10px;")
        self.path_label.setWordWrap(True)
        layout.addWidget(self.path_label)

        return page

    def refresh_theme(self, tokens=None):
        """Re-apply dynamic colors to all onboarding labels."""
        if tokens is None:
            tokens = get_current_theme_tokens()

        primary = tokens.get("sys_color_primary", "#00d9ff")
        text_secondary = tokens.get("sys_color_text_secondary", "#b3d4ff")

        self.welcome_title.setStyleSheet(
            f"font-size: 22px; font-weight: bold; color: {primary};"
        )
        self.quest_label.setStyleSheet(
            f"font-size: 16px; font-weight: bold; color: {primary};"
        )
        self.hint_label.setStyleSheet(
            f"color: {text_secondary}; font-size: 13px;"
        )
        self.completion_title.setStyleSheet(
            f"font-size: 22px; font-weight: bold; color: {primary};"
        )
        self.completion_subtitle.setStyleSheet(
            f"font-size: 14px; color: {text_secondary}; margin-bottom: 20px;"
        )
        self.path_label.setStyleSheet(
            f"font-size: 12px; color: {text_secondary}; margin-top: 10px;"
        )

    def _on_begin(self):
        # Re-running onboarding starts from the saved answers, so changing one
        # answer doesn't mean typing all the others again.
        self.responses = self.storage.load_saved_responses(self.questions)
        self.current_index = 0
        self._show_question()
        self.stack.setCurrentIndex(1)

    def _on_skip(self):
        self.storage.record_onboarding_declined()
        self._done = True
        self.onboarding_complete.emit(False)
        self.close()

    def _show_question(self):
        q = self.questions[self.current_index]
        n = len(self.questions)
        self.quest_label.setText(f"QUEST {q['id']}/{n} - {q['category']}")
        self.question_label.setText(q["question"])
        self.hint_label.setText(f"Example: {q['hint']}")
        existing = (
            self.responses[self.current_index]
            if self.current_index < len(self.responses)
            else None
        )
        self.answer_input.setText((existing or {}).get("answer", ""))
        self.impact_group.setExclusive(False)
        for btn in self.impact_buttons:
            btn.setChecked(
                bool(existing) and btn.property("impact") == existing.get("impact")
            )
        self.impact_group.setExclusive(True)
        self.back_button.setVisible(self.current_index > 0)
        self.next_button.setEnabled(False)
        self._validate_input()
        if self.current_index == n - 1:
            self.next_button.setText("Finish")
        else:
            self.next_button.setText("Next")
        self.progress_bar.setMaximum(n)
        self.progress_bar.setValue(self.current_index)
        self.progress_bar.setFormat(f"{self.current_index} / {n}")

    def _validate_input(self):
        has_text = len(self.answer_input.text().strip()) >= 3
        has_impact = self.impact_group.checkedId() != -1
        self.next_button.setEnabled(has_text and has_impact)

    def _on_next(self):
        answer = self.answer_input.text().strip().lower()
        impact = self.impact_group.checkedId()
        q = self.questions[self.current_index]

        response = {
            "question_id": q["id"],
            "category": q["category"],
            "question": q["question"],
            "answer": answer,
            "impact": impact,
        }
        if self.current_index < len(self.responses):
            self.responses[self.current_index] = response
        else:
            self.responses.append(response)

        if self.current_index < len(self.questions) - 1:
            self.current_index += 1
            self._show_question()
        else:
            self._show_completion()

    def _on_back(self):
        if self.current_index > 0:
            self.current_index -= 1
            self._show_question()

    def _show_completion(self):
        """Show every answer in an editable table; nothing is saved yet."""
        self.summary_table.setRowCount(len(self.questions))
        for row, q in enumerate(self.questions):
            existing = (
                self.responses[row]
                if row < len(self.responses)
                else {}
            )
            category = QTableWidgetItem(q["category"])
            category.setFlags(category.flags() & ~Qt.ItemFlag.ItemIsEditable)
            answer = QTableWidgetItem(str(existing.get("answer", "")))
            impact = QTableWidgetItem(
                str(existing.get("impact", ""))
            )
            self.summary_table.setItem(row, 0, category)
            self.summary_table.setItem(row, 1, answer)
            self.summary_table.setItem(row, 2, impact)

        high = sum(1 for r in self.responses if r.get("impact") == 3)
        medium = sum(1 for r in self.responses if r.get("impact") == 2)
        low = sum(1 for r in self.responses if r.get("impact") == 1)
        self.stats_label.setText(
            f"Core Attributes:      {high} (High Priority)\n"
            f"Secondary Attributes: {medium} (Medium Priority)\n"
            f"Support Attributes:   {low} (Low Priority)"
        )
        self.path_label.setText(
            f"Profile will be saved to: {self.storage.persona_file}"
        )
        self.stack.setCurrentIndex(2)

    def _on_completion_back(self):
        self.current_index = len(self.questions) - 1
        self._show_question()
        self.stack.setCurrentIndex(1)

    def _on_finish(self):
        responses = []
        for row, q in enumerate(self.questions):
            answer_item = self.summary_table.item(row, 1)
            impact_item = self.summary_table.item(row, 2)
            answer = (answer_item.text() if answer_item else "").strip().lower()
            try:
                impact = int((impact_item.text() if impact_item else "").strip())
            except (TypeError, ValueError):
                impact = 0
            if not answer or len(answer) < 3 or impact not in (1, 2, 3):
                QMessageBox.warning(
                    self,
                    "Incomplete profile",
                    f"Please give question {q['id']} an answer of at least 3 "
                    "characters and an impact of 1, 2 or 3.",
                )
                return
            responses.append(
                {
                    "question_id": q["id"],
                    "category": q["category"],
                    "question": q["question"],
                    "answer": answer,
                    "impact": impact,
                }
            )

        self.responses = responses
        stats = {
            "high_count": sum(1 for r in responses if r["impact"] == 3),
            "medium_count": sum(1 for r in responses if r["impact"] == 2),
            "low_count": sum(1 for r in responses if r["impact"] == 1),
        }
        self.storage.write_persona_profile(responses, stats)
        self._done = True
        self.onboarding_complete.emit(True)
        self.close()

    def closeEvent(self, event):
        if not self._done:
            self._done = True
            self.onboarding_complete.emit(False)
        super().closeEvent(event)


class BatchProposalDialog(QDialog):
    """Dialog for reviewing and confirming multiple tasks from a document upload.

    Non-modal: use show() and connect to confirmed/cancelled signals.
    """

    confirmed = Signal(list)  # list of selected task dicts
    cancelled = Signal()

    def __init__(self, tasks: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Confirm Tasks from Document")
        self.setMinimumSize(700, 500)
        # Non-modal: don't call setModal(True). As a child of the chat panel
        # it already stays above the app window, without covering others.
        # Exactly one of confirmed/cancelled is emitted, however it closes.
        self._decided = False

        tokens = get_current_theme_tokens()
        self._duplicate_tint = self._tint_for(tokens)
        self._duplicate_rows: list[int] = []

        self._original_tasks = tasks
        self._existing_titles = {str(task.get("title", "")) for task in load_tasks()}

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        # Header label
        header = QLabel(f"Review {len(tasks)} task(s) extracted from document:")
        self._header = header
        self._style_header(tokens)
        root.addWidget(header)

        # Table widget
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["", "Task Title", "Category", "Deadline (YYYY-MM-DD)"])
        self.table.setRowCount(len(tasks))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(True)

        # Set checkbox column header icon
        header_item = QTableWidgetItem()
        header_item.setIcon(get_icon("complete", size=14))
        self.table.setHorizontalHeaderItem(0, header_item)

        for row, task in enumerate(tasks):
            # Checkbox column
            checkbox_item = QTableWidgetItem()
            checkbox_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            checkbox_item.setCheckState(Qt.Checked)  # Default checked
            self.table.setItem(row, 0, checkbox_item)

            # Title column (editable)
            title = task.get("title", "")
            title_item = QTableWidgetItem(title)
            title_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
            self.table.setItem(row, 1, title_item)

            # Category column (editable)
            category = task.get("category", "study")
            category_item = QTableWidgetItem(category)
            category_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
            self.table.setItem(row, 2, category_item)

            # Deadline column (editable, validated)
            deadline = task.get("deadline", "") or ""
            deadline_item = QTableWidgetItem(deadline)
            deadline_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
            self.table.setItem(row, 3, deadline_item)

            # Highlight duplicates
            if title in self._existing_titles:
                self._duplicate_rows.append(row)
                for col in range(4):
                    item = self.table.item(row, col)
                    if item:
                        item.setBackground(self._duplicate_tint)
                        item.setToolTip("Task with this title already exists — adding will update its deadline")

        root.addWidget(self.table, stretch=1)

        # Buttons row
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self.select_all_btn = QPushButton()
        self.select_all_btn.setIcon(get_icon("select_all"))
        self.select_all_btn.setText("Select All")
        self.select_all_btn.clicked.connect(self._select_all)
        btn_row.addWidget(self.select_all_btn)

        self.deselect_all_btn = QPushButton()
        self.deselect_all_btn.setIcon(get_icon("deselect_all"))
        self.deselect_all_btn.setText("Deselect All")
        self.deselect_all_btn.clicked.connect(self._deselect_all)
        btn_row.addWidget(self.deselect_all_btn)

        btn_row.addStretch(1)

        # Custom buttons instead of QDialogButtonBox for non-modal behavior
        self.ok_btn = QPushButton()
        self.ok_btn.setIcon(get_icon("confirm_add"))
        self.ok_btn.setText("Add Selected Tasks")
        self.ok_btn.clicked.connect(self._on_accept)
        btn_row.addWidget(self.ok_btn)

        self.cancel_btn = QPushButton()
        self.cancel_btn.setIcon(get_icon("cancel"))
        self.cancel_btn.setText("Cancel")
        self.cancel_btn.clicked.connect(self._on_cancel)
        btn_row.addWidget(self.cancel_btn)

        root.addLayout(btn_row)

    @staticmethod
    def _tint_for(tokens: dict) -> QColor:
        tint = QColor(tokens.get("sys_color_alert", "#ff6b8a"))
        tint.setAlpha(70)
        return tint

    def _style_header(self, tokens: dict) -> None:
        self._header.setStyleSheet(
            "font-weight: bold; font-size: 13px; "
            f"color: {tokens.get('sys_color_text_main', '#d6e7ff')};"
        )

    def refresh_theme(self, tokens: dict | None = None) -> None:
        """Recolour the header and the duplicate-row tint for a new palette."""
        tokens = tokens or get_current_theme_tokens()
        self._style_header(tokens)
        self._duplicate_tint = self._tint_for(tokens)
        for row in self._duplicate_rows:
            for col in range(self.table.columnCount()):
                item = self.table.item(row, col)
                if item:
                    item.setBackground(self._duplicate_tint)

    def _select_all(self) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item:
                item.setCheckState(Qt.Checked)

    def _deselect_all(self) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item:
                item.setCheckState(Qt.Unchecked)

    def _on_accept(self) -> None:
        """Validate all selected rows before emitting confirmed."""
        selected_tasks = self.get_selected_tasks()

        # Validate deadlines for selected tasks
        invalid_deadlines = []
        for row, task in selected_tasks:
            deadline_item = self.table.item(row, 3)
            deadline = deadline_item.text().strip() if deadline_item else ""
            if deadline:
                # Basic format validation
                if not QRegularExpression(r"^\d{4}-\d{2}-\d{2}$").match(deadline).hasMatch():
                    invalid_deadlines.append(f"Row {row + 1}: invalid date format '{deadline}' (expected YYYY-MM-DD)")

        if invalid_deadlines:
            QMessageBox.warning(self, "Invalid Deadlines", "\n".join(invalid_deadlines))
            return

        self._decided = True
        self.confirmed.emit([task for _row, task in selected_tasks])
        self.close()

    def _on_cancel(self) -> None:
        if not self._decided:
            self._decided = True
            self.cancelled.emit()
        self.close()

    def reject(self) -> None:
        """Esc counts as Cancel, so the proposal is recorded as declined."""
        self._on_cancel()

    def closeEvent(self, event) -> None:
        """Closing with the window's X also counts as Cancel."""
        if not self._decided:
            self._decided = True
            self.cancelled.emit()
        super().closeEvent(event)

    def get_selected_tasks(self) -> list[tuple[int, dict]]:
        """Return list of (row_index, task_dict) for checked rows."""
        result = []
        for row in range(self.table.rowCount()):
            checkbox = self.table.item(row, 0)
            if checkbox and checkbox.checkState() == Qt.Checked:
                title_item = self.table.item(row, 1)
                category_item = self.table.item(row, 2)
                deadline_item = self.table.item(row, 3)

                title = title_item.text().strip() if title_item else ""
                category = category_item.text().strip().lower() if category_item else "study"
                deadline = deadline_item.text().strip() if deadline_item else ""

                if title:
                    result.append((
                        row,
                        {
                            "title": title,
                            "category": category,
                            "deadline": deadline if deadline else None,
                            # Which proposed task this row was, so skipped
                            # rows are known even after a title edit.
                            "source_index": row,
                        }
                    ))
        return result
