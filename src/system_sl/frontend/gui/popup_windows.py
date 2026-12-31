import logging
import os
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import (
    QDate,
    QDateTime,
    QEvent,
    QMimeData,
    QObject,
    QPoint,
    QRect,
    QSize,
    Qt,
    QSettings,
    QThread,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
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
    get_due_reminders,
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

from system_sl.core.priority_engine_new import run_prioritization
from system_sl.core.tasks import (
    clean_deadline_value,
    confirm_task_goal,
    create_task_with_goal_match,
    edit_task,
    load_all_goal_tasks,
    load_tasks,
    mark_task_completed,
    remove_tasks,
    set_task_goal,
    set_task_notes,
    set_task_quadrant_override,
)
from system_sl.frontend.gui.data_issue_reporter import (
    drain_data_issues,
    latest_data_issue_summary,
)
from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import get_current_theme_tokens, get_dialog_stylesheet
from system_sl.frontend.gui.toast import show_toast
from system_sl.utils.data_health import DataIssue, record_issue
from system_sl.utils.i18n import tr
from system_sl.utils.paths import get_tasks_file_path
from system_sl.utils.task_display import (
    CONTEXT_COLORS as _CONTEXT_COLORS,
    QUADRANT_DISPLAY as _QUADRANT_CONFIG,
    compact_task_badges as _compact_task_badges,
    format_context_banner as _format_context_banner,
    quadrant_accent as _shared_quadrant_accent,
    why_here_reason as _why_here_reason,
)
from system_sl.utils.worker_threads import new_worker_thread, run_in_background

# Serializes background task/goal mutations so concurrent adds/edits never race.
_mutation_lock = threading.Lock()

# GUI-added tasks no longer carry a user-chosen category — the model assigns one
# later. Until then they land in this default bucket.
DEFAULT_CATEGORY = "general"

log = logging.getLogger(__name__)


def _dialog_parent(widget: QWidget) -> QWidget:
    """Parent a modal to the top-level window, even for a page inside a tab.

    A dialog parented to a tab page can be hidden behind another tab or left
    with no visible owner; the top-level window is always the right owner.
    """
    return widget.window() or widget


_QUADRANT_ORDER = ("Q1", "Q2", "Q3", "Q4")

# Extra item roles. Qt.UserRole holds the stable task id/key.
_ROW_KIND_ROLE = Qt.UserRole + 1
_QUADRANT_ROLE = Qt.UserRole + 2
_REASON_ROLE = Qt.UserRole + 3
_RANK_ROLE = Qt.UserRole + 4
_TASK_META_ROLE = Qt.UserRole + 5
_LOCAL_RANK_ROLE = Qt.UserRole + 6
_INTENSITY_ROLE = Qt.UserRole + 7
_CATEGORY_ROLE = Qt.UserRole + 8
_DEADLINE_ROLE = Qt.UserRole + 9
_WEIGHT_ROLE = Qt.UserRole + 10
_DONE_ROLE = Qt.UserRole + 11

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

# Icon (from the project's FontAwesome iconpack) used alongside each context badge.
_CONTEXT_ICONS = {
    "growth": "energy",
    "pressure": "warning",
    "recovery": "success",
}

# ``goal_engine`` pulls in NumPy. The Tasks window is opened long before the
# Goals window, so its import is deferred to the functions that show goal
# state instead of running on the Tasks-tab start-up path.
_goal_state_display_cache: dict | None = None


def _goal_state_display() -> dict:
    global _goal_state_display_cache
    if _goal_state_display_cache is None:
        from goal_engine import GoalState

        _goal_state_display_cache = {
            GoalState.ON_TRACK: ("ON TRACK", "#22c55e"),
            GoalState.STALLED: ("STALLED", "#f59e0b"),
            GoalState.EMPTY: ("EMPTY", "#ef4444"),
        }
    return _goal_state_display_cache

# Goal neglect reminders use a theme-coloured chip instead of the loud red /
# yellow filled badges (those colours stay only as table text colours above).
_REMINDER_STATE_ICONS = {
    "stalled": "warning",
    "empty": "info",
}


def _make_reminder_chip(state_label: str, state, message: str) -> QFrame:
    """Small themed status chip used by the goal neglect reminder dialog."""
    chip = QFrame()
    chip.setObjectName("goalStateChip")
    chip_layout = QHBoxLayout(chip)
    chip_layout.setContentsMargins(0, 0, 0, 0)
    chip_layout.setSpacing(4)

    icon_label = QLabel()
    icon_label.setPixmap(
        get_icon(
            _REMINDER_STATE_ICONS.get(getattr(state, "value", ""), "info"),
            role="sys_color_button_text",
            size=12,
        ).pixmap(QSize(12, 12))
    )
    chip_layout.addWidget(icon_label)

    text = QLabel(state_label)
    text.setObjectName("goalStateText")
    chip_layout.addWidget(text)
    chip.setToolTip(message)
    return chip


def _select_combo_value(combo: QComboBox, value) -> None:
    index = combo.findData(value)
    combo.setCurrentIndex(index if index >= 0 else 0)


def _make_weight_combo(value: str = "medium") -> QComboBox:
    combo = _ArrowComboBox()
    for label, weight in _WEIGHT_OPTIONS:
        combo.addItem(label, weight)
    normalized = str(value or "medium").lower()
    if normalized not in ("light", "medium", "heavy"):
        normalized = "medium"
    _select_combo_value(combo, normalized)
    return combo


def _make_impact_combo(value: int = 3) -> QComboBox:
    combo = _ArrowComboBox()
    for label, level in _IMPACT_OPTIONS:
        combo.addItem(label, level)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 5:
        value = 3
    _select_combo_value(combo, value)
    return combo


class _ArrowComboBox(QComboBox):
    """QComboBox that paints a clean down-chevron arrow on the right edge.

    Qt's ``QComboBox::down-arrow`` QSS subcontrol is unreliable across styles
    (it often paints a solid block instead of respecting transparency), so we
    draw the chevron manually with QPainter here.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        # Qt's down-arrow is suppressed by the shared QSS so our chevron is
        # the only one painted.

    def paintEvent(self, event):
        super().paintEvent(event)
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QColor, QPainter, QPen

        tokens = get_current_theme_tokens()
        arrow_color = tokens.get("sys_color_button_text", "#8db8fb")

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = QPen(QColor(arrow_color), 2.5)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)

        w = self.width()
        h = self.height()
        x = w - 22
        y = h // 2 - 3
        # Down chevron: top-left -> bottom-center -> top-right
        painter.drawLine(x, y, x + 7, y + 6)
        painter.drawLine(x + 7, y + 6, x + 14, y)
        painter.end()


def _make_optional_deadline(
    initial: QDate | None = None, label: str = "Deadline"
) -> tuple[QCheckBox, QDateEdit]:
    """Checkbox + date edit for an optional deadline.

    The edit defaults to today's system date (and the calendar opens
    there), but only counts when the checkbox is ticked — so "no
    deadline" is an explicit, visible state instead of a far-past
    sentinel date. ``initial`` ticks the box and pre-fills the edit.
    """
    checkbox = QCheckBox(label)
    edit = QDateEdit()
    edit.setCalendarPopup(True)
    edit.setDisplayFormat("yyyy-MM-dd")
    has_initial = isinstance(initial, QDate) and initial.isValid()
    edit.setDate(initial if has_initial else QDate.currentDate())
    checkbox.setChecked(has_initial)
    edit.setEnabled(has_initial)
    checkbox.toggled.connect(edit.setEnabled)
    return checkbox, edit


def _deadline_edit_value(checkbox: QCheckBox, edit: QDateEdit) -> QDate | None:
    """The picked date, or None when the deadline box is unticked."""
    return edit.date() if checkbox.isChecked() else None


class _TaskRowDelegate(QStyledItemDelegate):
    """Task row: rank, intensity bar, priority flag, title, badges, deadline, #domain chip and G action."""
    """Task row: rank, priority flag, title, #domain chip, deadline and G action."""

    def __init__(self, parent=None, rank_chip_width: int = 0, on_convert_to_goal=None):
        super().__init__(parent)
        self._rank_chip_width = rank_chip_width
        self._on_convert_to_goal = on_convert_to_goal
        self._goal_rects: dict[int, QRect] = {}

    def set_summary(self, text: str) -> None:
        self.summary_label.setText(text)

    def set_rank_chip_width(self, width: int) -> None:
        self._rank_chip_width = width

    @staticmethod
    def _build_badges(meta: dict) -> list[tuple[str, str]]:
        """Return compact ``(label, kind)`` badges for a ranked task dict."""
        return _compact_task_badges(meta)

    @staticmethod
    def _deadline_state(raw: str, done: bool) -> tuple[str, str]:
        """Return (ink_token, fill_token) for a deadline clock/timer pill."""
        if done:
            return "sys_color_text_muted", "sys_color_disabled_surface"
        text = str(raw or "").strip()
        try:
            if len(text) == 10:
                due = datetime.fromisoformat(text).replace(hour=23, minute=59)
            else:
                due = datetime.fromisoformat(text.replace(" ", "T"))
        except ValueError:
            return "sys_color_text_muted", "sys_color_disabled_surface"
        delta = (due - datetime.now()).total_seconds()
        if delta <= 0:
            return "sys_color_alert", "sys_color_danger_soft"
        if delta <= 86400:
            return "sys_color_warning", "sys_color_warning_soft"
        return "sys_color_text_secondary", "sys_color_disabled_surface"

    @staticmethod
    def _draw_deadline_pill(
        painter,
        right_x: int,
        center_y: int,
        text: str,
        tokens: dict,
        done: bool,
        font: QFont,
    ) -> int:
        """Draw a compact clock/timer pill; returns its width."""
        ink_key, fill_key = _TaskRowDelegate._deadline_state(text, done)
        ink = QColor(tokens[ink_key])
        fill = QColor(tokens[fill_key])
        fm = QFontMetrics(font)
        label = fm.elidedText(text, Qt.TextElideMode.ElideRight, 130)
        width = 24 + fm.horizontalAdvance(label)
        pill = QRect(right_x - width, center_y - 9, width, 18)
        painter.setPen(QPen(QColor(tokens["sys_color_edge_light"]), 1))
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(pill, 9, 9)

        # Tiny painted clock face (no emoji or font glyph dependency).
        cx, cy = pill.left() + 9, center_y
        painter.setPen(QPen(ink, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPoint(cx, cy), 4, 4)
        painter.drawLine(QPoint(cx, cy), QPoint(cx, cy - 3))
        painter.drawLine(QPoint(cx, cy), QPoint(cx + 2, cy + 1))

        painter.setFont(font)
        painter.setPen(ink)
        painter.drawText(
            QRect(pill.left() + 17, pill.top(), width - 20, pill.height()),
            Qt.AlignVCenter | Qt.AlignLeft,
            label,
        )
        return width

    def paint(self, painter, option, index):
        if index.data(_ROW_KIND_ROLE) != "task":
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)

        rect = opt.rect.adjusted(6, 1, -6, -1)
        selected = bool(opt.state & QStyle.State_Selected)
        title = str(index.data(Qt.DisplayRole) or "")
        local_rank = index.data(_LOCAL_RANK_ROLE)
        rank = local_rank if local_rank is not None else index.data(_RANK_ROLE)
        meta = index.data(_TASK_META_ROLE)
        if not isinstance(meta, dict):
            meta = {}
        is_pending_goal = (
            not meta.get("goal_name")
            and bool(meta.get("suggested_goal_name"))
            and meta.get("quadrant") == "Q4"
        )

        from PySide6.QtGui import QBrush, QPen

        from system_sl.frontend.gui.theme import derive_tokens

        tokens = derive_tokens(get_current_theme_tokens())
        primary_color = tokens.get("sys_color_primary", "#ffd700")
        text_color = tokens.get("sys_color_text_main", "#cccccc")
        muted_color = tokens.get("sys_color_text_secondary", "#94a3b8")
        border_color = tokens.get("sys_color_border", "#333333")
        alert_color = tokens.get("sys_color_alert", "#ef4444")
        data_color = tokens["sys_color_accent_data"]
        cta_color = tokens["sys_color_accent_cta"]
        muted_flag_color = tokens["sys_color_text_muted"]
        edge = QColor(tokens["sys_color_edge_light"])
        soft = QColor(tokens["sys_color_primary_soft"])

        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)

        # Soft amber hold tint for SUGGEST tasks sitting in Q4 BACKLOG.
        if is_pending_goal and not selected:
            tint = QColor("#f59e0b")
            tint.setAlpha(20)
            painter.fillRect(opt.rect.adjusted(1, 1, -1, -1), tint)

        # Subtle 2px left-edge visual intensity bar normalized within the quadrant.
        raw_intensity = index.data(_INTENSITY_ROLE)
        if isinstance(raw_intensity, (int, float)):
            intensity = max(0.0, min(1.0, float(raw_intensity)))
            bar_color = QColor("#f59e0b" if is_pending_goal else primary_color)
            bar_color.setAlpha(int(round(50 + 185 * intensity)))
            painter.fillRect(
                QRect(
                    opt.rect.left() + 1,
                    opt.rect.top() + 2,
                    2,
                    max(1, opt.rect.height() - 4),
                ),
                bar_color,
            )
        elif is_pending_goal and not selected:
            bar = QColor("#f59e0b")
            bar.setAlpha(180)
            painter.fillRect(
                QRect(opt.rect.left() + 1, opt.rect.top() + 2, 2, max(1, opt.rect.height() - 4)),
                bar,
            )

        # Rank column: sequential number within the quadrant box.
        if rank is not None:
            chip_font = QFont(opt.font)
            chip_font.setPointSizeF(max(7.0, opt.font.pointSizeF() - 1.0))
            chip_font.setBold(True)
            painter.setFont(chip_font)
            chip_w = self._rank_chip_width
            chip_rect = QRect(rect.left(), rect.top(), chip_w, rect.height())
            painter.setPen(QColor(data_color))
            painter.drawText(chip_rect, Qt.AlignVCenter | Qt.AlignLeft, str(rank))
            title_x = rect.left() + chip_w + 6
        else:
            title_x = rect.left()

        # Compact priority flag indicator (heavy / medium / light).
        weight = str(index.data(_WEIGHT_ROLE) or "medium").lower()
        flag_color = (
            cta_color if weight == "heavy" else tokens["sys_color_warning"]
            if weight == "medium" else muted_flag_color
        )
        flag_rect = QRect(title_x, rect.top(), 12, rect.height())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(flag_color)))
        painter.drawPolygon(
            QPoint(flag_rect.left() + 2, flag_rect.top() + 4),
            QPoint(flag_rect.left() + 10, flag_rect.top() + 8),
            QPoint(flag_rect.left() + 2, flag_rect.top() + 12),
        )
        title_x += 16

        # Right-hand affordances: G action at the far right, then the
        # #domain chip and the full deadline text to its left.
        goal_size = 18
        goal_rect = QRect(rect.right() - goal_size, rect.center().y() - goal_size // 2, goal_size, goal_size)
        self._goal_rects[index.row()] = goal_rect
        cursor_x = goal_rect.left() - 6

        small_font = QFont(opt.font)
        small_font.setPointSizeF(max(7.0, opt.font.pointSizeF() - 1.5))
        fm = QFontMetrics(small_font)

        deadline = str(index.data(_DEADLINE_ROLE) or "").strip()
        category = str(index.data(_CATEGORY_ROLE) or "").strip().lower()
        tag_text = f"#{category}" if category else ""
        tag_w = fm.horizontalAdvance(tag_text) + 12 if tag_text else 0

        if deadline:
            deadline_w = self._draw_deadline_pill(
                painter,
                cursor_x,
                rect.center().y(),
                deadline,
                tokens,
                bool(index.data(_DONE_ROLE)),
                small_font,
            )
            cursor_x -= deadline_w + 6
        if tag_text:
            tag_rect = QRect(cursor_x - tag_w, rect.center().y() - 9, tag_w, 18)
            painter.setPen(QPen(edge, 1))
            painter.setBrush(QBrush(soft))
            painter.drawRoundedRect(tag_rect, 9, 9)
            painter.setPen(QColor(tokens["sys_color_text_secondary"]))
            painter.drawText(tag_rect, Qt.AlignVCenter | Qt.AlignCenter, tag_text)
            cursor_x -= tag_w + 6

        # Subtle G action button (convert task to goal).
        painter.setPen(QPen(edge, 1))
        painter.setBrush(QBrush(soft))
        painter.drawRoundedRect(goal_rect, 6, 6)
        painter.setPen(QColor(data_color))
        painter.setFont(small_font)
        painter.drawText(goal_rect, Qt.AlignVCenter | Qt.AlignCenter, "G")

        # Paint compact badges right-to-left when there is room. The
        # full deadline above supersedes the badges' compact MM-DD form.
        badges = self._build_badges(meta) if meta else []
        if deadline:
            badges = [
                (label, kind)
                for label, kind in badges
                if not (kind == "muted" and len(label) == 5 and label in deadline)
            ]
        badge_font = QFont(opt.font)
        badge_font.setPointSizeF(max(7.0, opt.font.pointSizeF() - 2.0))
        badge_fm = QFontMetrics(badge_font)
        right_edge = cursor_x
        min_title_width = 90
        badge_rects: list[tuple[QRect, str, str]] = []
        for label, kind in reversed(badges):
            tw = badge_fm.horizontalAdvance(label) + 10
            if right_edge - tw - title_x < min_title_width:
                continue
            bx = right_edge - tw
            bh = min(rect.height() - 2, badge_fm.height() + 4)
            by = rect.top() + (rect.height() - bh) // 2
            badge_rects.append((QRect(bx, by, tw, bh), label, kind))
            right_edge = bx - 4

        painter.setFont(badge_font)
        for brect, label, kind in badge_rects:
            if kind == "core":
                fg = QColor(tokens.get("sys_color_success", "#22c55e"))
                bc = QColor(fg)
                bc.setAlpha(180)
            elif kind == "goal":
                fg, bc = QColor(primary_color), QColor(primary_color)
                bc.setAlpha(150)
            elif kind == "suggest":
                fg, bc = QColor("#f59e0b"), QColor("#f59e0b")
                bc.setAlpha(180)
            elif kind == "warn":
                fg, bc = QColor("#f59e0b"), QColor("#f59e0b")
                bc.setAlpha(160)
            elif kind == "alert":
                fg, bc = QColor(alert_color), QColor(alert_color)
                bc.setAlpha(170)
            else:
                fg, bc = QColor(muted_color), QColor(border_color)
            painter.setPen(bc)
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(brect, 3, 3)
            painter.setPen(fg)
            painter.drawText(brect, Qt.AlignCenter, label)

        # Notepad indicator: a small notes glyph at the right edge when the
        # task has free-form notes (the full text lives in the Notes dialog).
        if str(meta.get("notes") or "").strip():
            glyph = "\U0001F4DD"
            glyph_font = QFont(opt.font)
            glyph_font.setPointSizeF(max(7.0, opt.font.pointSizeF() - 1.0))
            painter.setFont(glyph_font)
            glyph_fm = QFontMetrics(glyph_font)
            glyph_w = glyph_fm.horizontalAdvance(glyph) + 6
            if right_edge - glyph_w - title_x >= min_title_width:
                painter.setPen(QColor(primary_color))
                painter.drawText(
                    QRect(right_edge - glyph_w, rect.top(), glyph_w, rect.height()),
                    Qt.AlignVCenter | Qt.AlignRight,
                    glyph,
                )
                right_edge -= glyph_w + 2

        # Title.
        title_font = QFont(opt.font)
        painter.setFont(title_font)
        title_fm = QFontMetrics(title_font)
        if selected:
            painter.setPen(QColor(primary_color))
        else:
            painter.setPen(QColor(text_color))
        avail_w = max(20, right_edge - title_x - 4)
        elided_title = title_fm.elidedText(title, Qt.TextElideMode.ElideRight, avail_w)
        title_rect = QRect(title_x, rect.top(), avail_w, rect.height())
        painter.drawText(title_rect, Qt.AlignVCenter | Qt.AlignLeft, elided_title)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        from PySide6.QtCore import QEvent

        if (
            event.type() == QEvent.Type.MouseButtonRelease
            and index.data(_ROW_KIND_ROLE) == "task"
        ):
            rect = self._goal_rects.get(index.row())
            if rect is not None and rect.contains(event.position().toPoint()):
                if self._on_convert_to_goal is not None:
                    self._on_convert_to_goal(index)
                return True
        return super().editorEvent(event, model, option, index)

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.data(_ROW_KIND_ROLE) == "task":
            metrics = QFontMetrics(option.font)
            size.setHeight(max(size.height(), metrics.height() + 10))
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


def _is_dark_theme(tokens: dict | None = None) -> bool:
    tokens = tokens or get_current_theme_tokens()
    bg = QColor(tokens.get("sys_color_background", "#0a0a0a"))
    return bg.lightnessF() < 0.5


def _quadrant_accent(quadrant_key: str, tokens: dict | None = None) -> str:
    return _shared_quadrant_accent(quadrant_key, is_dark=_is_dark_theme(tokens))


def _rgba(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.2f})"

_QUADRANT_ORDER = ("Q1", "Q2", "Q3", "Q4")


_TASK_DRAG_FORMAT = "application/x-system-sl-task-id"


class _QuadrantList(QListWidget):
    """Matrix quadrant list that accepts task drags from any other quadrant.

    The drag payload is just the stable task id; the owning window persists
    the drop as a ``quadrant_override`` on the task. ``on_drag_active`` lets
    the window expand the matrix to all four panels while dragging (hidden
    panels cannot receive a drop) and restore the adaptive layout after.
    """

    def __init__(self, quadrant_key: str, parent=None):
        super().__init__(parent)
        self.quadrant_key = quadrant_key
        self.on_drag_active = None  # callable(bool) | None
        self.on_drop_task = None  # callable(task_id, quadrant_key) | None

    def mimeData(self, items):  # noqa: N802 - Qt override name
        data = QMimeData()
        for item in items:
            key = item.data(Qt.UserRole) if item is not None else None
            if key:
                data.setData(_TASK_DRAG_FORMAT, str(key).encode("utf-8"))
                break
        return data

    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasFormat(_TASK_DRAG_FORMAT):
            event.acceptProposedAction()
            if self.on_drag_active is not None:
                self.on_drag_active(True)
        else:
            super().dragEnterEvent(event)

    def dragLeaveEvent(self, event):  # noqa: N802
        super().dragLeaveEvent(event)

    def dropEvent(self, event):  # noqa: N802
        mime = event.mimeData()
        if not mime.hasFormat(_TASK_DRAG_FORMAT):
            super().dropEvent(event)
            return
        raw = bytes(mime.data(_TASK_DRAG_FORMAT) or b"").decode("utf-8", "ignore")
        event.acceptProposedAction()
        if self.on_drop_task is not None and raw:
            self.on_drop_task(raw, self.quadrant_key)
        if self.on_drag_active is not None:
            self.on_drag_active(False)


class _QuadrantPanel(QFrame):
    """A single quadrant panel in the Eisenhower matrix.

    Black panel with theme-colored title text. Grid borders are painted
    by the parent container using the app's primary color.
    """

    def __init__(
        self, quadrant_key: str, parent=None, rank_chip_width: int = 0,
        on_convert_to_goal=None,
    ):
        super().__init__(parent)
        self.quadrant_key = quadrant_key
        cfg = _QUADRANT_CONFIG[quadrant_key]

        self.setObjectName(f"quadrantPanel{quadrant_key}")
        self.setFrameShape(QFrame.NoFrame)

        tokens = get_current_theme_tokens()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 9, 10, 9)
        layout.setSpacing(3)

        # Header: accent dot + quadrant title + action pill + live breakdown summary.
        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(0, 0, 0, 0)
        hdr_row.setSpacing(6)

        self.accent_dot = QLabel("●")
        hdr_row.addWidget(self.accent_dot)

        title_lbl = QLabel(cfg["title"])
        title_lbl.setObjectName("quadrantTitle")
        self.title_label = title_lbl
        hdr_row.addWidget(title_lbl)

        self.action_pill = QLabel(cfg.get("action", ""))
        hdr_row.addWidget(self.action_pill)

        hdr_row.addStretch(1)

        self.summary_label = QLabel("")
        hdr_row.addWidget(self.summary_label)
        layout.addLayout(hdr_row)

        self.subtitle_label = QLabel(cfg.get("subtitle", ""))
        self.subtitle_label.setWordWrap(True)
        layout.addWidget(self.subtitle_label)

        # Task list inside the panel.
        self.list = _QuadrantList(quadrant_key, self)
        self.list.setObjectName("quadrantList")
        self.list.setDragEnabled(True)
        self.list.setAcceptDrops(True)
        self.list.setDropIndicatorShown(True)
        self.list.setDefaultDropAction(Qt.MoveAction)
        self.list.setItemDelegate(
            _TaskRowDelegate(
                self.list,
                rank_chip_width,
                on_convert_to_goal=on_convert_to_goal,
            )
        )
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setFrameShape(QFrame.NoFrame)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setSpacing(2)
        layout.addWidget(self.list)

        self.refresh_theme(tokens)

    def set_summary(self, text: str) -> None:
        self.summary_label.setText(text)

    def set_rank_chip_width(self, width: int) -> None:
        delegate = self.list.itemDelegate()
        if isinstance(delegate, _TaskRowDelegate):
            delegate.set_rank_chip_width(width)
        # Refresh so existing items repaint with the new width.
        self.list.viewport().update()

    def clear_tasks(self) -> None:
        self.list.clear()

    def add_task_item(self, item: QListWidgetItem) -> None:
        self.list.addItem(item)

    def current_item(self) -> QListWidgetItem | None:
        return self.list.currentItem()

    def set_selected_key(self, key: str) -> None:
        for i in range(self.list.count()):
            item = self.list.item(i)
            if item.data(Qt.UserRole) == key:
                self.list.setCurrentItem(item)
                return

    def setEnabled(self, enabled: bool) -> None:  # noqa: A002
        super().setEnabled(enabled)
        self.list.setEnabled(enabled)

    def refresh_theme(self, tokens: dict | None = None) -> None:
        """Apply soft, distinct quadrant card styling aligned with the active theme."""
        tokens = tokens or get_current_theme_tokens()
        dark = _is_dark_theme(tokens)
        accent = _quadrant_accent(self.quadrant_key, tokens)
        muted = tokens.get("sys_color_text_secondary", "#94a3b8")
        subtle = tokens.get("sys_color_text_muted", "#7a7a7a")
        primary = tokens.get("sys_color_primary", "#ffd700")
        card_bg = _rgba(accent, 0.06 if dark else 0.05)
        card_border = _rgba(accent, 0.30 if dark else 0.28)
        pill_bg = _rgba(accent, 0.14 if dark else 0.12)
        sel_bg = _rgba(accent, 0.18 if dark else 0.15)
        hover_bg = "rgba(255, 255, 255, 0.04)" if dark else "rgba(15, 23, 42, 0.04)"

        self.setStyleSheet(
            f"QFrame#quadrantPanel{self.quadrant_key} {{"
            f" background-color: {card_bg};"
            f" border: 1px solid {card_border};"
            " border-radius: 8px; }"
        )
        self.accent_dot.setStyleSheet(
            f"font-size: 9px; color: {accent}; background: transparent; border: none;"
        )
        self.title_label.setStyleSheet(
            f"font-weight: bold; font-size: 11px; letter-spacing: 0.8px;"
            f" color: {accent}; background: transparent; border: none;"
        )
        self.action_pill.setStyleSheet(
            f"font-size: 9px; font-weight: bold; letter-spacing: 0.5px;"
            f" color: {accent}; background-color: {pill_bg};"
            f" border: 1px solid {_rgba(accent, 0.30)};"
            " border-radius: 4px; padding: 1px 6px;"
        )
        self.summary_label.setStyleSheet(
            f"font-size: 10px; font-weight: bold; color: {muted};"
            " background: transparent; border: none;"
        )
        self.subtitle_label.setStyleSheet(
            f"font-size: 10px; color: {subtle};"
            " background: transparent; border: none; padding-bottom: 3px;"
        )
        self.list.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: transparent; border: none; border-radius: 5px; padding: 2px 4px; }"
            f"QListWidget::item:hover {{ background: {hover_bg}; }}"
            f"QListWidget::item:selected {{ background: {sel_bg}; color: {primary}; }}"
        )
        self.list.viewport().update()


class _HorizontalAxisHeader(QWidget):
    """Top X-axis track using standard QLabels and hairline guides."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("matrixXAxis")
        self._w_i = 0.6
        self._w_u = 0.4
        self._context = "growth"
        self.is_primary = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(8)

        self.left_label = QLabel("URGENT · DUE SOON  ←")
        self.left_line = QFrame()
        self.left_line.setFrameShape(QFrame.HLine)
        self.center_label = QLabel("TIME / URGENCY (40%)")
        self.right_line = QFrame()
        self.right_line.setFrameShape(QFrame.HLine)
        self.right_label = QLabel("→  NOT URGENT · LATER")

        layout.addWidget(self.left_label)
        layout.addWidget(self.left_line, stretch=1)
        layout.addWidget(self.center_label)
        layout.addWidget(self.right_line, stretch=1)
        layout.addWidget(self.right_label)

        self.set_weights(0.6, 0.4, "growth")

    def set_weights(
        self, w_i: float, w_u: float, context_name: str = "growth"
    ) -> None:
        self._w_i = float(w_i)
        self._w_u = float(w_u)
        self._context = str(context_name or "growth").lower()
        self.is_primary = self._w_u > self._w_i
        urg_pct = int(round(self._w_u * 100))
        imp_pct = int(round(self._w_i * 100))
        self.center_label.setText(f"TIME / URGENCY ({urg_pct}%)")

        if self._context == "pressure":
            why = f"weighted at {urg_pct}% because deadlines lead today (PRESSURE mode)"
        elif self._context == "recovery":
            why = f"weighted at {urg_pct}% while clearing backlog/overdue work (RECOVERY mode)"
        else:
            why = f"weighted at {urg_pct}% while goals lead at {imp_pct}% (GROWTH mode)"
        self.setToolTip(
            f"X-Axis: Driven by deadline proximity, overdue decay, and stalled-goal boosts — {why}."
        )
        self.refresh_theme()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        tokens = tokens or get_current_theme_tokens()
        dark = _is_dark_theme(tokens)
        primary = tokens.get("sys_color_primary", "#ffd700")
        muted = tokens.get("sys_color_text_muted", "#7a7a7a")
        secondary = tokens.get("sys_color_text_secondary", "#94a3b8")
        border = tokens.get("sys_color_border", "#262626")
        accent = _CONTEXT_COLORS["pressure"] if self.is_primary else tokens.get("sys_color_text_highlight", primary)
        track_bg = "rgba(255, 255, 255, 0.02)" if dark else "rgba(15, 23, 42, 0.02)"
        pill_fg = accent if self.is_primary else muted
        pill_bg = _rgba(accent, 0.14 if dark else 0.10) if self.is_primary else "transparent"
        pill_border = _rgba(accent, 0.45) if self.is_primary else border
        end_color = secondary if self.is_primary else muted
        line_color = _rgba(accent, 0.40) if self.is_primary else border

        self.setStyleSheet(
            f"QWidget#matrixXAxis {{ background-color: {track_bg};"
            f" border-bottom: 1px solid {border}; }}"
        )
        self.left_label.setStyleSheet(
            f"font-size: 9px; font-weight: bold; letter-spacing: 0.6px;"
            f" color: {end_color}; background: transparent; border: none;"
        )
        self.right_label.setStyleSheet(
            f"font-size: 9px; font-weight: bold; letter-spacing: 0.6px;"
            f" color: {muted}; background: transparent; border: none;"
        )
        self.center_label.setStyleSheet(
            f"font-size: 10px; font-weight: bold; letter-spacing: 0.8px;"
            f" color: {pill_fg}; background-color: {pill_bg};"
            f" border: 1px solid {pill_border}; border-radius: 10px; padding: 2px 10px;"
        )
        for ln in (self.left_line, self.right_line):
            ln.setStyleSheet(
                f"background-color: {line_color}; max-height: 1px; border: none;"
            )


class _VerticalAxisRail(QWidget):
    """Left Y-axis track using standard QLabels and a crisp vertical hairline."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("matrixYAxis")
        self._w_i = 0.6
        self._w_u = 0.4
        self._context = "growth"
        self.is_primary = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 12, 8, 12)
        layout.setSpacing(6)

        self.top_label = QLabel("▲ High Importance (60%)")
        self.top_label.setAlignment(Qt.AlignCenter)
        self.top_label.setWordWrap(True)

        self.axis_line = QFrame()
        self.axis_line.setFrameShape(QFrame.VLine)
        self.axis_line.setFixedWidth(1)

        self.bottom_label = QLabel("▼ Low Importance")
        self.bottom_label.setAlignment(Qt.AlignCenter)
        self.bottom_label.setWordWrap(True)

        layout.addWidget(self.top_label)
        layout.addWidget(self.axis_line, stretch=1, alignment=Qt.AlignHCenter)
        layout.addWidget(self.bottom_label)

        self.set_weights(0.6, 0.4, "growth")

    def set_weights(
        self, w_i: float, w_u: float, context_name: str = "growth"
    ) -> None:
        self._w_i = float(w_i)
        self._w_u = float(w_u)
        self._context = str(context_name or "growth").lower()
        self.is_primary = self._w_i >= self._w_u
        imp_pct = int(round(self._w_i * 100))
        urg_pct = int(round(self._w_u * 100))
        self.top_label.setText(f"▲ High Importance ({imp_pct}%)")
        self.bottom_label.setText("▼ Low Importance")

        if self._context == "pressure":
            why = f"weighted at {imp_pct}% while urgent deadlines take {urg_pct}% (PRESSURE mode)"
        elif self._context == "recovery":
            why = f"weighted at {imp_pct}% while clearing backlog/overdue work (RECOVERY mode)"
        else:
            why = f"weighted at {imp_pct}% because goal impact leads today (GROWTH mode)"
        self.setToolTip(f"Y-Axis: Driven by goal impact and match alignment — {why}.")
        self.refresh_theme()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        tokens = tokens or get_current_theme_tokens()
        dark = _is_dark_theme(tokens)
        primary = tokens.get("sys_color_primary", "#ffd700")
        muted = tokens.get("sys_color_text_muted", "#7a7a7a")
        accent = _CONTEXT_COLORS["growth"] if self.is_primary else tokens.get("sys_color_text_highlight", primary)
        border = tokens.get("sys_color_border", "#262626")
        track_bg = "rgba(255, 255, 255, 0.02)" if dark else "rgba(15, 23, 42, 0.02)"
        top_fg = accent if self.is_primary else muted
        top_bg = _rgba(accent, 0.14 if dark else 0.10) if self.is_primary else "transparent"
        top_border = _rgba(accent, 0.45) if self.is_primary else border
        line_color = _rgba(accent, 0.40) if self.is_primary else border

        self.setStyleSheet(
            f"QWidget#matrixYAxis {{ background-color: {track_bg};"
            f" border-right: 1px solid {border}; }}"
        )
        self.top_label.setStyleSheet(
            f"font-size: 9px; font-weight: bold; color: {top_fg};"
            f" background-color: {top_bg}; border: 1px solid {top_border};"
            " border-radius: 6px; padding: 4px 5px;"
        )
        self.axis_line.setStyleSheet(
            f"background-color: {line_color}; max-width: 1px; border: none;"
        )
        self.bottom_label.setStyleSheet(
            f"font-size: 9px; font-weight: bold; color: {muted};"
            " background: transparent; border: none;"
        )


class _MatrixContainer(QWidget):
    """Lays out quadrant panels adaptively based on which quadrants have tasks.

    Draws a graph-like Eisenhower matrix: black background, yellow cross
    lines dividing the four quadrants, axis labels on the edges.
    """

    def __init__(self, parent=None, on_convert_to_goal=None):
        super().__init__(parent)
        self.setObjectName("matrixRoot")
        self._panels: dict[str, _QuadrantPanel] = {}
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(8, 8, 8, 8)
        self._layout.setSpacing(8)

        for q in _QUADRANT_ORDER:
            panel = _QuadrantPanel(q, self, on_convert_to_goal=on_convert_to_goal)
            self._panels[q] = panel

        self.refresh_theme()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        """Follow the app palette via shared QSS rules for ``matrixRoot``."""
        tokens = tokens or get_current_theme_tokens()
        for panel in self._panels.values():
            panel.refresh_theme(tokens)

    def panels(self) -> dict[str, _QuadrantPanel]:
        return self._panels

    def clear_all(self) -> None:
        for panel in self._panels.values():
            panel.clear_tasks()

    def add_task_item(self, quadrant: str, item: QListWidgetItem) -> None:
        self._panels[quadrant].add_task_item(item)

    def set_selected_key(self, key: str) -> None:
        for panel in self._panels.values():
            panel.set_selected_key(key)

    def current_item(self) -> QListWidgetItem | None:
        for panel in self._panels.values():
            item = panel.current_item()
            if item is not None:
                return item
        return None

    def relayout(self, active_quadrants: list[str], style: str = "side_by_side") -> None:
        """Rebuild the grid based on which quadrants have tasks.

        * 0 or 1 active → full width
        * 2 active → side by side (or top/below for Q1+Q4 when style says so)
        * 3 active → two on top, one spanning full width below
        * 4 active → 2×2 grid with theme-colored cross lines
        """
        # Clear existing placements.
        while self._layout.count():
            child = self._layout.takeAt(0)
            if child.widget() is not None:
                child.widget().setParent(None)

        # Hide all panels first.
        for panel in self._panels.values():
            panel.hide()

        active = [q for q in _QUADRANT_ORDER if q in active_quadrants]
        n = len(active)

        if n == 0:
            return

        # Every quadrant card paints its own soft accent border & tint.
        tokens = get_current_theme_tokens()
        for panel in self._panels.values():
            panel.refresh_theme(tokens)

        if n == 1:
            panel = self._panels[active[0]]
            panel.show()
            self._layout.addWidget(panel, 0, 0, 1, 1)
            self._layout.setColumnStretch(0, 1)
            self._layout.setRowStretch(0, 1)
            return

        if n == 2:
            q1, q2 = active
            if set(active) == {"Q1", "Q4"} and style == "top_below":
                self._place_top_below(q1, q2)
            else:
                self._place_side_by_side(q1, q2)
            return

        if n == 3:
            top = active[:2]
            bottom = active[2]
            self._place_side_by_side(top[0], top[1], row=0)
            panel = self._panels[bottom]
            panel.show()
            self._layout.addWidget(panel, 1, 0, 1, 2)
            self._layout.setColumnStretch(0, 1)
            self._layout.setColumnStretch(1, 1)
            self._layout.setRowStretch(0, 1)
            self._layout.setRowStretch(1, 1)
            return

        # n == 4: 2×2 grid with cross lines.
        self._place_side_by_side(active[0], active[1], row=0)
        self._place_side_by_side(active[2], active[3], row=1)
        self._layout.setColumnStretch(0, 1)
        self._layout.setColumnStretch(1, 1)
        self._layout.setRowStretch(0, 1)
        self._layout.setRowStretch(1, 1)

    def _place_side_by_side(self, q1: str, q2: str, row: int = 0) -> None:
        p1 = self._panels[q1]
        p2 = self._panels[q2]
        p1.show()
        p2.show()
        self._layout.addWidget(p1, row, 0)
        self._layout.addWidget(p2, row, 1)
        self._layout.setColumnStretch(0, 1)
        self._layout.setColumnStretch(1, 1)
        self._layout.setRowStretch(row, 1)

    def _place_top_below(self, q1: str, q2: str) -> None:
        p1 = self._panels[q1]
        p2 = self._panels[q2]
        p1.show()
        p2.show()
        self._layout.addWidget(p1, 0, 0)
        self._layout.addWidget(p2, 1, 0)
        self._layout.setColumnStretch(0, 1)
        self._layout.setRowStretch(0, 1)
        self._layout.setRowStretch(1, 1)


class _TaskEnrichWorker(QObject):
    """Background LangGraph AI-description enrichment for a newly added task."""

    finished = Signal(str, str, dict)
    failed = Signal(str, str)

    def __init__(self, task_id: str, title: str, goal_text: str):
        super().__init__()
        self._task_id = task_id
        self._title = title
        self._goal_text = goal_text

    def run(self) -> None:
        from system_sl.chatbot.task_enrichment import enrich_task_description

        try:
            outcome = enrich_task_description(
                self._task_id, self._title, goal_text=self._goal_text
            )
        except Exception as exc:  # the thread must never die noisily
            self.failed.emit(self._task_id, f"{type(exc).__name__}: {exc}")
            return
        if outcome.status == "enriched":
            self.finished.emit(
                self._task_id,
                outcome.description,
                {"needs_web": outcome.needs_web, "sources": outcome.sources,
                 "model": outcome.model},
            )
        elif outcome.status in (
            "skipped_has_description",
            "not_needed",
            "disabled",
            "cancelled",
        ):
            self.finished.emit(self._task_id, "", {"status": outcome.status})
        else:
            self.failed.emit(self._task_id, outcome.error or outcome.status)


class TasksWindow(QWidget):
    """Priority-ranked task window powered by ``goal_engine`` and ``priority_engine``."""

    goals_changed = Signal()
    tasks_changed = Signal()

    def __init__(self, *, embedder=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Tasks")
        # A standalone window keeps its comfortable size; an embedded tab must
        # not force the whole main window to be ~860px wide.
        if parent is None:
            self.setMinimumSize(QSize(860, 480))
        self._embedder = embedder
        self._active_quadrants: list[str] = []
        self._drag_expanded = False
        self._matrix_style = "side_by_side"

        self._order = []
        self._text_to_task = {}
        self._pending_suggestion: tuple[str, str, object] | None = None
        self._dismissed_suggestions: set[tuple[str, str]] = set()

        self._status_message = ""
        self._priority_note = ""

        self._ranking_thread: QThread | None = None
        self._ranking_worker: _RankingWorker | None = None
        self._refresh_pending = False
        self._shut_down = False
        # Inputs the ranking result depends on. ``showEvent`` only re-ranks
        # when one of them changed, instead of on every tab switch.
        self._rank_fingerprint: tuple | None = None
        # Last matrix contents, so an unchanged result is not rebuilt.
        self._render_signature: tuple | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # Header: context icon + label + Low-Energy toggle.
        header_row = QHBoxLayout()
        header_row.setContentsMargins(8, 4, 8, 4)
        header_row.setSpacing(4)

        self.context_icon_label = QLabel()
        header_row.addWidget(self.context_icon_label)

        self.context_badge = QLabel()
        self.context_badge.setObjectName("contextBadge")
        header_row.addWidget(self.context_badge)

        self.how_ranking_works_button = QPushButton("?")
        self.how_ranking_works_button.setFixedWidth(22)
        self.how_ranking_works_button.setCursor(Qt.PointingHandCursor)
        self.how_ranking_works_button.setToolTip(
            "How ranking works: Up = More Important, Left = More Urgent"
        )
        self.how_ranking_works_button.clicked.connect(self._show_ranking_help_dialog)
        header_row.addWidget(self.how_ranking_works_button)

        header_row.addStretch(1)

        self.review_suggested_button = QPushButton()
        self.review_suggested_button.setIcon(get_icon("goals"))
        self.review_suggested_button.setCursor(Qt.PointingHandCursor)
        self.review_suggested_button.setToolTip(
            "Review suggested goals and confirm or manually match them"
        )
        self.review_suggested_button.clicked.connect(self._on_review_suggested)
        self.review_suggested_button.setVisible(False)
        header_row.addWidget(self.review_suggested_button)

        self.low_energy_button = QPushButton()
        self.low_energy_button.setObjectName("lowEnergyChip")
        self.low_energy_button.setIcon(get_icon("energy"))
        self.low_energy_button.setCheckable(True)
        self.low_energy_button.setCursor(Qt.PointingHandCursor)
        self.low_energy_button.clicked.connect(self._on_toggle_low_energy)
        header_row.addWidget(self.low_energy_button)
        root.addLayout(header_row)

        # Inline non-modal banner for confirming / dismissing SUGGEST goal matches.
        self.suggestion_bar = QFrame()
        self.suggestion_bar.setObjectName("goalSuggestionBar")
        self.suggestion_bar.setFrameShape(QFrame.NoFrame)
        sug_layout = QHBoxLayout(self.suggestion_bar)
        sug_layout.setContentsMargins(10, 6, 10, 6)
        sug_layout.setSpacing(8)
        self.suggestion_label = QLabel("")
        self.suggestion_label.setTextFormat(Qt.PlainText)
        self.suggestion_label.setWordWrap(True)
        sug_layout.addWidget(self.suggestion_label, stretch=1)

        self.confirm_goal_button = QPushButton("Confirm Goal")
        self.confirm_goal_button.setIcon(get_icon("check"))
        self.confirm_goal_button.clicked.connect(self._on_confirm_suggestion)
        sug_layout.addWidget(self.confirm_goal_button)

        self.suggestion_goal_combo = QComboBox()
        self.suggestion_goal_combo.setMinimumWidth(160)
        self.suggestion_goal_combo.setToolTip(
            "Choose any goal (or unlinked) to manually match this suggested task"
        )
        sug_layout.addWidget(self.suggestion_goal_combo)

        self.manual_match_button = QPushButton("Match Manually")
        self.manual_match_button.setIcon(get_icon("goals"))
        self.manual_match_button.clicked.connect(self._on_manual_match_suggestion)
        sug_layout.addWidget(self.manual_match_button)

        self.dismiss_suggestion_button = QPushButton("Dismiss")
        self.dismiss_suggestion_button.setIcon(get_icon("close"))
        self.dismiss_suggestion_button.clicked.connect(self._on_dismiss_suggestion)
        sug_layout.addWidget(self.dismiss_suggestion_button)

        self.suggestion_bar.setVisible(False)
        root.addWidget(self.suggestion_bar)

        # Compact global focus queue (#1, #2, #3) above the category-map matrix.
        self.next_up_bar = QFrame()
        self.next_up_bar.setObjectName("nextUpBar")
        self.next_up_layout = QHBoxLayout(self.next_up_bar)
        self.next_up_layout.setContentsMargins(10, 5, 10, 5)
        self.next_up_layout.setSpacing(6)
        self.next_up_label = QLabel("NEXT UP:")
        self.next_up_label.setStyleSheet(
            "font-weight: bold; font-size: 10px; letter-spacing: 1px;"
        )
        self.next_up_layout.addWidget(self.next_up_label)
        self._next_up_buttons: list[QPushButton] = []
        self.next_up_layout.addStretch(1)
        self.next_up_bar.setVisible(False)
        root.addWidget(self.next_up_bar)

        # Eisenhower matrix view (with live-weighted X/Y axis frame) + fallback list
        self.view_stack = QStackedWidget()

        self.axis_frame = QFrame()
        self.axis_frame.setObjectName("matrixAxisFrame")
        axis_outer = QVBoxLayout(self.axis_frame)
        axis_outer.setContentsMargins(0, 0, 0, 0)
        axis_outer.setSpacing(0)

        # Graph title header: names the chart & summarizes active axis balance.
        self.matrix_header = QFrame()
        self.matrix_header.setObjectName("matrixHeader")
        hdr_layout = QHBoxLayout(self.matrix_header)
        hdr_layout.setContentsMargins(12, 8, 12, 8)
        hdr_layout.setSpacing(10)

        title_stack = QVBoxLayout()
        title_stack.setSpacing(1)
        self.matrix_title_label = QLabel("Priority Matrix")
        self.matrix_subtitle_label = QLabel(
            "Eisenhower 2×2  ·  Up = More Important  ·  Left = More Urgent"
        )
        title_stack.addWidget(self.matrix_title_label)
        title_stack.addWidget(self.matrix_subtitle_label)
        hdr_layout.addLayout(title_stack, stretch=1)

        self.weight_balance_label = QLabel("Goals 60%  |  Urgency 40%")
        hdr_layout.addWidget(self.weight_balance_label)
        axis_outer.addWidget(self.matrix_header)

        axis_grid = QGridLayout()
        axis_grid.setContentsMargins(0, 0, 0, 0)
        axis_grid.setSpacing(0)

        self.axis_corner = QLabel("I \\ U")
        self.axis_corner.setAlignment(Qt.AlignCenter)
        self.axis_corner.setFixedWidth(112)
        self.axis_corner.setToolTip(
            "Rows = Importance (Y-axis)  ·  Columns = Urgency / Time (X-axis)"
        )
        axis_grid.addWidget(self.axis_corner, 0, 0)

        self.x_axis_header = _HorizontalAxisHeader(self.axis_frame)
        axis_grid.addWidget(self.x_axis_header, 0, 1)

        self.y_axis_rail = _VerticalAxisRail(self.axis_frame)
        self.y_axis_rail.setFixedWidth(112)
        axis_grid.addWidget(self.y_axis_rail, 1, 0)

        # Matrix: adaptive quadrant panels
        self.matrix = _MatrixContainer(
            self.axis_frame, on_convert_to_goal=self._on_convert_to_goal
        )
        for q_panel in self.matrix.panels().values():
            q_panel.list.itemSelectionChanged.connect(
                lambda lst=q_panel.list: self._on_matrix_selection_changed(lst)
            )
            q_panel.list.itemDoubleClicked.connect(lambda _item: self._on_edit())
            q_panel.list.on_drag_active = self._on_matrix_drag_active
            q_panel.list.on_drop_task = self._on_matrix_task_dropped
            q_panel.list.setContextMenuPolicy(Qt.CustomContextMenu)
            q_panel.list.customContextMenuRequested.connect(
                lambda pos, lst=q_panel.list: self._show_matrix_context_menu(lst, pos)
            )
        axis_grid.addWidget(self.matrix, 1, 1)
        axis_grid.setColumnStretch(1, 1)
        axis_grid.setRowStretch(1, 1)
        axis_outer.addLayout(axis_grid, stretch=1)
        self.view_stack.addWidget(self.axis_frame)

        # Fallback list: sequential unranked tasks
        self.tasks_list_widget = QListWidget()
        self.tasks_list_widget.setItemDelegate(
            _TaskRowDelegate(
                self.tasks_list_widget, on_convert_to_goal=self._on_convert_to_goal
            )
        )
        self.tasks_list_widget.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tasks_list_widget.itemSelectionChanged.connect(
            self._update_selected_inspector
        )
        self.tasks_list_widget.itemDoubleClicked.connect(lambda _item: self._on_edit())
        self.tasks_list_widget.hide()
        self.view_stack.addWidget(self.tasks_list_widget)

        root.addWidget(self.view_stack, stretch=1)

        # Compact inspector strip for the selected task's backend metadata.
        self.details_bar = QFrame()
        self.details_bar.setObjectName("taskDetailsBar")
        details_layout = QHBoxLayout(self.details_bar)
        details_layout.setContentsMargins(10, 4, 10, 4)
        details_layout.setSpacing(8)
        self.details_label = QLabel("")
        self.details_label.setTextFormat(Qt.PlainText)
        self.details_label.setWordWrap(True)
        details_layout.addWidget(self.details_label, stretch=1)

        self.complete_button = QPushButton("Complete")
        self.complete_button.setIcon(get_icon("complete"))
        self.complete_button.clicked.connect(self._on_complete)
        details_layout.addWidget(self.complete_button)

        self.edit_button = QPushButton("Edit")
        self.edit_button.setIcon(get_icon("edit"))
        self.edit_button.clicked.connect(self._on_edit)
        details_layout.addWidget(self.edit_button)

        self.notes_button = QPushButton("📝 Notes")
        self.notes_button.setToolTip(
            "Open this task's persistent notepad (free-form notes kept with the task)"
        )
        self.notes_button.clicked.connect(self._on_notes)
        details_layout.addWidget(self.notes_button)

        self.remove_button = QPushButton("Remove")
        self.remove_button.setIcon(get_icon("remove_task"))
        self.remove_button.clicked.connect(self._on_remove)
        details_layout.addWidget(self.remove_button)

        self.details_bar.setVisible(False)
        root.addWidget(self.details_bar)

        # Bottom action bar: styled with the rest of the app via theme.py.
        self.bottom_bar = QFrame()
        self.bottom_bar.setObjectName("taskComposer")
        self.bottom_bar.setFrameShape(QFrame.NoFrame)
        bar_vbox = QVBoxLayout(self.bottom_bar)
        bar_vbox.setContentsMargins(10, 8, 10, 8)
        bar_vbox.setSpacing(6)

        bar_layout = QHBoxLayout()
        bar_layout.setSpacing(10)

        self.refresh_button = QPushButton()
        self.refresh_button.setIcon(get_icon("refresh"))
        self.refresh_button.setText("Refresh")
        self.refresh_button.clicked.connect(self._refresh_list)
        bar_layout.addWidget(self.refresh_button)

        self.bar_hint = QLabel("C complete · R remove · E edit")
        self.bar_hint.setObjectName("barHint")
        self.bar_hint.setToolTip("Keyboard shortcuts for the selected task")
        bar_layout.addWidget(self.bar_hint)

        bar_layout.addSpacing(10)

        # Add-task controls inside the same bar; Enter submits the title.
        bar_layout.addWidget(QLabel("Add:"))
        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText("Task title… (Enter to add)")
        self.title_input.setToolTip("Type a title and press Enter to add the task")
        self.title_input.returnPressed.connect(self._on_add)
        bar_layout.addWidget(self.title_input, stretch=1)

        self.notes_toggle_button = QPushButton("Notes")
        self.notes_toggle_button.setCheckable(True)
        self.notes_toggle_button.setToolTip(
            "Add an optional description (improves goal matching)"
        )
        bar_layout.addWidget(self.notes_toggle_button)

        self.enrich_toggle_button = QPushButton("AI")
        self.enrich_toggle_button.setCheckable(True)
        self.enrich_toggle_button.setFixedWidth(40)
        self.enrich_toggle_button.setToolTip(
            "Auto-describe new tasks with your local model.\n"
            "The model decides whether web research is needed, then writes the "
            "description in the background (Settings → Local Model; never the "
            "chat provider)."
        )
        try:
            from system_sl.chatbot.config import load_config

            self.enrich_toggle_button.setChecked(
                bool(load_config().task_enrichment_enabled)
            )
        except Exception:
            pass
        self.enrich_toggle_button.toggled.connect(self._on_enrich_toggled)
        bar_layout.addWidget(self.enrich_toggle_button)

        self.weight_combo = _make_weight_combo("medium")
        bar_layout.addWidget(self.weight_combo)

        self.deadline_check, self.deadline_edit = _make_optional_deadline()
        self.deadline_edit.setToolTip(
            "Tick Deadline and pick a date (defaults to today); leave unticked for no deadline"
        )
        bar_layout.addWidget(self.deadline_check)
        bar_layout.addWidget(self.deadline_edit)
        bar_vbox.addLayout(bar_layout)

        self.description_input = QLineEdit()
        self.description_input.setPlaceholderText(
            "Optional task description (embedded with title for better goal matching)…"
        )
        self.description_input.returnPressed.connect(self._on_add)
        self.description_input.setVisible(False)
        self.notes_toggle_button.toggled.connect(self.description_input.setVisible)
        bar_vbox.addWidget(self.description_input)

        root.addWidget(self.bottom_bar)

        # C / R / E replace the removed action buttons. Ignore keys typed into
        # the add-task fields and keys meant for a modal dialog.
        for key, handler in (
            (Qt.Key_C, self._on_complete),
            (Qt.Key_R, self._on_remove),
            (Qt.Key_E, self._on_edit),
        ):
            shortcut = QShortcut(
                QKeySequence(key),
                self,
                context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
            )
            shortcut.activated.connect(
                lambda action=handler: self._run_shortcut(action)
            )

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self._sync_context_badge("growth", 0.6, 0.4)
        self._sync_low_energy_button()
        self.refresh_theme()
        self._refresh_list()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_low_energy_button()
        # Re-rank only when its inputs changed since the last pass. Switching
        # to the Tasks tab used to launch a fresh pass (and rebuild the whole
        # matrix) every time, which made tab switching feel heavy.
        if (
            self._rank_fingerprint is None
            or self._ranking_fingerprint() != self._rank_fingerprint
        ):
            self._refresh_list()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        """Recolour matrix borders/background after a palette change."""
        tokens = tokens or get_current_theme_tokens()
        self.matrix.refresh_theme(tokens)
        self.matrix.relayout(self._active_quadrants, style=self._matrix_style)
        # low_energy_button is styled via the shared lowEnergyChip QSS.
        border = tokens.get("sys_color_border", "#333333")
        surface = tokens.get("sys_color_surface_raised", "#111111")
        self.suggestion_bar.setStyleSheet(
            f"QFrame#goalSuggestionBar {{ background-color: {surface};"
            " border: 1px solid #f59e0b; border-radius: 4px; }"
        )
        self.details_bar.setStyleSheet(
            f"QFrame#taskDetailsBar {{ background-color: {surface};"
            f" border-top: 1px solid {border}; }}"
        )
        self.review_suggested_button.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid #f59e0b; "
            "color: #f59e0b; padding: 2px 8px; font-size: 11px; }"
        )
        self.how_ranking_works_button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: 1px solid {border}; "
            f"color: {tokens.get('sys_color_text_secondary', '#aaaaaa')}; "
            "padding: 2px 8px; font-size: 11px; }"
            f"QPushButton:hover {{ border-color: {tokens.get('sys_color_primary', '#ffd700')};"
            f" color: {tokens.get('sys_color_primary', '#ffd700')}; }}"
        )
        bg = tokens.get("sys_color_background", "#0a0a0a")
        fg = tokens.get("sys_color_text_main", "#e2e8f0")
        subtle = tokens.get("sys_color_text_muted", "#7a7a7a")
        dark = _is_dark_theme(tokens)
        hdr_bg = "rgba(255, 255, 255, 0.03)" if dark else "rgba(15, 23, 42, 0.03)"
        self.axis_frame.setStyleSheet(
            f"QFrame#matrixAxisFrame {{ background-color: {bg};"
            f" border: 1px solid {border}; border-radius: 10px; }}"
        )
        self.matrix_header.setStyleSheet(
            f"QFrame#matrixHeader {{ background-color: {hdr_bg};"
            f" border-bottom: 1px solid {border};"
            " border-top-left-radius: 10px; border-top-right-radius: 10px; }"
        )
        self.matrix_title_label.setStyleSheet(
            f"font-size: 13px; font-weight: bold; letter-spacing: 0.4px;"
            f" color: {fg}; background: transparent; border: none;"
        )
        self.matrix_subtitle_label.setStyleSheet(
            f"font-size: 10px; color: {subtle}; background: transparent; border: none;"
        )
        self.axis_corner.setStyleSheet(
            f"font-size: 9px; font-weight: bold; color: {subtle};"
            f" background-color: {hdr_bg};"
            f" border-right: 1px solid {border}; border-bottom: 1px solid {border};"
        )
        self.x_axis_header.refresh_theme(tokens)
        self.y_axis_rail.refresh_theme(tokens)
        primary = tokens.get("sys_color_primary", "#ffd700")
        self.next_up_bar.setStyleSheet(
            f"QFrame#nextUpBar {{ background-color: {surface};"
            f" border-top: 1px solid {border}; border-bottom: 1px solid {border}; }}"
        )
        self.next_up_label.setStyleSheet(
            f"font-weight: bold; font-size: 10px; letter-spacing: 1px; color: {primary};"
        )

    def _sync_context_badge(
        self, context_name: str, w_i: float = 0.6, w_u: float = 0.4
    ) -> None:
        key = str(context_name or "growth").lower()
        color = _CONTEXT_COLORS.get(key, "#22c55e")
        label = key.upper()
        imp_pct = int(round(w_i * 100))
        urg_pct = int(round(w_u * 100))
        banner = _format_context_banner(key, w_i, w_u)
        tip = f"Context: {label} (Importance {imp_pct}% · Urgency {urg_pct}%)"
        icon = get_icon(_CONTEXT_ICONS.get(key, "info"), color=color, size=12)
        self.context_icon_label.setPixmap(icon.pixmap(QSize(12, 12)))
        self.context_icon_label.setToolTip(tip)
        self.context_badge.setText(banner)
        self.context_badge.setToolTip(tip)
        self.context_badge.setStyleSheet(
            f"padding: 2px 4px; font-weight: bold; font-size: 11px; color: {color};"
        )
        self.x_axis_header.set_weights(w_i, w_u, key)
        self.y_axis_rail.set_weights(w_i, w_u, key)
        tokens = get_current_theme_tokens()
        dark = _is_dark_theme(tokens)
        self.weight_balance_label.setText(f"Goals {imp_pct}%  ·  Urgency {urg_pct}%")
        self.weight_balance_label.setStyleSheet(
            f"font-size: 10px; font-weight: bold; color: {color};"
            f" background-color: {_rgba(color, 0.14 if dark else 0.10)};"
            f" border: 1px solid {_rgba(color, 0.35 if dark else 0.30)};"
            " border-radius: 10px; padding: 3px 10px;"
        )

    def _show_ranking_help_dialog(self) -> None:
        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle("How ranking works")
        dialog.setModal(True)
        dialog.setMinimumWidth(420)
        tokens = get_current_theme_tokens()
        bg = tokens.get("sys_color_background", "#0a0a0a")
        fg = tokens.get("sys_color_text_main", "#e2e8f0")
        border = tokens.get("sys_color_border", "#262626")
        dialog.setStyleSheet(
            f"QDialog {{ background-color: {bg}; color: {fg}; border: 1px solid {border}; }}"
        )
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        body = QLabel(
            "1. <b>Up = More Important</b>, <b>Left = More Urgent</b>.<br>"
            "2. Inside each box, items are ordered <b>1 → N</b> top-to-bottom by priority.<br>"
            "3. <b>NEXT UP</b> shows your global top 3 based on today's active weights."
        )
        body.setTextFormat(Qt.RichText)
        body.setWordWrap(True)
        body.setStyleSheet(f"font-size: 12px; color: {fg}; line-height: 1.4;")
        layout.addWidget(body)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        ok_btn = QPushButton("Got it")
        ok_btn.clicked.connect(dialog.accept)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)
        dialog.exec()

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
            # The toggle button already shows "Low-Energy: OFF"; no extra
            # status line is needed (and it used to linger until the next
            # action cleared it).
            self._set_status("")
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
            drain_data_issues(_dialog_parent(self))
        summary = latest_data_issue_summary()
        if summary:
            self._status_message = summary
        self._apply_status()

    def _ranking_fingerprint(self) -> tuple:
        """Cheap snapshot of everything the ranking pass reads from disk.

        File mtime/size plus the low-energy timestamp. Two calls return the
        same value while nothing relevant changed, which lets ``showEvent``
        skip an expensive pass on a tab that was merely switched to.
        """
        parts: list[tuple] = []
        for name in (
            "tasks.json",
            "task_order.json",
            "completed_tasks.json",
            "goals.json",
            "goal_settings.json",
            "priority_settings.json",
        ):
            try:
                stat = os.stat(get_tasks_file_path(name))
                parts.append((name, stat.st_mtime_ns, stat.st_size))
            except OSError:
                parts.append((name, None, None))
        since = get_low_energy_since()
        parts.append(("low_energy", since.isoformat() if since else None))
        return tuple(parts)

    def _refresh_list(self):
        if self._shut_down:
            return
        if self._ranking_thread is not None:
            self._refresh_pending = True
            return

        self._priority_note = "ranking…"
        self._apply_status()
        self._rank_fingerprint = self._ranking_fingerprint()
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
            # Fallback: sequential list without quadrants.
            self.view_stack.setCurrentWidget(self.tasks_list_widget)
            self._render_list(self._order)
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
        self.shutdown()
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

        ranked = result.get("all_tasks_ranked") or []
        if not ranked:
            self._priority_note = self._explain(result.get("_reason"))
            self._order = self._unranked_tasks()
            # Fallback: sequential list without quadrants.
            self.view_stack.setCurrentWidget(self.tasks_list_widget)
            self._render_list(self._order)
        else:
            self._priority_note = (
                self._explain(result.get("_reason")) if result.get("_reason") else ""
            )
            # Strict rank_tasks() ordering: imminent tier first, then do_now_score.
            self._order = list(ranked)
            # Eisenhower matrix view.
            self.view_stack.setCurrentWidget(self.axis_frame)
            signature = self._ranking_render_signature(result, counts)
            if signature != self._render_signature:
                self._render_matrix(self._order, counts)
                self._render_signature = signature

        self._sync_suggested_button()
        self._apply_status()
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

    def _ranking_render_signature(self, result: dict, counts: dict) -> tuple:
        """Identify the matrix contents so an unchanged result skips a rebuild."""
        ranked = result.get("all_tasks_ranked") or []
        items = tuple(
            (
                task.get("id") or task.get("title"),
                task.get("quadrant"),
                task.get("rank"),
                task.get("goal_id"),
                task.get("goal_source"),
                task.get("goal_match_score"),
                task.get("suggested_goal_id"),
                task.get("suggested_goal_score"),
                task.get("cognitive_weight"),
                task.get("deadline"),
                task.get("description"),
                task.get("notes"),
                task.get("quadrant_override"),
                task.get("remind_at"),
                task.get("snoozed_until"),
                task.get("notification_snoozed"),
                task.get("category"),
                task.get("stalled_boost_applied"),
                task.get("fits_now"),
                task.get("imminent"),
                # The row tooltip is the reason, which low-energy and goal
                # changes can rewrite without reordering anything.
                task.get("reason"),
            )
            for task in ranked
        )
        style = QSettings("system-sl", "AppConfig").value(
            "matrix_layout_style", "side_by_side", type=str
        )
        return (
            items,
            tuple(sorted((k, int(v)) for k, v in (counts or {}).items())),
            style,
            result.get("context"),
            float(result.get("importance_weight", 0.6)),
            float(result.get("urgency_weight", 0.4)),
        )

    def _refresh_next_up_bar(self, tasks: list[dict]) -> None:
        for btn in self._next_up_buttons:
            self.next_up_layout.removeWidget(btn)
            btn.deleteLater()
        self._next_up_buttons = []

        top = tasks[:3]
        if not top:
            self.next_up_bar.setVisible(False)
            return

        tokens = get_current_theme_tokens()
        dark = _is_dark_theme(tokens)
        fg = tokens.get("sys_color_text_main", "#e2e8f0")
        for idx, task in enumerate(top, start=1):
            q_key = str(task.get("quadrant") or "")
            q_accent = _quadrant_accent(q_key, tokens)
            title = str(task.get("title") or "untitled")
            short = title if len(title) <= 24 else title[:23].rstrip() + "…"
            cue = ""
            if task.get("imminent"):
                cue = " · DUE"
            elif task.get("stalled_boost_applied"):
                cue = " · STALLED"
            elif task.get("goal_name") and not task.get("deadline") and float(task.get("importance") or 0) >= 0.60:
                cue = " · CORE"
            btn = QPushButton(f"● #{idx} {short}{cue}")
            btn.setCursor(Qt.PointingHandCursor)
            q_short = _QUADRANT_CONFIG.get(q_key, {}).get("short", "")
            btn.setToolTip(f"{title} ({q_short}) — {_why_here_reason(task)}")
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {_rgba(q_accent, 0.08 if dark else 0.07)};"
                f" border: 1px solid {_rgba(q_accent, 0.35)};"
                f" color: {fg}; border-radius: 5px; padding: 3px 9px; font-size: 11px; }}"
                f"QPushButton:hover {{ background-color: {_rgba(q_accent, 0.16 if dark else 0.13)};"
                f" border-color: {q_accent}; }}"
            )
            tid = task.get("id") or title
            btn.clicked.connect(
                lambda _checked=False, k=tid: self.matrix.set_selected_key(k)
            )
            self.next_up_layout.insertWidget(self.next_up_layout.count() - 1, btn)
            self._next_up_buttons.append(btn)
        self.next_up_bar.setVisible(True)

    @staticmethod
    def _quadrant_summary(quad: str, qtasks: list[dict]) -> str:
        if not qtasks:
            return ""
        parts: list[str] = []
        due_n = sum(1 for t in qtasks if t.get("imminent"))
        stalled_n = sum(1 for t in qtasks if t.get("stalled_boost_applied"))
        pending_n = sum(
            1 for t in qtasks if not t.get("goal_name") and t.get("suggested_goal_name")
        )
        core_n = sum(
            1
            for t in qtasks
            if t.get("goal_name")
            and not t.get("deadline")
            and not t.get("imminent")
            and not t.get("stalled_boost_applied")
            and float(t.get("importance") or 0) >= 0.60
        )
        if due_n:
            parts.append(f"{due_n} DUE")
        if stalled_n:
            parts.append(f"{stalled_n} STALLED")
        if core_n:
            parts.append(f"{core_n} CORE GOAL")
        if pending_n and quad == "Q4":
            parts.append(f"{pending_n} PENDING GOAL")
        if not parts:
            return f"({len(qtasks)})"
        return " · ".join(parts)

    def _render_matrix(self, tasks: list[dict], counts: dict) -> None:
        """Render ranked tasks into the Eisenhower matrix panels."""
        self.matrix.clear_all()
        self._text_to_task = {}

        active_quadrants: list[str] = []
        for q in _QUADRANT_ORDER:
            c = int(counts.get(q, 0))
            if c > 0:
                active_quadrants.append(q)

        # Read layout style preference.
        settings = QSettings("system-sl", "AppConfig")
        style = settings.value("matrix_layout_style", "side_by_side", type=str)
        self._active_quadrants = active_quadrants
        self._matrix_style = style
        self.matrix.relayout(active_quadrants, style=style)

        # Compute a fixed rank-column width from the largest per-quadrant count
        # and strictly sort each quadrant descending by do_now_score.
        by_quad: dict[str, list[dict]] = {q: [] for q in _QUADRANT_ORDER}
        overflow_tasks: list[dict] = []
        for task in tasks:
            q = str(task.get("quadrant") or "")
            if q in by_quad:
                by_quad[q].append(task)
            else:
                overflow_tasks.append(task)
        for q in _QUADRANT_ORDER:
            by_quad[q].sort(
                key=lambda t: (
                    -float(t.get("do_now_score") or 0.0),
                    str(t.get("deadline") or "\uffff"),
                    str(t.get("title") or "").casefold(),
                )
            )
        max_local = max((len(v) for v in by_quad.values()), default=0)
        chip_width = 0
        if max_local > 0:
            rank_font = QFont(self.font())
            rank_font.setPointSizeF(max(7.0, rank_font.pointSizeF() - 1.0))
            rank_font.setBold(True)
            fm = QFontMetrics(rank_font)
            chip_width = fm.horizontalAdvance(str(max_local)) + 10
        for q, panel in self.matrix.panels().items():
            panel.set_rank_chip_width(chip_width)
            panel.set_summary(self._quadrant_summary(q, by_quad[q]))
            scores = [float(t.get("do_now_score") or 0.0) for t in by_quad[q]]
            max_dn = max(scores) if scores else 0.0
            min_dn = min(scores) if scores else 0.0
            span = max_dn - min_dn
            for local_rank, task in enumerate(by_quad[q], start=1):
                if span > 1e-9:
                    dn = float(task.get("do_now_score") or 0.0)
                    intensity = 0.22 + 0.78 * ((dn - min_dn) / span)
                else:
                    intensity = 1.0
                self._add_task_to_matrix(task, local_rank=local_rank, intensity=intensity)

        for task in overflow_tasks:
            self._add_task_to_matrix(task, local_rank=None, intensity=None)

        self._refresh_next_up_bar(tasks)

    def _render_list(self, tasks: list[dict]) -> None:
        """Render unranked tasks sequentially in the fallback list."""
        self.tasks_list_widget.clear()
        self._text_to_task = {}
        self._refresh_next_up_bar([])
        for task in tasks:
            self._add_task_to_list(task)

    def _add_task_to_matrix(
        self,
        task: dict,
        local_rank: int | None = None,
        intensity: float | None = None,
    ) -> None:
        title = str(task.get("title") or "untitled")
        quad = str(task.get("quadrant") or "")

        item = QListWidgetItem(title)
        key = task.get("id") or title
        item.setData(Qt.UserRole, key)
        item.setData(_ROW_KIND_ROLE, "task")
        item.setData(_RANK_ROLE, task.get("rank"))
        item.setData(_LOCAL_RANK_ROLE, local_rank)
        item.setData(_INTENSITY_ROLE, intensity)
        item.setData(_QUADRANT_ROLE, quad or None)
        item.setData(_TASK_META_ROLE, task)
        item.setData(_CATEGORY_ROLE, task.get("category"))
        item.setData(_DEADLINE_ROLE, task.get("deadline"))
        item.setData(_WEIGHT_ROLE, task.get("cognitive_weight"))
        item.setData(_DONE_ROLE, bool(task.get("done") or task.get("completed")))
        item.setFlags(
            Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled
        )
        tooltip = str(task.get("reason") or "")
        if tooltip:
            item.setToolTip(tooltip)

        if quad:
            self.matrix.add_task_item(quad, item)
        else:
            # No quadrant — put in fallback list instead.
            self.tasks_list_widget.addItem(item)
        self._text_to_task[key] = task

    def _add_task_to_list(self, task: dict) -> None:
        title = str(task.get("title") or "untitled")

        item = QListWidgetItem(title)
        key = task.get("id") or title
        item.setData(Qt.UserRole, key)
        item.setData(_ROW_KIND_ROLE, "task")
        item.setData(_TASK_META_ROLE, task)
        item.setData(_CATEGORY_ROLE, task.get("category"))
        item.setData(_DEADLINE_ROLE, task.get("deadline"))
        item.setData(_WEIGHT_ROLE, task.get("cognitive_weight"))
        item.setData(_DONE_ROLE, bool(task.get("done") or task.get("completed")))
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        tooltip = str(task.get("reason") or "")
        if tooltip:
            item.setToolTip(tooltip)
        self.tasks_list_widget.addItem(item)
        self._text_to_task[key] = task

    def _on_matrix_selection_changed(self, source_list: QListWidget) -> None:
        if source_list.selectedItems():
            for panel in self.matrix.panels().values():
                if panel.list is not source_list:
                    panel.list.blockSignals(True)
                    panel.list.clearSelection()
                    panel.list.setCurrentRow(-1)
                    panel.list.blockSignals(False)
        self._update_selected_inspector()

    def _on_matrix_drag_active(self, active: bool) -> None:
        """Expand to all four quadrants while dragging; restore afterwards."""
        if active and not self._drag_expanded:
            self._drag_expanded = True
            self.matrix.relayout(
                list(_QUADRANT_ORDER), style=getattr(self, "_matrix_style", "side_by_side")
            )
        elif not active and self._drag_expanded:
            self._drag_expanded = False
            self.matrix.relayout(
                self._active_quadrants,
                style=getattr(self, "_matrix_style", "side_by_side"),
            )

    def _on_matrix_task_dropped(self, task_id: str, target_quadrant: str) -> None:
        """Persist a drag as a manual quadrant override (or clear it in auto)."""
        task = self._text_to_task.get(task_id) or {}
        auto = str(task.get("auto_quadrant") or task.get("quadrant") or "")
        try:
            if target_quadrant == auto:
                set_task_quadrant_override(task_id, None)
                self._set_status("Quadrant reset to automatic.")
            else:
                set_task_quadrant_override(task_id, target_quadrant)
                self._set_status(
                    f'Pinned "{task.get("title", task_id)}" to {target_quadrant}.'
                )
        except (ValueError, OSError) as exc:
            self._set_status(f"Could not move task: {exc}")
        self._on_matrix_drag_active(False)
        self._refresh_list()

    def _show_matrix_context_menu(self, source_list: QListWidget, pos) -> None:
        item = source_list.itemAt(pos)
        if item is None:
            return
        source_list.setCurrentItem(item)
        task = self._text_to_task.get(item.data(Qt.UserRole)) or {}
        menu = QMenu(source_list)
        notes_action = menu.addAction("Edit notes…")
        override = task.get("quadrant_override")
        reset_action = None
        if override:
            reset_action = menu.addAction(
                f"Reset to auto quadrant ({task.get('auto_quadrant') or '?'})"
            )
        chosen = menu.exec(source_list.viewport().mapToGlobal(pos))
        if chosen is notes_action:
            self._on_notes()
        elif reset_action is not None and chosen is reset_action:
            task_id = task.get("id") or item.data(Qt.UserRole)
            try:
                set_task_quadrant_override(str(task_id), None)
                self._set_status("Quadrant reset to automatic.")
            except (ValueError, OSError) as exc:
                self._set_status(f"Could not reset quadrant: {exc}")
            self._refresh_list()

    def _current_task_dict(self) -> dict | None:
        if self.view_stack.currentWidget() is self.axis_frame:
            item = self.matrix.current_item()
        else:
            item = self.tasks_list_widget.currentItem()
        if item is None or item.data(_ROW_KIND_ROLE) != "task":
            return None
        return self._text_to_task.get(item.data(Qt.UserRole))

    def _update_selected_inspector(self) -> None:
        task = self._current_task_dict()
        if task is None:
            self.details_bar.setVisible(False)
            if self._pending_suggestion is None:
                self.suggestion_bar.setVisible(False)
            return

        parts: list[str] = []
        if "importance" in task and "urgency" in task:
            parts.append(
                f"I={float(task['importance']):.2f} · U={float(task['urgency']):.2f}"
                f" · P={float(task.get('priority', 0.0)):.2f}"
                f" · DN={float(task.get('do_now_score', 0.0)):.2f}"
            )
        parts.append(_why_here_reason(task))
        weight = task.get("cognitive_weight", "medium")
        load = task.get("load")
        fit_note = " (heavy for low-energy)" if task.get("fits_now") is False else ""
        parts.append(
            f"Weight: {weight}" + (f" (load {load:g})" if isinstance(load, (int, float)) else "") + fit_note
        )
        cat = task.get("category")
        if cat:
            parts.append(f"Category: {cat}")
        goal_name = task.get("goal_name")
        goal_source = task.get("goal_source", "none")
        score = task.get("goal_match_score")
        if goal_name:
            score_txt = f" ({score:.2f})" if isinstance(score, (int, float)) else ""
            parts.append(f"Goal: {goal_name} [{goal_source}{score_txt}]")
        else:
            parts.append(f"Goal: unlinked [{goal_source}]")
        if task.get("stalled_boost_applied"):
            parts.append("STALLED boost")
        if task.get("imminent"):
            parts.append("IMMINENT")
        dl = task.get("deadline")
        if dl:
            parts.append(f"Due: {dl}")
        desc = str(task.get("description") or "").strip()
        if desc:
            short_desc = desc if len(desc) <= 48 else desc[:45].rstrip() + "…"
            parts.append(f"Description: {short_desc}")
        notes_text = str(task.get("notes") or "").strip()
        if notes_text:
            first_line = notes_text.splitlines()[0]
            short_notes = (
                first_line if len(first_line) <= 48 else first_line[:45].rstrip() + "…"
            )
            parts.append(f"📝 {short_notes}")
        if task.get("quadrant_override"):
            parts.append(f"Quadrant pinned: {task['quadrant_override']}")
        if task.get("notification_snoozed"):
            parts.append("Notifications muted")
        elif task.get("snoozed_until"):
            parts.append(f"Snoozed until {task['snoozed_until']}")
        elif task.get("remind_at"):
            parts.append(f"Remind at {task['remind_at']}")
        self.details_label.setText("  |  ".join(parts))
        self.details_label.setToolTip(desc or str(task.get("reason") or ""))
        self.details_bar.setVisible(True)

        # Surface persisted SUGGEST matches for the selected unlinked task.
        tid = task.get("id")
        sug_id = task.get("suggested_goal_id")
        sug_name = task.get("suggested_goal_name")
        sug_score = task.get("suggested_goal_score")
        if (
            tid
            and sug_id
            and sug_name
            and (tid, sug_id) not in self._dismissed_suggestions
            and not task.get("goal_id")
        ):
            from goal_engine import GoalMatch, MatchOutcome

            match = GoalMatch(MatchOutcome.SUGGEST, sug_id, sug_score)
            self._show_suggestion_bar(tid, task.get("title", ""), sug_name, match)
        elif self._pending_suggestion is not None and self._pending_suggestion[0] != tid:
            # Keep a just-added suggestion visible until acted on or dismissed.
            pass
        elif self._pending_suggestion is None:
            self.suggestion_bar.setVisible(False)

    @staticmethod
    def _populate_goal_combo(
        combo: QComboBox, selected_goal_id: str | None = None, goals=None
    ) -> None:
        goal_list = list(goals) if goals is not None else load_goals()
        combo.clear()
        combo.addItem(tr("No goal (unlinked)"), None)
        for goal in goal_list:
            combo.addItem(f"{goal.text} (impact {goal.impact}/5)", goal.id)
        _select_combo_value(combo, selected_goal_id)

    def _suggested_tasks(self) -> list[dict]:
        return [
            t
            for t in self._order
            if isinstance(t, dict)
            and not t.get("goal_id")
            and t.get("goal_source", "none") not in ("confirmed", "manual")
            and t.get("suggested_goal_id")
        ]

    def _sync_suggested_button(self) -> None:
        count = len(self._suggested_tasks())
        self.review_suggested_button.setText(f"Suggested ({count})")
        self.review_suggested_button.setVisible(count > 0)

    def _on_review_suggested(self) -> None:
        suggested = self._suggested_tasks()
        if not suggested:
            self._set_status("No suggested goals to review right now.")
            self._sync_suggested_button()
            return
        goals_list = load_goals()
        goals_by_id = {g.id: g for g in goals_list}

        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle("Review Suggested Goals")
        dialog.setMinimumSize(QSize(720, 320))
        layout = QVBoxLayout(dialog)

        hint = QLabel(
            "Confirm a suggested match, pick another goal and click Match Manually, or keep it unlinked."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        table = QTableWidget(len(suggested), 4)
        table.setHorizontalHeaderLabels(["Task", "Suggested Goal", "Manual Match", "Action"])
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)

        changed = False
        from goal_engine import GoalMatch, MatchOutcome

        for row, task in enumerate(suggested):
            tid = task["id"]
            title = str(task.get("title") or "")
            sug_id = task["suggested_goal_id"]
            sug_name = task.get("suggested_goal_name") or goals_by_id.get(sug_id, sug_id)
            sug_score = task.get("suggested_goal_score")
            score_txt = f" ({sug_score:.2f})" if isinstance(sug_score, (int, float)) else ""

            t_item = QTableWidgetItem(title)
            t_item.setToolTip(str(task.get("description") or title))
            s_item = QTableWidgetItem(f"{sug_name}{score_txt}")
            table.setItem(row, 0, t_item)
            table.setItem(row, 1, s_item)

            combo = QComboBox()
            self._populate_goal_combo(combo, sug_id, goals_list)
            table.setCellWidget(row, 2, combo)

            action_w = QWidget()
            action_row = QHBoxLayout(action_w)
            action_row.setContentsMargins(4, 2, 4, 2)
            action_row.setSpacing(4)

            confirm_btn = QPushButton("Confirm")
            match_btn = QPushButton("Match Manually")
            unlink_btn = QPushButton("Keep Unlinked")
            status_cell = action_row

            def _finish_row(msg: str, r_idx: int = row, aw: QWidget = action_w) -> None:
                nonlocal changed
                changed = True
                while aw.layout().count():
                    child = aw.layout().takeAt(0)
                    if child.widget() is not None:
                        child.widget().deleteLater()
                aw.layout().addWidget(QLabel(msg))

            def _confirm(
                _checked=False,
                _tid=tid,
                _gid=sug_id,
                _sc=sug_score,
                _cb=combo,
                _finish=_finish_row,
            ) -> None:
                confirm_task_goal(_tid, GoalMatch(MatchOutcome.SUGGEST, _gid, _sc))
                _cb.setEnabled(False)
                _finish("Confirmed")

            def _manual(
                _checked=False,
                _tid=tid,
                _cb=combo,
                _finish=_finish_row,
            ) -> None:
                picked = _cb.currentData()
                set_task_goal(_tid, picked)
                _cb.setEnabled(False)
                _finish("Matched" if picked else "Unlinked")

            def _keep(
                _checked=False,
                _tid=tid,
                _gid=sug_id,
                _cb=combo,
                _finish=_finish_row,
            ) -> None:
                set_task_goal(_tid, None)
                self._dismissed_suggestions.add((_tid, _gid))
                _cb.setEnabled(False)
                _finish("Unlinked")

            confirm_btn.clicked.connect(_confirm)
            match_btn.clicked.connect(_manual)
            unlink_btn.clicked.connect(_keep)
            status_cell.addWidget(confirm_btn)
            status_cell.addWidget(match_btn)
            status_cell.addWidget(unlink_btn)
            table.setCellWidget(row, 3, action_w)

        layout.addWidget(table, stretch=1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        dialog.exec()
        if changed:
            self._pending_suggestion = None
            self.suggestion_bar.setVisible(False)
            self._refresh_list()

    def _show_suggestion_bar(
        self, task_id: str, task_title: str, goal_text: str, match
    ) -> None:
        self._pending_suggestion = (task_id, task_title, match)
        score_txt = (
            f" (score {match.score:.2f})" if isinstance(match.score, (int, float)) else ""
        )
        self.suggestion_label.setText(
            f"Suggested goal for '{task_title}': {goal_text}{score_txt}"
        )
        self._populate_goal_combo(self.suggestion_goal_combo, match.goal_id)
        self.suggestion_bar.setVisible(True)

    def _on_confirm_suggestion(self) -> None:
        if self._pending_suggestion is None:
            return
        task_id, task_title, match = self._pending_suggestion
        try:
            confirm_task_goal(task_id, match)
            goals_by_id = {g.id: g for g in load_goals()}
            gname = goals_by_id[match.goal_id].text if match.goal_id in goals_by_id else match.goal_id
            self._set_status(f"Confirmed goal '{gname}' for '{task_title}'.")
        except (ValueError, OSError) as exc:
            self._set_status(f"Could not confirm goal: {exc}")
            return
        self._pending_suggestion = None
        self.suggestion_bar.setVisible(False)
        self._refresh_list()

    def _on_manual_match_suggestion(self) -> None:
        if self._pending_suggestion is None:
            return
        task_id, task_title, match = self._pending_suggestion
        chosen_goal_id = self.suggestion_goal_combo.currentData()
        try:
            set_task_goal(task_id, chosen_goal_id)
            if chosen_goal_id is None:
                if match.goal_id:
                    self._dismissed_suggestions.add((task_id, match.goal_id))
                self._set_status(f"Kept '{task_title}' unlinked (manual).")
            else:
                goals_by_id = {g.id: g for g in load_goals()}
                gname = (
                    goals_by_id[chosen_goal_id].text
                    if chosen_goal_id in goals_by_id
                    else chosen_goal_id
                )
                self._set_status(
                    f"Manually matched '{task_title}' to goal '{gname}'."
                )
        except (ValueError, OSError) as exc:
            self._set_status(f"Could not manually match goal: {exc}")
            return
        self._pending_suggestion = None
        self.suggestion_bar.setVisible(False)
        self._refresh_list()

    def _on_dismiss_suggestion(self) -> None:
        if self._pending_suggestion is not None:
            task_id, _title, match = self._pending_suggestion
            if match.goal_id:
                self._dismissed_suggestions.add((task_id, match.goal_id))
        self._pending_suggestion = None
        self.suggestion_bar.setVisible(False)

    def _selected(self):
        if self.view_stack.currentWidget() is self.axis_frame:
            item = self.matrix.current_item()
        else:
            item = self.tasks_list_widget.currentItem()
        if item is None or item.data(_ROW_KIND_ROLE) != "task":
            self._set_status("Select a task first.")
            return None
        return item.data(Qt.UserRole)

    def _run_shortcut(self, action) -> None:
        """Run a keyboard action unless typing, hidden, or a modal owns the key.

        When embedded in a tab, the C/R/E shortcuts must not act on a hidden
        Tasks page while the Player is chatting in another tab.
        """
        if not self.isVisible():
            return
        if QApplication.activeModalWidget() is not None:
            return
        if isinstance(QApplication.focusWidget(), (QLineEdit, QComboBox, QDateEdit)):
            return
        action()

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
            self._set_status(f"Removed: {title}")
        except ValueError as e:
            self._set_status(str(e))
        except OSError as e:
            self._report_write_failure(get_tasks_file_path("tasks.json"), e)
        self._refresh_list()

    def _report_write_failure(self, path: str, error: OSError) -> None:
        record_issue(DataIssue("write_failed", Path(path), detail=str(error)))
        self._set_status(f"Changes could not be saved: {error}")

    def _on_notes(self):
        """Open the selected task's persistent notepad."""
        task = self._current_task_dict()
        if task is None:
            self._set_status("Select a task first.")
            return
        task_id = task.get("id") or None
        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle(tr("Task Notes"))
        dialog.setModal(True)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f'📝 {task.get("title", "")}'))
        editor = QPlainTextEdit(str(task.get("notes") or ""))
        editor.setPlaceholderText(
            "Your persistent notepad for this task — context, links, thoughts…"
        )
        editor.setMinimumSize(QSize(480, 260))
        layout.addWidget(editor, stretch=1)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            if task_id:
                set_task_notes(str(task_id), editor.toPlainText())
            else:
                edit_task(
                    task_id=None,
                    old_title=str(task.get("title") or ""),
                    new_title=str(task.get("title") or ""),
                    notes=editor.toPlainText(),
                )
        except (ValueError, OSError) as exc:
            self._set_status(str(exc))
            return
        self._set_status("Notes saved.")
        self._refresh_list()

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
        current_goal_source = str(task.get("goal_source") or "none")
        current_goal_score = task.get("goal_match_score")
        current_desc = str(task.get("description") or "")
        current_category = str(task.get("category") or DEFAULT_CATEGORY)

        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle(tr("Edit Task"))
        dialog.setModal(True)
        form = QFormLayout(dialog)

        title_edit = QLineEdit(title)
        form.addRow(tr("Title:"), title_edit)

        desc_edit = QLineEdit(current_desc)
        desc_edit.setPlaceholderText("Optional notes (improves goal matching)")
        form.addRow(tr("Description:"), desc_edit)

        notes_edit = QPlainTextEdit(str(task.get("notes") or ""))
        notes_edit.setPlaceholderText(
            "Persistent notepad for this task (not used for goal matching)…"
        )
        notes_edit.setMinimumHeight(90)
        form.addRow(tr("📝 Notes:"), notes_edit)

        category_edit = QLineEdit(current_category)
        form.addRow(tr("Category:"), category_edit)

        current_deadline = current_deadline if isinstance(current_deadline, str) else ""
        deadline_date = current_deadline[:10]
        deadline_time = current_deadline[10:]
        parsed = QDate.fromString(deadline_date, "yyyy-MM-dd")
        has_deadline = parsed.isValid()
        deadline_check, deadline_edit = _make_optional_deadline(
            parsed if has_deadline else None, label=""
        )
        deadline_widget = QWidget()
        deadline_row = QHBoxLayout(deadline_widget)
        deadline_row.setContentsMargins(0, 0, 0, 0)
        deadline_row.addWidget(deadline_check)
        deadline_row.addWidget(deadline_edit)
        deadline_row.addStretch(1)
        form.addRow(tr("Deadline:"), deadline_widget)

        current_remind = str(task.get("remind_at") or "")
        remind_dt = QDateTime()
        for fmt in ("yyyy-MM-ddTHH:mm", "yyyy-MM-dd HH:mm", "yyyy-MM-dd"):
            remind_dt = QDateTime.fromString(current_remind, fmt)
            if remind_dt.isValid():
                break
        has_remind = remind_dt.isValid()
        if not has_remind:
            remind_dt = QDateTime.currentDateTime().addSecs(3600)
        remind_check = QCheckBox(tr("Remind at"))
        remind_edit = QDateTimeEdit()
        remind_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        remind_edit.setCalendarPopup(True)
        remind_edit.setDateTime(remind_dt)
        remind_edit.setEnabled(has_remind)
        remind_check.setChecked(has_remind)
        remind_check.toggled.connect(remind_edit.setEnabled)
        remind_widget = QWidget()
        remind_row = QHBoxLayout(remind_widget)
        remind_row.setContentsMargins(0, 0, 0, 0)
        remind_row.addWidget(remind_check)
        remind_row.addWidget(remind_edit)
        remind_row.addStretch(1)
        form.addRow("", remind_widget)

        weight_combo = _make_weight_combo(current_weight)
        form.addRow(tr("Cognitive weight:"), weight_combo)

        goals_list = load_goals()
        goals_by_id = {g.id: g for g in goals_list}
        goal_combo = QComboBox()
        goal_combo.addItem(tr("No goal (unlinked)"), None)
        for goal in goals_list:
            goal_combo.addItem(f"{goal.text} (impact {goal.impact}/5)", goal.id)
        _select_combo_value(goal_combo, current_goal_id)

        rematch_state: dict = {"match": None, "vector": None}
        score_text = (
            f"{current_goal_score:.3f}"
            if isinstance(current_goal_score, (int, float))
            else "—"
        )
        goal_meta_label = QLabel(f"Source: {current_goal_source} · Match score: {score_text}")
        rematch_btn = QPushButton("Re-match")
        rematch_btn.setToolTip("Re-run goal matcher on the current title and description")

        dialog_open = {"value": True}
        dialog.finished.connect(lambda _r: dialog_open.__setitem__("value", False))

        def _do_rematch() -> None:
            probe_title = title_edit.text().strip()
            if not probe_title:
                goal_meta_label.setText("Enter a title before re-matching.")
                return
            probe_desc = desc_edit.text().strip()
            rematch_btn.setEnabled(False)
            rematch_btn.setText("Matching…")
            goal_meta_label.setText("Matching against goals…")

            def _compute():
                from goal_engine import Task as GoalTask, match_task_to_goal, task_text
                from system_sl.core.vector_converter import make_embedder

                embed_fn = self._embedder or make_embedder()
                probe = GoalTask(
                    id="probe",
                    title=probe_title,
                    description=probe_desc,
                    created_at=date.today(),
                )
                vec = [float(x) for x in embed_fn(task_text(probe))]
                m = match_task_to_goal(vec, goals_list, load_goal_settings())
                return m, vec

            def _done(payload) -> None:
                if not dialog_open["value"]:
                    return
                from goal_engine import MatchOutcome

                rematch_btn.setEnabled(True)
                rematch_btn.setText("Re-match")
                m, vec = payload
                rematch_state["match"] = m
                rematch_state["vector"] = vec
                s_val = f"{m.score:.3f}" if isinstance(m.score, (int, float)) else "—"
                if m.outcome in (MatchOutcome.AUTO, MatchOutcome.SUGGEST) and m.goal_id in goals_by_id:
                    _select_combo_value(goal_combo, m.goal_id)
                    tag = "auto" if m.outcome is MatchOutcome.AUTO else "suggested"
                    goal_meta_label.setText(
                        f"Re-matched ({tag}): {goals_by_id[m.goal_id].text} (score {s_val})"
                    )
                else:
                    _select_combo_value(goal_combo, None)
                    goal_meta_label.setText(f"No goal matched (best score {s_val}).")

            def _fail(exc: str) -> None:
                if not dialog_open["value"]:
                    return
                rematch_btn.setEnabled(True)
                rematch_btn.setText("Re-match")
                goal_meta_label.setText(f"Re-match failed: {exc}")

            run_in_background(_compute, on_result=_done, on_error=_fail)

        rematch_btn.clicked.connect(_do_rematch)
        goal_row_widget = QWidget()
        goal_row = QHBoxLayout(goal_row_widget)
        goal_row.setContentsMargins(0, 0, 0, 0)
        goal_row.addWidget(goal_combo, stretch=1)
        goal_row.addWidget(rematch_btn)
        form.addRow(tr("Goal:"), goal_row_widget)
        form.addRow("", goal_meta_label)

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

        picked_date = _deadline_edit_value(deadline_check, deadline_edit)
        if picked_date is None:
            new_deadline = "" if current_deadline else None
        elif picked_date != parsed and picked_date < QDate.currentDate():
            self._set_status(tr("Deadline cannot be in the past."))
            return
        elif picked_date == parsed:
            new_deadline = None  # unchanged; keep any stored time-of-day
        else:
            picked = picked_date.toString("yyyy-MM-dd")
            new_deadline = picked + (deadline_time if has_deadline else "")

        new_weight = weight_combo.currentData() or "medium"
        new_desc = desc_edit.text().strip()
        new_remind = (
            remind_edit.dateTime().toString("yyyy-MM-ddTHH:mm")
            if remind_check.isChecked()
            else None
        )
        new_category = category_edit.text().strip() or DEFAULT_CATEGORY
        chosen_goal_id = goal_combo.currentData()

        try:
            edit_task(
                task_id=task_id,
                old_title=title,
                new_title=new_title,
                new_deadline=new_deadline,
                new_category=new_category,
                cognitive_weight=new_weight,
                description=new_desc,
                notes=notes_edit.toPlainText(),
                remind_at=new_remind,
                vector=rematch_state["vector"],
            )
            rematched = rematch_state["match"]
            if rematched is not None and chosen_goal_id == rematched.goal_id:
                from goal_engine import MatchOutcome

                if rematched.outcome is MatchOutcome.SUGGEST:
                    confirm_task_goal(task_id, rematched)
                elif rematched.outcome is MatchOutcome.AUTO:
                    edit_task(
                        task_id=task_id,
                        old_title=new_title,
                        new_title=new_title,
                        goal_id=rematched.goal_id,
                        goal_match_score=rematched.score,
                        goal_source="auto",
                    )
                else:
                    set_task_goal(task_id, None)
            elif chosen_goal_id != current_goal_id:
                set_task_goal(task_id, chosen_goal_id)
            if self._pending_suggestion and self._pending_suggestion[0] == task_id:
                self._pending_suggestion = None
                self.suggestion_bar.setVisible(False)
            self._set_status(f"Edited: {new_title}")
        except ValueError as e:
            self._set_status(str(e))
        except OSError as e:
            self._report_write_failure(get_tasks_file_path("tasks.json"), e)
        self._refresh_list()

    def _on_add(self):
        title = self.title_input.text().strip()
        if not title:
            self._set_status(tr("Title is required."))
            return

        weight = self.weight_combo.currentData() or "medium"
        description = self.description_input.text().strip()
        picked_date = _deadline_edit_value(self.deadline_check, self.deadline_edit)
        if picked_date is None:
            deadline = None
        elif picked_date < QDate.currentDate():
            self._set_status(tr("Deadline cannot be in the past."))
            return
        else:
            deadline = picked_date.toString("yyyy-MM-dd")

        enrich_now = self.enrich_toggle_button.isChecked() and not description

        # Clear inputs immediately so the UI feels instant while embedding runs.
        self.title_input.clear()
        self.description_input.clear()
        self.notes_toggle_button.setChecked(False)
        self.deadline_check.setChecked(False)
        self.deadline_edit.setDate(QDate.currentDate())
        _select_combo_value(self.weight_combo, "medium")
        self._set_status(f"Adding '{title}'…")
        self._pending_adds = getattr(self, "_pending_adds", 0) + 1

        def _create():
            with _mutation_lock:
                saved, match = create_task_with_goal_match(
                    title,
                    weight,
                    deadline=deadline,
                    task_type=DEFAULT_CATEGORY,
                    description=description,
                    embedder=self._embedder,
                )
                goals_by_id = {g.id: g for g in load_goals()}
            return saved, match, goals_by_id

        def _done(payload) -> None:
            self._pending_adds = max(0, getattr(self, "_pending_adds", 1) - 1)
            if self._shut_down:
                return
            saved, match, goals_by_id = payload
            from goal_engine import MatchOutcome

            if match.outcome is MatchOutcome.AUTO and match.goal_id in goals_by_id:
                goal = goals_by_id[match.goal_id]
                self._pending_suggestion = None
                self.suggestion_bar.setVisible(False)
                self._set_status(
                    f"Added '{saved['title']}' (auto-linked to goal: {goal.text})"
                )
            elif match.outcome is MatchOutcome.SUGGEST and match.goal_id in goals_by_id:
                goal = goals_by_id[match.goal_id]
                self._show_suggestion_bar(saved["id"], saved["title"], goal.text, match)
                self._set_status(f"Added '{saved['title']}' (suggested goal: {goal.text})")
            else:
                self._pending_suggestion = None
                self.suggestion_bar.setVisible(False)
                self._set_status(f"Added '{saved['title']}'")

            self._refresh_list()

            if enrich_now:
                goal_text = ""
                if match.goal_id and match.goal_id in goals_by_id:
                    goal_text = goals_by_id[match.goal_id].text
                self._start_task_enrichment(saved["id"], saved["title"], goal_text)

        def _fail(error: str) -> None:
            self._pending_adds = max(0, getattr(self, "_pending_adds", 1) - 1)
            if self._shut_down:
                return
            self._set_status(error)
            show_toast(self, error, level="warning", title="Could not add task")

        run_in_background(_create, on_result=_done, on_error=_fail)

    def _on_enrich_toggled(self, checked: bool) -> None:
        from system_sl.chatbot.config import load_config, save_config

        if checked:
            try:
                from system_sl.chatbot.local_model_config import load_local_model_config

                if not load_local_model_config().configured:
                    from system_sl.frontend.gui.local_model_settings import (
                        LocalModelSetupDialog,
                    )

                    dialog = LocalModelSetupDialog(self)
                    if dialog.exec() != LocalModelSetupDialog.DialogCode.Accepted:
                        self.enrich_toggle_button.setChecked(False)
                        self._set_status("AI descriptions off: no local model chosen.")
                        return
                    if not load_local_model_config().configured:
                        self.enrich_toggle_button.setChecked(False)
                        return
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"Could not open local model setup: {exc}")
                self.enrich_toggle_button.setChecked(False)
                return

        try:
            config = load_config()
            config.task_enrichment_enabled = bool(checked)
            save_config(config)
        except Exception as exc:
            self._set_status(f"Could not save the AI setting: {exc}")
            return
        if checked:
            self._set_status(
                "AI descriptions on: new tasks without a description are "
                "enriched in the background with your local model."
            )

    def _start_task_enrichment(self, task_id: str, title: str, goal_text: str) -> None:
        worker = _TaskEnrichWorker(task_id, title, goal_text)
        worker.finished.connect(self._on_task_enriched)
        worker.failed.connect(self._on_task_enrich_failed)
        thread = new_worker_thread(worker)
        thread.start()

    def _on_task_enriched(self, task_id: str, description: str, meta: dict) -> None:
        meta = meta or {}
        if meta.get("status") in ("disabled", "cancelled"):
            return
        self._refresh_list()
        self.tasks_changed.emit()
        if description:
            source_note = " with web sources" if meta.get("sources") else ""
            self._set_status(f"AI description added{source_note}.")

    def _on_task_enrich_failed(self, task_id: str, error: str) -> None:
        logging.getLogger(__name__).debug(
            "task enrichment failed for %s: %s", task_id, error
        )
        self._set_status(f"AI description skipped: {str(error)[:120]}")

    def _on_convert_to_goal(self, index) -> None:
        """G action: turn the selected task's title into an atomic goal."""
        title = str(index.data(Qt.DisplayRole) or "").strip()
        if not title:
            return
        try:
            add_goal(title, 3, embedder=self._embedder)
        except (ValueError, OSError, RuntimeError) as exc:
            self._set_status(str(exc))
            return
        self._set_status(f'Added goal: "{title}"')
        self.goals_changed.emit()


class GoalsManagerWindow(QWidget):
    """Atomic persona goals manager backed by ``goal_engine`` and ``src/system_sl/core/goals.py``."""

    goals_changed = Signal()

    def __init__(self, *, embedder=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Atomic Goals Manager")
        if parent is None:
            self.setMinimumSize(QSize(740, 460))
        self._embedder = embedder

        root = QVBoxLayout(self)

        self.header_label = QLabel("Atomic Persona Goals")
        self.header_label.setObjectName("goalsHeader")
        header_font = QFont(self.header_label.font())
        header_font.setBold(True)
        header_font.setPointSize(max(11, header_font.pointSize() + 1))
        self.header_label.setFont(header_font)
        root.addWidget(self.header_label)

        self.subtitle_label = QLabel(
            "Define concrete goals (impact 1–5). Tasks automatically align to your goals."
        )
        self.subtitle_label.setObjectName("goalsSubtitle")
        self.subtitle_label.setWordWrap(True)
        root.addWidget(self.subtitle_label)

        # Add goal bar
        add_row = QHBoxLayout()
        self.goal_input = QLineEdit()
        self.goal_input.setPlaceholderText("Atomic goal (e.g. 'Learn Docker')")
        self.goal_input.returnPressed.connect(self._on_add_goal)

        self.impact_combo = _make_impact_combo(3)

        self.add_goal_button = QPushButton()
        self.add_goal_button.setObjectName("confirmPrimary")
        self.add_goal_button.setIcon(get_icon("add"))
        self.add_goal_button.setText("Add Goal")
        self.add_goal_button.clicked.connect(self._on_add_goal)

        add_row.addWidget(self.goal_input, stretch=1)
        add_row.addWidget(QLabel("Impact:"))
        add_row.addWidget(self.impact_combo)
        add_row.addWidget(self.add_goal_button)
        root.addLayout(add_row)

        # Goals table
        self.goals_table = QTableWidget(0, 8)
        self.goals_table.setHorizontalHeaderLabels(
            [
                "Goal",
                "Impact",
                "Status",
                "Pending",
                "Last Done",
                "Last Added",
                "Windows (P/W)",
                "Snoozed",
            ]
        )
        self.goals_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.goals_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.goals_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.goals_table.verticalHeader().setVisible(False)
        self.goals_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in range(1, 8):
            self.goals_table.horizontalHeader().setSectionResizeMode(
                col, QHeaderView.ResizeToContents
            )
        root.addWidget(self.goals_table, stretch=1)

        self.goals_empty = QLabel(
            "No atomic goals yet. Add one above to align your tasks automatically."
        )
        self.goals_empty.setObjectName("goalsEmpty")
        self.goals_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.goals_empty.setWordWrap(True)
        self.goals_empty.setVisible(False)
        root.addWidget(self.goals_empty, stretch=1)

        # Actions row
        actions_row = QHBoxLayout()
        self.edit_impact_button = QPushButton()
        self.edit_impact_button.setIcon(get_icon("edit"))
        self.edit_impact_button.setText("Edit Goal / Impact")
        self.edit_impact_button.clicked.connect(self._on_edit_goal)

        self.notes_button = QPushButton()
        self.notes_button.setText("📝 Notes")
        self.notes_button.setToolTip(
            "Open this goal's persistent notepad (free-form notes kept with the goal)"
        )
        self.notes_button.clicked.connect(self._on_goal_notes)

        self.view_tasks_button = QPushButton()
        self.view_tasks_button.setIcon(get_icon("tasks"))
        self.view_tasks_button.setText("Linked Tasks")
        self.view_tasks_button.clicked.connect(self._on_view_goal_tasks)

        self.check_reminders_button = QPushButton()
        self.check_reminders_button.setIcon(get_icon("notifications"))
        self.check_reminders_button.setText("Check Reminders")
        self.check_reminders_button.clicked.connect(self._on_check_reminders)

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
        actions_row.addWidget(self.notes_button)
        actions_row.addWidget(self.view_tasks_button)
        actions_row.addWidget(self.check_reminders_button)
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
        self.setStyleSheet(get_dialog_stylesheet(tokens))

    def refresh_goals(self, *, today: date | None = None) -> None:
        gen = getattr(self, "_refresh_generation", 0) + 1
        self._refresh_generation = gen
        self._goals_refreshing = True
        current_day = today or date.today()

        def _compute():
            from goal_engine import evaluate_goal, is_snoozed

            goals = load_goals()
            settings = load_goal_settings()
            all_tasks = load_all_goal_tasks(default_date=current_day)
            rows = [
                (
                    goal,
                    evaluate_goal(goal, all_tasks, current_day, settings),
                    is_snoozed(goal, current_day),
                )
                for goal in goals
            ]
            return settings, rows

        def _apply(payload) -> None:
            if gen != getattr(self, "_refresh_generation", 0):
                return
            self._goals_refreshing = False
            settings, rows = payload
            self.goals_table.setRowCount(len(rows))
            self.goals_table.setVisible(bool(rows))
            self.goals_empty.setVisible(not rows)
            for row, (goal, status, snoozed) in enumerate(rows):
                state_label, state_color = _goal_state_display().get(
                    status.state, (status.state.value.upper(), "#edf0f5")
                )

                goal_item = QTableWidgetItem(goal.text)
                goal_item.setData(Qt.UserRole, goal.id)
                if str(goal.notes or "").strip():
                    first_line = goal.notes.strip().splitlines()[0]
                    goal_item.setToolTip(
                        f"📝 {first_line if len(first_line) <= 80 else first_line[:77] + '…'}"
                    )

                impact_item = QTableWidgetItem(f"{goal.impact}/5")
                impact_item.setTextAlignment(Qt.AlignCenter)

                status_item = QTableWidgetItem(state_label)
                status_item.setTextAlignment(Qt.AlignCenter)
                status_item.setForeground(QColor(state_color))
                if status.message:
                    status_item.setToolTip(status.message)
                    notes_tip = goal_item.toolTip()
                    goal_item.setToolTip(
                        f"{status.message}\n{notes_tip}" if notes_tip else status.message
                    )

                pending_item = QTableWidgetItem(str(status.pending_count))
                pending_item.setTextAlignment(Qt.AlignCenter)

                last_done_item = QTableWidgetItem(f"{status.days_since_completion}d ago")
                last_done_item.setTextAlignment(Qt.AlignCenter)

                last_added_item = QTableWidgetItem(f"{status.days_since_added}d ago")
                last_added_item.setTextAlignment(Qt.AlignCenter)

                p_win = (
                    f"{goal.plan_window_days}d"
                    if goal.plan_window_days is not None
                    else f"({settings.plan_window_days}d)"
                )
                w_win = (
                    f"{goal.progress_window_days}d"
                    if goal.progress_window_days is not None
                    else f"({settings.progress_window_days}d)"
                )
                windows_item = QTableWidgetItem(f"{p_win} / {w_win}")
                windows_item.setTextAlignment(Qt.AlignCenter)
                windows_item.setToolTip(
                    "Plan window / Progress window (parentheses = global default)"
                )

                snoozed_text = (
                    goal.snooze_until.isoformat()
                    if snoozed and goal.snooze_until
                    else "—"
                )
                snoozed_item = QTableWidgetItem(snoozed_text)
                snoozed_item.setTextAlignment(Qt.AlignCenter)
                rem_info = [
                    f"Remind due: {'yes' if status.should_remind else 'no'}",
                    f"Last reminded: {goal.last_reminded_at.isoformat() if goal.last_reminded_at else 'never'}",
                ]
                snoozed_item.setToolTip("\n".join(rem_info))

                self.goals_table.setItem(row, 0, goal_item)
                self.goals_table.setItem(row, 1, impact_item)
                self.goals_table.setItem(row, 2, status_item)
                self.goals_table.setItem(row, 3, pending_item)
                self.goals_table.setItem(row, 4, last_done_item)
                self.goals_table.setItem(row, 5, last_added_item)
                self.goals_table.setItem(row, 6, windows_item)
                self.goals_table.setItem(row, 7, snoozed_item)

        def _fail(error: str) -> None:
            if gen != getattr(self, "_refresh_generation", 0):
                return
            self._goals_refreshing = False
            self.status_label.setText(f"Could not load goals: {error}")

        run_in_background(_compute, on_result=_apply, on_error=_fail)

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
        self.goal_input.clear()
        _select_combo_value(self.impact_combo, 3)
        self.add_goal_button.setEnabled(False)
        self.status_label.setText(f"Adding goal '{text}'…")
        self._pending_goal_ops = getattr(self, "_pending_goal_ops", 0) + 1

        def _create():
            with _mutation_lock:
                return add_goal(text, impact, embedder=self._embedder)

        def _done(created) -> None:
            self._pending_goal_ops = max(0, getattr(self, "_pending_goal_ops", 1) - 1)
            self.add_goal_button.setEnabled(True)
            self.status_label.setText(
                f"Added goal '{created.text}' (impact {created.impact}/5)."
            )
            self.refresh_goals()
            self.goals_changed.emit()

        def _fail(exc: str) -> None:
            self._pending_goal_ops = max(0, getattr(self, "_pending_goal_ops", 1) - 1)
            self.add_goal_button.setEnabled(True)
            self.status_label.setText(f"Could not add goal: {exc}")
            show_toast(self, f"Could not add goal: {exc}", level="warning", title="Goals")

        run_in_background(_create, on_result=_done, on_error=_fail)

    def _on_edit_goal(self) -> None:
        goal_id = self._selected_goal_id()
        if not goal_id:
            return
        goal = next((g for g in load_goals() if g.id == goal_id), None)
        if goal is None:
            self.status_label.setText("Goal not found.")
            return

        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle("Edit Goal")
        dialog.setModal(True)
        form = QFormLayout(dialog)

        text_edit = QLineEdit(goal.text)
        impact_combo = _make_impact_combo(goal.impact)
        g_settings = load_goal_settings()

        plan_override_check = QCheckBox("Override")
        plan_spin = QSpinBox()
        plan_spin.setRange(1, 365)
        plan_spin.setValue(goal.plan_window_days or g_settings.plan_window_days)
        plan_override_check.setChecked(goal.plan_window_days is not None)
        plan_spin.setEnabled(goal.plan_window_days is not None)
        plan_override_check.toggled.connect(plan_spin.setEnabled)
        plan_row_w = QWidget()
        plan_row = QHBoxLayout(plan_row_w)
        plan_row.setContentsMargins(0, 0, 0, 0)
        plan_row.addWidget(plan_override_check)
        plan_row.addWidget(plan_spin)
        plan_row.addWidget(QLabel(f"(default {g_settings.plan_window_days}d)"))
        plan_row.addStretch(1)

        prog_override_check = QCheckBox("Override")
        prog_spin = QSpinBox()
        prog_spin.setRange(1, 365)
        prog_spin.setValue(goal.progress_window_days or g_settings.progress_window_days)
        prog_override_check.setChecked(goal.progress_window_days is not None)
        prog_spin.setEnabled(goal.progress_window_days is not None)
        prog_override_check.toggled.connect(prog_spin.setEnabled)
        prog_row_w = QWidget()
        prog_row = QHBoxLayout(prog_row_w)
        prog_row.setContentsMargins(0, 0, 0, 0)
        prog_row.addWidget(prog_override_check)
        prog_row.addWidget(prog_spin)
        prog_row.addWidget(QLabel(f"(default {g_settings.progress_window_days}d)"))
        prog_row.addStretch(1)

        goal_notes_edit = QPlainTextEdit(str(goal.notes or ""))
        goal_notes_edit.setPlaceholderText(
            "Persistent notepad for this goal (context, links, thoughts)…"
        )
        goal_notes_edit.setMinimumHeight(90)

        form.addRow("Goal:", text_edit)
        form.addRow("Impact (1–5):", impact_combo)
        form.addRow("Plan window (days):", plan_row_w)
        form.addRow("Progress window (days):", prog_row_w)
        form.addRow("📝 Notes:", goal_notes_edit)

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
        new_plan = plan_spin.value() if plan_override_check.isChecked() else None
        new_prog = prog_spin.value() if prog_override_check.isChecked() else None
        new_notes = goal_notes_edit.toPlainText()
        self.status_label.setText(f"Updating '{new_text}'…")
        self._pending_goal_ops = getattr(self, "_pending_goal_ops", 0) + 1

        def _update():
            with _mutation_lock:
                return update_goal(
                    goal_id,
                    text=new_text,
                    impact=new_impact,
                    plan_window_days=new_plan,
                    progress_window_days=new_prog,
                    notes=new_notes,
                    embedder=self._embedder,
                )

        def _done(updated) -> None:
            self._pending_goal_ops = max(0, getattr(self, "_pending_goal_ops", 1) - 1)
            self.status_label.setText(
                f"Updated '{updated.text}' (impact {updated.impact}/5)."
            )
            self.refresh_goals()
            self.goals_changed.emit()

        def _fail(exc: str) -> None:
            self._pending_goal_ops = max(0, getattr(self, "_pending_goal_ops", 1) - 1)
            self.status_label.setText(f"Could not update goal: {exc}")
            show_toast(self, f"Could not update goal: {exc}", level="warning", title="Goals")

        run_in_background(_update, on_result=_done, on_error=_fail)

    def _on_goal_notes(self) -> None:
        """Open the selected goal's persistent notepad."""
        goal_id = self._selected_goal_id()
        if not goal_id:
            return
        goal = next((g for g in load_goals() if g.id == goal_id), None)
        if goal is None:
            self.status_label.setText("Goal not found.")
            return
        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle("Goal Notes")
        dialog.setModal(True)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f"📝 {goal.text}"))
        editor = QPlainTextEdit(str(goal.notes or ""))
        editor.setPlaceholderText(
            "Your persistent notepad for this goal — context, links, thoughts…"
        )
        editor.setMinimumSize(QSize(480, 260))
        layout.addWidget(editor, stretch=1)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            update_goal(goal_id, notes=editor.toPlainText(), embedder=self._embedder)
        except (ValueError, OSError) as exc:
            self.status_label.setText(f"Could not save notes: {exc}")
            return
        self.status_label.setText("Notes saved.")
        self.refresh_goals()
        self.goals_changed.emit()

    def _on_view_goal_tasks(self) -> None:
        goal_id = self._selected_goal_id()
        if not goal_id:
            return
        goal = next((g for g in load_goals() if g.id == goal_id), None)
        if goal is None:
            self.status_label.setText("Goal not found.")
            return

        linked = [
            t
            for t in load_tasks()
            if isinstance(t, dict) and t.get("goal_id") == goal_id
        ]
        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle(f"Linked Tasks — {goal.text}")
        dialog.setMinimumSize(QSize(560, 300))
        layout = QVBoxLayout(dialog)

        table = QTableWidget(len(linked), 4)
        table.setHorizontalHeaderLabels(["Task", "Weight", "Link Source", "Match Score"])
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in range(1, 4):
            table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)

        for r, task in enumerate(linked):
            ti = QTableWidgetItem(str(task.get("title") or ""))
            ti.setData(Qt.UserRole, task.get("id"))
            wi = QTableWidgetItem(str(task.get("cognitive_weight") or "medium"))
            wi.setTextAlignment(Qt.AlignCenter)
            si = QTableWidgetItem(str(task.get("goal_source") or "none"))
            si.setTextAlignment(Qt.AlignCenter)
            sc = task.get("goal_match_score")
            sci = QTableWidgetItem(
                f"{sc:.3f}" if isinstance(sc, (int, float)) else "—"
            )
            sci.setTextAlignment(Qt.AlignCenter)
            table.setItem(r, 0, ti)
            table.setItem(r, 1, wi)
            table.setItem(r, 2, si)
            table.setItem(r, 3, sci)
        layout.addWidget(table, stretch=1)

        if not linked:
            layout.addWidget(QLabel("No pending tasks are currently linked to this goal."))

        btn_row = QHBoxLayout()
        unlink_btn = QPushButton("Unlink Selected")
        unlink_btn.setEnabled(bool(linked))

        def _unlink() -> None:
            row = table.currentRow()
            if row < 0:
                return
            item = table.item(row, 0)
            tid = item.data(Qt.UserRole) if item is not None else None
            if not tid:
                return
            set_task_goal(tid, None)
            table.removeRow(row)
            unlink_btn.setEnabled(table.rowCount() > 0)
            self.refresh_goals()
            self.goals_changed.emit()

        unlink_btn.clicked.connect(_unlink)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.accept)
        btn_row.addWidget(unlink_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)
        dialog.exec()

    def _on_check_reminders(self) -> None:
        reminders = get_due_reminders(mark_reminded=False)
        if not reminders:
            self.status_label.setText("No goals need neglect reminders right now.")
            return
        dialog = GoalRemindersDialog(reminders, parent=_dialog_parent(self))
        dialog.snoozed.connect(self.refresh_goals)
        dialog.snoozed.connect(self.goals_changed.emit)
        dialog.exec()

    def _on_snooze_goal(self) -> None:
        goal_id = self._selected_goal_id()
        if not goal_id:
            return
        goal = next((g for g in load_goals() if g.id == goal_id), None)
        if goal is None:
            self.status_label.setText("Goal not found.")
            return

        dialog = QDialog(_dialog_parent(self))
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
            _dialog_parent(self),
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

            state_label, _ = _goal_state_display().get(
                status.state, (status.state.value.upper(), "")
            )
            row_layout.addWidget(
                _make_reminder_chip(state_label, status.state, status.message)
            )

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

        dialog_layout = QVBoxLayout(self)
        dialog_layout.setContentsMargins(12, 12, 12, 12)
        card = QFrame()
        card.setObjectName("dialogCard")
        self._dialog_card = card
        dialog_layout.addWidget(card)
        root = QVBoxLayout(card)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # Header label
        header = QLabel(f"Review {len(tasks)} task(s) extracted from document:")
        header.setObjectName("batchHeader")
        self._header = header
        self._style_header(tokens)
        root.addWidget(header)

        # Table widget
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["", "Task Title", "Category", "Deadline (YYYY-MM-DD[ HH:MM])"])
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
        self.ok_btn.setObjectName("confirmPrimary")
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
        tint = QColor(tokens.get("sys_color_alert", "#f87171"))
        tint.setAlpha(70)
        return tint

    def _style_header(self, tokens: dict) -> None:
        """Apply shared dialog QSS and subtle elevation on the dialog layer."""
        from PySide6.QtWidgets import QGraphicsDropShadowEffect

        from system_sl.frontend.gui.theme import derive_tokens

        self.setStyleSheet(get_dialog_stylesheet(tokens))
        # Shadow lives on the inner elevated card, which has 12px of dialog
        # margin around it, so it never clips without WA_TranslucentBackground.
        card = self._dialog_card
        effect = card.graphicsEffect()
        if not isinstance(effect, QGraphicsDropShadowEffect):
            effect = QGraphicsDropShadowEffect(card)
            card.setGraphicsEffect(effect)
        effect.setBlurRadius(18)
        effect.setXOffset(0)
        effect.setYOffset(6)
        effect.setColor(QColor(derive_tokens(tokens)["sys_color_shadow"]))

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
                # Use the same ISO date/datetime parser as stored tasks and the
                # chatbot: accepts T or space separators and real calendar dates.
                try:
                    clean_deadline_value(deadline)
                except ValueError:
                    invalid_deadlines.append(f"Row {row + 1}: invalid date format '{deadline}' (expected YYYY-MM-DD or YYYY-MM-DDTHH:MM)")

        if invalid_deadlines:
            show_toast(self, "\n".join(invalid_deadlines), level="warning", title="Invalid Deadlines")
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


class GoalBatchProposalDialog(QDialog):
    """Review and confirm several goals proposed from an uploaded document.

    The dialog only collects the Player's choices; it never embeds or writes
    anything. The chat panel performs the writes on a worker thread so MiniLM
    loading cannot freeze the GUI.
    """

    confirmed = Signal(list)  # list of selected goal dicts
    cancelled = Signal()

    def __init__(self, goals: list[dict], parent=None, *, existing_texts=None):
        super().__init__(parent)
        self.setWindowTitle("Confirm Goals from Document")
        self.setMinimumSize(640, 420)
        # Non-modal, like BatchProposalDialog: exactly one of confirmed or
        # cancelled is emitted however the window closes.
        self._decided = False

        tokens = get_current_theme_tokens()
        self._duplicate_tint = self._tint_for(tokens)
        self._duplicate_rows: list[int] = []

        if existing_texts is None:
            existing_texts = {g.text.casefold() for g in load_goals()}
        self._existing_texts = {str(t).strip().casefold() for t in existing_texts}

        dialog_layout = QVBoxLayout(self)
        dialog_layout.setContentsMargins(12, 12, 12, 12)
        card = QFrame()
        card.setObjectName("dialogCard")
        self._dialog_card = card
        dialog_layout.addWidget(card)
        root = QVBoxLayout(card)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self._header = QLabel(f"Review {len(goals)} goal(s) extracted from the document:")
        self._header.setObjectName("batchHeader")
        self._style_header(tokens)
        root.addWidget(self._header)

        self.table = QTableWidget()
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["", "Goal", "Impact (1-5)"])
        self.table.setRowCount(len(goals))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked
        )
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)

        header_item = QTableWidgetItem()
        header_item.setIcon(get_icon("complete", size=14))
        self.table.setHorizontalHeaderItem(0, header_item)

        for row, goal in enumerate(goals):
            checkbox = QTableWidgetItem()
            checkbox.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            checkbox.setCheckState(Qt.Checked)
            self.table.setItem(row, 0, checkbox)

            text = str(goal.get("text") or "").strip()
            text_item = QTableWidgetItem(text)
            text_item.setFlags(
                Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable
            )
            self.table.setItem(row, 1, text_item)

            try:
                impact = int(goal.get("impact", 3))
            except (TypeError, ValueError):
                impact = 3
            impact_item = QTableWidgetItem(str(impact))
            impact_item.setTextAlignment(Qt.AlignCenter)
            impact_item.setFlags(
                Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable
            )
            self.table.setItem(row, 2, impact_item)

            if text.casefold() in self._existing_texts:
                self._duplicate_rows.append(row)
                for col in range(3):
                    item = self.table.item(row, col)
                    if item:
                        item.setBackground(self._duplicate_tint)
                        item.setToolTip(
                            "A goal with this text already exists. Adding it "
                            "creates a second goal with the same text."
                        )

        root.addWidget(self.table, stretch=1)

        btn_row = QHBoxLayout()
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

        self.ok_btn = QPushButton()
        self.ok_btn.setObjectName("confirmPrimary")
        self.ok_btn.setIcon(get_icon("confirm_add"))
        self.ok_btn.setText("Add Selected Goals")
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
        tint = QColor(tokens.get("sys_color_alert", "#f87171"))
        tint.setAlpha(70)
        return tint

    def _style_header(self, tokens: dict) -> None:
        """Apply shared dialog QSS and subtle elevation on the dialog layer."""
        from PySide6.QtWidgets import QGraphicsDropShadowEffect

        from system_sl.frontend.gui.theme import derive_tokens

        self.setStyleSheet(get_dialog_stylesheet(tokens))
        # Shadow lives on the inner elevated card, which has 12px of dialog
        # margin around it, so it never clips without WA_TranslucentBackground.
        card = self._dialog_card
        effect = card.graphicsEffect()
        if not isinstance(effect, QGraphicsDropShadowEffect):
            effect = QGraphicsDropShadowEffect(card)
            card.setGraphicsEffect(effect)
        effect.setBlurRadius(18)
        effect.setXOffset(0)
        effect.setYOffset(6)
        effect.setColor(QColor(derive_tokens(tokens)["sys_color_shadow"]))

    def refresh_theme(self, tokens: dict | None = None) -> None:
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

    def get_selected_goals(self) -> list[tuple[int, dict]]:
        """Return ``(row, goal)`` for every checked, valid row."""
        result: list[tuple[int, dict]] = []
        for row in range(self.table.rowCount()):
            checkbox = self.table.item(row, 0)
            if not checkbox or checkbox.checkState() != Qt.Checked:
                continue
            text_item = self.table.item(row, 1)
            impact_item = self.table.item(row, 2)
            text = text_item.text().strip() if text_item else ""
            if not text:
                continue
            try:
                impact = int(impact_item.text().strip()) if impact_item else 3
            except (TypeError, ValueError):
                impact = 0
            result.append(
                (
                    row,
                    {
                        "text": text,
                        "impact": impact,
                        "source_index": row,
                    },
                )
            )
        return result

    def _on_accept(self) -> None:
        selected = self.get_selected_goals()
        if not selected:
            show_toast(self, "Select at least one goal.", level="warning", title="No Goals Selected")
            return

        errors = []
        for row, goal in selected:
            if not 1 <= int(goal["impact"]) <= 5:
                errors.append(
                    f"Row {row + 1}: impact must be a whole number from 1 to 5."
                )
        if errors:
            show_toast(self, "\n".join(errors), level="warning", title="Invalid Goals")
            return

        self._decided = True
        self.confirmed.emit([goal for _row, goal in selected])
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
