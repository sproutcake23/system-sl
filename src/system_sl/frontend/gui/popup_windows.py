import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import (
    QDate,
    QDateTime,
    QObject,
    QPoint,
    QRect,
    QSize,
    Qt,
    QSettings,
    QThread,
    QTime,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QKeySequence, QPen, QShortcut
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
    QPushButton,
    QSizePolicy,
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
)
from system_sl.frontend.gui.data_issue_reporter import (
    drain_data_issues,
    latest_data_issue_summary,
)
from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import (
    get_current_theme_tokens,
    get_dialog_stylesheet,
    theme_generation,
    token_color,
)
from system_sl.utils.data_health import DataIssue, record_issue
from system_sl.utils.i18n import tr
from system_sl.utils.paths import get_tasks_file_path
from system_sl.utils.task_display import (
    QUADRANT_DISPLAY as _QUADRANT_CONFIG,
    compact_task_badges as _compact_task_badges,
    context_color as _shared_context_color,
    format_context_banner as _format_context_banner,
    quadrant_accent as _shared_quadrant_accent,
    why_here_reason as _why_here_reason,
)
from system_sl.utils.worker_threads import new_worker_thread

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
_DEADLINE_ROLE = Qt.UserRole + 9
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
    tokens = get_current_theme_tokens()
    chip = QFrame()
    chip.setObjectName("goalStateChip")
    chip.setStyleSheet(
        "QFrame#goalStateChip {"
        "padding: 2px 6px; border-radius: 3px;"
        f"border: 1px solid {tokens.get('sys_color_border', '#262626')};"
        f"background-color: {tokens.get('sys_color_primary_dim', 'transparent')};"
        "}"
    )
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
    text.setStyleSheet(
        f"font-weight: bold; font-size: 11px;"
        f"color: {tokens.get('sys_color_button_text', '#8db8fb')};"
    )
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
        # Suppress Qt's own down-arrow painting so our chevron is the only one.
        self.setStyleSheet(
            "QComboBox::down-arrow { image: none; width: 0px; height: 0px; }"
        )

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


_DETAIL_CHIP_TONES: dict[str, tuple[str, str, str]] = {
    # tone: (foreground token, background token, border token)
    "primary": ("sys_color_primary", "sys_color_primary_soft", "sys_color_edge_light"),
    "muted": ("sys_color_text_muted", "transparent", "sys_color_border"),
}


def _detail_chip_style(tokens: dict, tone: str) -> str:
    fg_key, bg_key, border_key = _DETAIL_CHIP_TONES.get(
        tone, _DETAIL_CHIP_TONES["primary"]
    )
    fg = tokens.get(fg_key, "rgba(148, 163, 184, 1)")
    bg = tokens.get(bg_key, "transparent")
    border = tokens.get(border_key, tokens.get("sys_color_border", "#333333"))
    return (
        "QLabel {"
        f" color: {fg}; background-color: {bg};"
        f" border: 1px solid {border}; border-radius: 8px;"
        " padding: 1px 7px; font-size: 10px; font-weight: 600;"
        " }"
    )


def _make_composer_deadline() -> tuple[QCheckBox, QDateTimeEdit, QCheckBox]:
    """Bottom-bar deadline picker: date-only by default, optional exact time.

    Date-only deadlines are stored as ``YYYY-MM-DD`` (end-of-day 23:59 in the
    priority engine); ticking Time switches to ``YYYY-MM-DD HH:mm`` for
    exact same-day deadlines.
    """
    checkbox = QCheckBox("Deadline")
    checkbox.setToolTip(
        "Tick to set a deadline (date-only means end of day, 23:59)"
    )
    edit = QDateTimeEdit()
    edit.setCalendarPopup(True)
    initial = QDateTime.currentDateTime()
    initial.setTime(QTime(23, 59))
    edit.setDateTime(initial)
    edit.setDisplayFormat("yyyy-MM-dd")
    edit.setEnabled(False)
    edit.setToolTip(
        "Pick a date; tick Time to also set an exact HH:MM deadline"
    )

    time_check = QCheckBox("Time")
    time_check.setToolTip("Include an exact HH:MM time with the deadline")
    time_check.setEnabled(False)

    def _on_deadline_toggled(checked: bool) -> None:
        edit.setEnabled(checked)
        time_check.setEnabled(checked)
        if not checked:
            time_check.setChecked(False)

    def _on_time_toggled(checked: bool) -> None:
        edit.setDisplayFormat("yyyy-MM-dd HH:mm" if checked else "yyyy-MM-dd")
        if not checked:
            current = edit.dateTime()
            current.setTime(QTime(23, 59))
            edit.setDateTime(current)

    checkbox.toggled.connect(_on_deadline_toggled)
    time_check.toggled.connect(_on_time_toggled)
    return checkbox, edit, time_check


def _composer_deadline_value(
    checkbox: QCheckBox, edit: QDateTimeEdit, time_check: QCheckBox
) -> str | None:
    """Serialized composer deadline: ``YYYY-MM-DD`` or ``YYYY-MM-DD HH:mm``."""
    if not checkbox.isChecked():
        return None
    if time_check.isChecked():
        return edit.dateTime().toString("yyyy-MM-dd HH:mm")
    return edit.date().toString("yyyy-MM-dd")


class _TaskRowDelegate(QStyledItemDelegate):
    """Task row: rank, intensity bar, compact badges and deadline pill."""


    def __init__(self, parent=None, rank_chip_width: int = 0):
        super().__init__(parent)
        self._rank_chip_width = rank_chip_width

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
    def _deadline_pill_width(text: str, tokens: dict, done: bool, font: QFont, max_width: int = 130) -> tuple[int, str]:
        """Return ``(width, elided_label)`` for a compact deadline pill."""
        ink_key, _ = _TaskRowDelegate._deadline_state(text, done)
        fm = QFontMetrics(font)
        label = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(0, max_width))
        return 24 + fm.horizontalAdvance(label), label

    @staticmethod
    def _draw_deadline_pill(
        painter,
        right_x: int,
        center_y: int,
        text: str,
        tokens: dict,
        done: bool,
        font: QFont,
        max_width: int = 130,
    ) -> int:
        """Draw a compact clock/timer pill; returns its width."""
        ink_key, fill_key = _TaskRowDelegate._deadline_state(text, done)
        ink = token_color(tokens, ink_key)
        fill = token_color(tokens, fill_key)
        width, label = _TaskRowDelegate._deadline_pill_width(
            text, tokens, done, font, max_width
        )
        pill = QRect(right_x - width, center_y - 9, width, 18)
        painter.setPen(QPen(token_color(tokens, "sys_color_edge_light"), 1))
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(pill, 9, 9)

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

        from system_sl.frontend.gui.theme import derive_tokens

        tokens = derive_tokens(get_current_theme_tokens())
        data_color = tokens["sys_color_accent_data"]
        text_color = tokens["sys_color_text_main"]
        muted_color = tokens["sys_color_text_muted"]
        border_color = tokens["sys_color_border"]
        alert_color = tokens["sys_color_alert"]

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
            bar_color = QColor("#f59e0b" if is_pending_goal else data_color)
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

        # Rank column: fixed width keeps ranks aligned across quadrants.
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

        # Every remaining element gets its own non-overlapping horizontal band,
        # laid out right-to-left: deadline pill, badges, then the elided title.
        min_title_width = 80
        center_y = rect.center().y()
        right_edge = rect.right()

        small_font = QFont(opt.font)
        small_font.setPointSizeF(max(7.0, opt.font.pointSizeF() - 1.5))

        deadline = str(index.data(_DEADLINE_ROLE) or "").strip()

        if deadline:
            done = bool(index.data(_DONE_ROLE))
            label_max = min(130, max(0, right_edge - title_x - min_title_width - 24))
            pill_w, _ = self._deadline_pill_width(
                deadline, tokens, done, small_font, max_width=label_max
            )
            if right_edge - pill_w - title_x >= min_title_width:
                drawn_w = self._draw_deadline_pill(
                    painter,
                    right_edge,
                    center_y,
                    deadline,
                    tokens,
                    done,
                    small_font,
                    max_width=label_max,
                )
                right_edge -= drawn_w + 6

        badges = self._build_badges(meta) if meta else []
        badge_font = QFont(opt.font)
        badge_font.setPointSizeF(max(7.0, opt.font.pointSizeF() - 2.0))
        badge_fm = QFontMetrics(badge_font)
        badge_rects: list[tuple[QRect, str, str]] = []
        badge_edge = right_edge
        for label, kind in reversed(badges):
            # The deadline pill already shows the date; skip its MM-DD badge.
            if deadline and len(deadline) >= 10 and label == deadline[5:10]:
                continue
            tw = badge_fm.horizontalAdvance(label) + 10
            if badge_edge - tw - title_x < min_title_width:
                continue
            bx = badge_edge - tw
            bh = min(rect.height() - 2, badge_fm.height() + 4)
            by = rect.top() + (rect.height() - bh) // 2
            badge_rects.append((QRect(bx, by, tw, bh), label, kind))
            badge_edge = bx - 4

        painter.setFont(badge_font)
        for brect, label, kind in badge_rects:
            if kind == "core":
                fg = QColor(tokens["sys_color_success"])
                bc = QColor(fg)
                bc.setAlpha(180)
            elif kind == "goal":
                fg, bc = QColor(data_color), QColor(data_color)
                bc.setAlpha(150)
            elif kind == "suggest":
                fg, bc = QColor(tokens["sys_color_warning"]), QColor(tokens["sys_color_warning"])
                bc.setAlpha(180)
            elif kind == "warn":
                fg, bc = QColor(tokens["sys_color_warning"]), QColor(tokens["sys_color_warning"])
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

        right_edge = badge_edge

        # Single elided title in the space left between rank and right controls.
        title_width = max(0, right_edge - title_x - 4)
        title_font = QFont(opt.font)
        fm_title = QFontMetrics(title_font)
        elided_title = fm_title.elidedText(title, Qt.TextElideMode.ElideRight, title_width)
        painter.setFont(title_font)
        painter.setPen(QColor(data_color if selected else text_color))
        painter.drawText(
            QRect(title_x, rect.top(), title_width, rect.height()),
            Qt.AlignVCenter | Qt.AlignLeft,
            elided_title,
        )
        painter.restore()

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


def _context_accent(context_key: str, tokens: dict | None = None) -> str:
    return _shared_context_color(context_key, is_dark=_is_dark_theme(tokens))


def _rgba(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.2f})"

_QUADRANT_ORDER = ("Q1", "Q2", "Q3", "Q4")


class _QuadrantPanel(QFrame):
    """A single quadrant panel in the Eisenhower matrix.

    Theme-tinted card with a title row, optional subtitle and its task list.
    """

    def __init__(self, quadrant_key: str, parent=None, rank_chip_width: int = 0):
        super().__init__(parent)
        self.quadrant_key = quadrant_key
        cfg = _QUADRANT_CONFIG[quadrant_key]

        self.setObjectName(f"quadrantPanel{quadrant_key}")
        self.setFrameShape(QFrame.NoFrame)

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
        self.list = QListWidget()
        self.list.setObjectName("quadrantList")
        self.list.setItemDelegate(_TaskRowDelegate(self.list, rank_chip_width))
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setFrameShape(QFrame.NoFrame)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setSpacing(2)
        layout.addWidget(self.list)

        self.refresh_theme()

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
        title_fg = tokens.get("sys_color_text_main", "#e2e8f0")
        card_bg = _rgba(accent, 0.045 if dark else 0.025)
        card_border = _rgba(accent, 0.24 if dark else 0.16)
        pill_bg = _rgba(accent, 0.11 if dark else 0.08)
        sel_bg = _rgba(accent, 0.16 if dark else 0.10)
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
            f" color: {title_fg}; background: transparent; border: none;"
        )
        self.action_pill.setStyleSheet(
            f"font-size: 9px; font-weight: bold; letter-spacing: 0.5px;"
            f" color: {accent}; background-color: {pill_bg};"
            f" border: 1px solid {_rgba(accent, 0.24)};"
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
        self._compact = False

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

    def set_compact(self, compact: bool) -> None:
        """Drop the long end labels when the matrix column is narrow."""
        self._compact = bool(compact)
        for widget in (
            self.left_label,
            self.right_label,
            self.left_line,
            self.right_line,
        ):
            widget.setVisible(not self._compact)
        self.layout().setContentsMargins(
            *((6, 4, 6, 4) if self._compact else (10, 5, 10, 5))
        )
        self.layout().setSpacing(4 if self._compact else 8)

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
        accent = (
            _context_accent("pressure", tokens)
            if self.is_primary
            else tokens.get("sys_color_text_highlight", primary)
        )
        track_bg = "rgba(255, 255, 255, 0.02)" if dark else "rgba(15, 23, 42, 0.02)"
        pill_fg = tokens.get("sys_color_text_secondary", secondary) if self.is_primary else muted
        pill_bg = _rgba(accent, 0.07 if dark else 0.05) if self.is_primary else "transparent"
        pill_border = _rgba(accent, 0.28) if self.is_primary else border
        end_color = secondary if self.is_primary else muted
        line_color = _rgba(accent, 0.28) if self.is_primary else border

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
        accent = (
            _context_accent("growth", tokens)
            if self.is_primary
            else tokens.get("sys_color_text_highlight", primary)
        )
        border = tokens.get("sys_color_border", "#262626")
        track_bg = "rgba(255, 255, 255, 0.02)" if dark else "rgba(15, 23, 42, 0.02)"
        top_fg = tokens.get("sys_color_text_secondary", muted) if self.is_primary else muted
        top_bg = _rgba(accent, 0.07 if dark else 0.05) if self.is_primary else "transparent"
        top_border = _rgba(accent, 0.28) if self.is_primary else border
        line_color = _rgba(accent, 0.28) if self.is_primary else border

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

    Draws the Eisenhower matrix as a theme-tinted grid of quadrant cards.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("matrixContainer")
        # Plain QWidget subclasses do not paint QSS backgrounds unless this is
        # set, and an object-specific selector avoids cascading to descendants.
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._panels: dict[str, _QuadrantPanel] = {}
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(8, 8, 8, 8)
        self._layout.setSpacing(8)

        for q in _QUADRANT_ORDER:
            panel = _QuadrantPanel(q, self)
            self._panels[q] = panel

        self.refresh_theme()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        """Follow the app palette instead of a hardcoded black background."""
        tokens = tokens or get_current_theme_tokens()
        background = tokens.get("sys_color_background", "#0a0a0a")
        self.setStyleSheet(
            f"QWidget#matrixContainer {{ background-color: {background}; }}"
        )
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
        """Keep all four quadrants visible in a fixed 2×2 grid.

        The grid never collapses, resizes, or reorders based on which
        quadrants have tasks; empty panels stay in place so the matrix does
        not shift under the user. ``active_quadrants`` and ``style`` are kept
        for call-site compatibility and ignored.
        """
        # Clear existing placements.
        while self._layout.count():
            child = self._layout.takeAt(0)
            if child.widget() is not None:
                child.widget().setParent(None)

        for panel in self._panels.values():
            panel.hide()

        # Every quadrant card paints its own soft accent border & tint.
        tokens = get_current_theme_tokens()
        for panel in self._panels.values():
            panel.refresh_theme(tokens)

        # Fixed 2×2 grid: Q1 top-left, Q2 top-right, Q3 bottom-left, Q4 bottom-right.
        self._place_side_by_side(_QUADRANT_ORDER[0], _QUADRANT_ORDER[1], row=0)
        self._place_side_by_side(_QUADRANT_ORDER[2], _QUADRANT_ORDER[3], row=1)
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


class TasksWindow(QWidget):
    """Priority-ranked task window powered by ``goal_engine`` and ``priority_engine``."""

    goals_changed = Signal()
    tasks_changed = Signal()

    def __init__(self, *, embedder=None, parent=None, low_energy_button=None):
        super().__init__(parent)
        self.setWindowTitle("Tasks")
        # A standalone window keeps its comfortable size; an embedded tab must
        # not force the whole main window to be ~860px wide.
        if parent is None:
            self.setMinimumSize(QSize(860, 480))
        self._embedder = embedder
        self._matrix_compact = False
        self._active_quadrants: list[str] = []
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
        # Context weights of the latest ranking pass, used by the inspector and
        # row tooltips (defaults match a fresh GROWTH pass).
        self._last_ranking_context: tuple[str, float, float] = ("growth", 0.6, 0.4)
        self._bar_compact: bool | None = None
        self._applied_theme_generation = theme_generation()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header: context icon + label.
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

        self.low_energy_button = low_energy_button or QPushButton()
        self.low_energy_button.setIcon(get_icon("energy"))
        self.low_energy_button.setCheckable(True)
        self.low_energy_button.setCursor(Qt.PointingHandCursor)
        self.low_energy_button.clicked.connect(self._on_toggle_low_energy)
        self.low_energy_button.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid #333333; "
            "color: #aaaaaa; padding: 2px 8px; font-size: 11px; }"
            "QPushButton:checked { border-color: #ffd700; color: #ffd700; }"
        )
        if low_energy_button is None:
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
        self.suggestion_bar.setContentsMargins(0, 6, 0, 6)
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
        self.next_up_bar.setContentsMargins(0, 6, 0, 6)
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
        self.matrix = _MatrixContainer(self.axis_frame)
        for q_panel in self.matrix.panels().values():
            q_panel.list.itemSelectionChanged.connect(
                lambda lst=q_panel.list: self._on_matrix_selection_changed(lst)
            )
            q_panel.list.itemDoubleClicked.connect(lambda _item: self._on_edit())
            q_panel.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            q_panel.list.customContextMenuRequested.connect(
                lambda pos, lst=q_panel.list: self._show_task_context_menu(pos, lst)
            )
        axis_grid.addWidget(self.matrix, 1, 1)
        axis_grid.setColumnStretch(1, 1)
        axis_grid.setRowStretch(1, 1)
        axis_outer.addLayout(axis_grid, stretch=1)
        self.view_stack.addWidget(self.axis_frame)

        # Fallback list: sequential unranked tasks
        self.tasks_list_widget = QListWidget()
        self.tasks_list_widget.setItemDelegate(_TaskRowDelegate(self.tasks_list_widget))
        self.tasks_list_widget.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tasks_list_widget.itemSelectionChanged.connect(
            self._update_selected_inspector
        )
        self.tasks_list_widget.itemDoubleClicked.connect(lambda _item: self._on_edit())
        self.tasks_list_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tasks_list_widget.customContextMenuRequested.connect(
            lambda pos: self._show_task_context_menu(pos, self.tasks_list_widget)
        )
        self.tasks_list_widget.hide()
        self.view_stack.addWidget(self.tasks_list_widget)

        self.view_stack.setContentsMargins(0, 6, 0, 0)
        root.addWidget(self.view_stack, stretch=1)

        # Compact inspector strip for the selected task's backend metadata.
        self.details_bar = QFrame()
        self.details_bar.setObjectName("taskDetailsBar")
        details_layout = QHBoxLayout(self.details_bar)
        details_layout.setContentsMargins(10, 4, 10, 4)
        details_layout.setSpacing(8)
        # Plain-text mirror kept for tooltips and accessibility; the visible
        # strip is rendered as friendly chip rows by _render_task_details().
        self.details_label = QLabel("")
        self.details_label.setTextFormat(Qt.PlainText)
        self.details_label.setVisible(False)
        self.details_content = QWidget()
        detail_rows = QVBoxLayout(self.details_content)
        detail_rows.setContentsMargins(0, 0, 0, 0)
        detail_rows.setSpacing(4)
        self._detail_rows_layout = detail_rows
        self._detail_task: dict | None = None
        self.details_content.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        details_layout.addWidget(self.details_content, stretch=1)

        self.complete_button = QPushButton("Complete")
        self.complete_button.setIcon(get_icon("complete"))
        self.complete_button.clicked.connect(self._on_complete)
        details_layout.addWidget(self.complete_button)

        self.edit_button = QPushButton("Edit")
        self.edit_button.setIcon(get_icon("edit"))
        self.edit_button.clicked.connect(self._on_edit)
        details_layout.addWidget(self.edit_button)

        self.remove_button = QPushButton("Remove")
        self.remove_button.setIcon(get_icon("remove_task"))
        self.remove_button.clicked.connect(self._on_remove)
        details_layout.addWidget(self.remove_button)

        self.details_bar.setVisible(False)
        self.details_bar.setContentsMargins(0, 6, 0, 6)
        self.details_bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        root.addWidget(self.details_bar)

        # Gap above the bottom composer.
        root.addSpacing(12)

        # Bottom action bar: styled with the rest of the app via theme.py.
        self.bottom_bar = QFrame()
        self.bottom_bar.setObjectName("taskComposer")
        self.bottom_bar.setFrameShape(QFrame.NoFrame)
        bar_vbox = QVBoxLayout(self.bottom_bar)
        bar_vbox.setContentsMargins(10, 8, 10, 8)
        bar_vbox.setSpacing(6)

        bar_layout = QHBoxLayout()
        bar_layout.setSpacing(10)
        self.bar_layout = bar_layout

        self.refresh_button = QPushButton()
        self.refresh_button.setIcon(get_icon("refresh"))
        self.refresh_button.setText("Refresh")
        self.refresh_button.clicked.connect(self._refresh_list)
        bar_layout.addWidget(self.refresh_button)

        self.bar_hint = QLabel("C complete · R remove · E edit")
        self.bar_hint.setObjectName("barHint")
        self.bar_hint.setToolTip("Keyboard shortcuts for the selected task")
        # Let the hint shrink with the window instead of pinning the bar wide.
        self.bar_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        bar_layout.addWidget(self.bar_hint)

        bar_layout.addSpacing(10)

        # Add-task controls inside the same bar; Enter submits the title.
        bar_layout.addWidget(QLabel("Add:"))
        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText("Task title… (Enter to add)")
        self.title_input.setToolTip("Type a title and press Enter to add the task")
        self.title_input.returnPressed.connect(self._on_add)
        self.title_input.setMinimumWidth(120)
        bar_layout.addWidget(self.title_input, stretch=1)

        self.notes_toggle_button = QPushButton("Description")
        self.notes_toggle_button.setCheckable(True)
        self.notes_toggle_button.setToolTip(
            "Add an optional description (embedded with the title for goal matching)"
        )
        bar_layout.addWidget(self.notes_toggle_button)

        self.weight_combo = _make_weight_combo("medium")
        self.weight_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.weight_combo.setMinimumWidth(92)
        self.weight_combo.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.weight_combo.setToolTip("Cognitive weight (light / medium / heavy)")

        self.goal_combo = _ArrowComboBox()
        self.goal_combo.setMinimumWidth(140)
        self.goal_combo.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.goal_combo.setToolTip(
            "Auto-match (default): match against goals · pick a goal to link manually · "
            "No goal: leave unlinked"
        )
        self._refresh_goal_combo()

        self.deadline_check, self.deadline_edit, self.deadline_time_check = (
            _make_composer_deadline()
        )
        self.deadline_edit.setMinimumWidth(126)
        self.deadline_edit.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        self._bar_option_widgets = [
            self.weight_combo,
            self.goal_combo,
            self.deadline_check,
            self.deadline_edit,
            self.deadline_time_check,
        ]
        bar_vbox.addLayout(bar_layout)
        self.bar_options_layout = QHBoxLayout()
        self.bar_options_layout.setContentsMargins(0, 0, 0, 0)
        self.bar_options_layout.setSpacing(10)
        self.bar_options_layout.addStretch(1)
        bar_vbox.addLayout(self.bar_options_layout)
        self._bar_compact = None
        self._set_bar_compact(False)

        self.description_input = QLineEdit()
        self.description_input.setPlaceholderText(
            "Optional description (embedded with title for better goal matching)…"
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

    def _refresh_goal_combo(self) -> None:
        """Populate the composer goal selector, keeping the current choice."""
        previous = (
            self.goal_combo.currentData()
            if hasattr(self, "goal_combo") and self.goal_combo.count()
            else "__auto__"
        )
        self._populate_goal_combo(
            self.goal_combo, previous, include_auto=True
        )

    def _set_bar_compact(self, compact: bool) -> None:
        """Move the option controls to a second row when the bar is narrow."""
        if self._bar_compact == compact:
            return
        self._bar_compact = compact
        if compact:
            for widget in self._bar_option_widgets:
                self.bar_options_layout.insertWidget(
                    self.bar_options_layout.count() - 1, widget
                )
                widget.setVisible(True)
        else:
            insert_at = self.bar_layout.indexOf(self.notes_toggle_button)
            for widget in self._bar_option_widgets:
                self.bar_layout.insertWidget(insert_at, widget)
                insert_at += 1
                widget.setVisible(True)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        """Allow the embedded pane to shrink so compact mode can kick in.

        In non-compact mode the composer bar asks for ~910px and the axis
        frame for ~690px. If that floor were honoured, the parent could never
        resize the pane below it, so ``resizeEvent`` would never reach the
        compact breakpoints. Cap the width floor to the main window's minimum
        workspace instead; the vertical floor is still reported normally.
        """
        hint = super().minimumSizeHint()
        return QSize(min(hint.width(), 420), hint.height())

    def _set_matrix_compact(self, compact: bool) -> None:
        """Give the quadrant grid more room when the Tasks pane is narrow."""
        if not hasattr(self, "matrix") or self._matrix_compact == bool(compact):
            return
        self._matrix_compact = bool(compact)
        axis_width = 84 if compact else 112
        self.axis_corner.setFixedWidth(axis_width)
        self.y_axis_rail.setFixedWidth(axis_width)
        self.x_axis_header.set_compact(compact)
        self.matrix_subtitle_label.setVisible(not compact)
        self.weight_balance_label.setVisible(not compact)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "bottom_bar"):
            self._set_bar_compact(self.bottom_bar.width() < 940)
            self._set_matrix_compact(self.width() < 760)

    def showEvent(self, event):
        super().showEvent(event)
        self._set_bar_compact(self.bottom_bar.width() < 940)
        self._set_matrix_compact(self.width() < 760)
        self._refresh_goal_combo()
        self._sync_low_energy_button()
        # If a palette switch happened while this page was hidden (or a refresh
        # failed part-way), re-apply its local styles before anything paints.
        if self._applied_theme_generation != theme_generation():
            self.refresh_theme()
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
        self.low_energy_button.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid "
            f"{tokens.get('sys_color_border', '#333333')}; "
            f"color: {tokens.get('sys_color_text_secondary', '#aaaaaa')}; "
            "padding: 2px 8px; font-size: 11px; }"
            f"QPushButton:checked {{ border-color: {tokens.get('sys_color_primary', '#ffd700')};"
            f" color: {tokens.get('sys_color_primary', '#ffd700')}; }}"
        )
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
        if self._detail_task is not None:
            self._render_task_details(self._detail_task, tokens)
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
        self._refresh_next_up_styles(tokens)
        self._applied_theme_generation = theme_generation()

    def _sync_context_badge(
        self, context_name: str, w_i: float = 0.6, w_u: float = 0.4
    ) -> None:
        tokens = get_current_theme_tokens()
        key = str(context_name or "growth").lower()
        color = _context_accent(key, tokens)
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
            "padding: 2px 4px; font-weight: bold; font-size: 11px; color: "
            f"{tokens.get('sys_color_text_main', '#e2e8f0')};"
        )
        self.x_axis_header.set_weights(w_i, w_u, key)
        self.y_axis_rail.set_weights(w_i, w_u, key)
        border = tokens.get("sys_color_border", "#262626")
        self.weight_balance_label.setText(f"Goals {imp_pct}%  ·  Urgency {urg_pct}%")
        self.weight_balance_label.setStyleSheet(
            f"font-size: 10px; font-weight: bold;"
            f" color: {tokens.get('sys_color_text_secondary', '#94a3b8')};"
            " background-color: transparent;"
            f" border: 1px solid {border};"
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
        self._last_ranking_context = (
            str(result.get("context", "growth")),
            float(result.get("importance_weight", 0.6)),
            float(result.get("urgency_weight", 0.4)),
        )
        self._sync_context_badge(*self._last_ranking_context)
        self._sync_low_energy_button()
        self._refresh_goal_combo()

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
                task.get("category"),
                task.get("stalled_boost_applied"),
                task.get("fits_now"),
                task.get("imminent"),
                task.get("alignment"),
                task.get("goal_impact"),
                task.get("goal_state"),
                task.get("fit_factor"),
                task.get("importance"),
                task.get("urgency"),
                task.get("priority"),
                task.get("do_now_score"),
                # The row tooltip is the full breakdown, which low-energy and
                # goal changes can rewrite without reordering anything.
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
        for idx, task in enumerate(top, start=1):
            q_key = str(task.get("quadrant") or "")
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
            btn.setProperty("quadrantKey", q_key)
            self._style_next_up_button(btn, q_key, tokens)
            tid = task.get("id") or title
            btn.clicked.connect(
                lambda _checked=False, k=tid: self.matrix.set_selected_key(k)
            )
            self.next_up_layout.insertWidget(self.next_up_layout.count() - 1, btn)
            self._next_up_buttons.append(btn)
        self.next_up_bar.setVisible(True)

    @staticmethod
    def _style_next_up_button(btn: QPushButton, q_key: str, tokens: dict) -> None:
        """Apply theme/quadrant accents to one NEXT UP pill.

        Called both when the pill is built and from ``refresh_theme`` — the
        inline colour must follow a live Light/Dark switch or the label keeps
        the previous mode's text colour and disappears on the new fill.
        """
        dark = _is_dark_theme(tokens)
        fg = tokens.get("sys_color_text_main", "#e2e8f0")
        q_accent = _quadrant_accent(q_key, tokens)
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {_rgba(q_accent, 0.05 if dark else 0.03)};"
            f" border: 1px solid {_rgba(q_accent, 0.24 if dark else 0.20)};"
            f" color: {fg}; border-radius: 5px; padding: 3px 9px; font-size: 11px; }}"
            f"QPushButton:hover {{ background-color: {_rgba(q_accent, 0.12 if dark else 0.09)};"
            f" border-color: {_rgba(q_accent, 0.55)}; }}"
        )

    def _refresh_next_up_styles(self, tokens: dict) -> None:
        for btn in self._next_up_buttons:
            q_key = str(btn.property("quadrantKey") or "")
            self._style_next_up_button(btn, q_key, tokens)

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
        item.setData(_DEADLINE_ROLE, task.get("deadline"))
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        item.setToolTip(self._task_breakdown(task))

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
        item.setData(_DEADLINE_ROLE, task.get("deadline"))
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        item.setToolTip(self._task_breakdown(task))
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

    def _current_task_dict(self) -> dict | None:
        if self.view_stack.currentWidget() is self.axis_frame:
            item = self.matrix.current_item()
        else:
            item = self.tasks_list_widget.currentItem()
        if item is None or item.data(_ROW_KIND_ROLE) != "task":
            return None
        return self._text_to_task.get(item.data(Qt.UserRole))

    def _task_breakdown(self, task: dict) -> str:
        """Row/inspector breakdown: goal, plain reason, metrics and inputs."""
        goal_name = str(task.get("goal_name") or "").strip()
        lines = [f"Goal: {goal_name}" if goal_name else "Goal: none linked"]
        lines.append(_why_here_reason(task))
        importance = float(task.get("importance") or 0.0)
        urgency = float(task.get("urgency") or 0.0)
        do_now = float(task.get("do_now_score") or 0.0)
        lines.append(f"I {importance:.2f} · U {urgency:.2f} · DN {do_now:.2f}")
        reason = str(task.get("reason") or "").strip()
        if reason:
            lines.append(reason)
        return "\n".join(lines)

    def _render_task_details(self, task: dict | None, tokens: dict | None = None) -> None:
        """Render only the goal and the simple 'why this quadrant' reason."""
        self._detail_task = task
        layout = self._detail_rows_layout
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not task:
            return
        tokens = tokens or get_current_theme_tokens()

        def plain(text: str, *, bold: bool = False, muted: bool = False) -> QLabel:
            label = QLabel(text)
            label.setTextFormat(Qt.PlainText)
            color = tokens.get(
                "sys_color_text_muted" if muted else "sys_color_text_main",
                "#94a3b8" if muted else "#e2e8f0",
            )
            weight = " font-weight: 600;" if bold else ""
            label.setStyleSheet(f"color: {color}; font-size: 11px;{weight}")
            return label

        def chip(text: str, tone: str = "primary") -> QLabel:
            label = QLabel(text)
            label.setTextFormat(Qt.PlainText)
            label.setStyleSheet(_detail_chip_style(tokens, tone))
            label.setSizePolicy(
                QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
            )
            return label

        def add_row(widgets: list[QWidget]) -> None:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(6)
            for widget in widgets:
                row_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
            row_layout.addStretch(1)
            layout.addWidget(row)

        # Row 1: which goal this task belongs to.
        goal_name = str(task.get("goal_name") or "").strip()
        if goal_name:
            short_goal = (
                goal_name if len(goal_name) <= 60
                else goal_name[:57].rstrip() + "…"
            )
            goal_label = plain(short_goal, bold=True)
            goal_label.setToolTip(goal_name)
            add_row([chip("Goal"), goal_label])
        else:
            add_row([chip("Goal", "muted"), plain("No goal linked")])

        # Row 2: simple reason it sits in this quadrant.
        why = _why_here_reason(task)
        quad = str(task.get("quadrant") or "")
        q_label = _QUADRANT_CONFIG.get(quad, {}).get("short", quad or "LIST")
        explanation = why.split(": ", 1)[1] if ": " in why else why
        add_row([chip(q_label), plain(explanation)])

    def _update_selected_inspector(self) -> None:
        task = self._current_task_dict()
        if task is None:
            self.details_bar.setVisible(False)
            if self._pending_suggestion is None:
                self.suggestion_bar.setVisible(False)
            return

        breakdown = self._task_breakdown(task)
        self.details_label.setText(breakdown)
        self.details_label.setToolTip(breakdown)
        self._render_task_details(task)
        self.details_content.setToolTip(breakdown)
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
        combo: QComboBox,
        selected_goal_id: str | None = None,
        goals=None,
        *,
        include_auto: bool = False,
    ) -> None:
        goal_list = list(goals) if goals is not None else load_goals()
        combo.clear()
        if include_auto:
            combo.addItem("Auto-match (default)", "__auto__")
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

        def _do_rematch() -> None:
            from goal_engine import MatchOutcome, Task as GoalTask, match_task_to_goal, task_text
            from system_sl.core.vector_converter import make_embedder

            probe_title = title_edit.text().strip()
            if not probe_title:
                goal_meta_label.setText("Enter a title before re-matching.")
                return
            try:
                embed_fn = self._embedder or make_embedder()
                probe = GoalTask(
                    id="probe",
                    title=probe_title,
                    description=desc_edit.text().strip(),
                    created_at=date.today(),
                )
                vec = [float(x) for x in embed_fn(task_text(probe))]
                m = match_task_to_goal(vec, goals_list, load_goal_settings())
            except Exception as exc:
                goal_meta_label.setText(f"Re-match failed: {exc}")
                return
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
        deadline = _composer_deadline_value(
            self.deadline_check, self.deadline_edit, self.deadline_time_check
        )
        if deadline is not None:
            if self.deadline_time_check.isChecked():
                if self.deadline_edit.dateTime().toPython() < datetime.now().replace(
                    second=0, microsecond=0
                ):
                    self._set_status(tr("Deadline cannot be in the past."))
                    return
            elif self.deadline_edit.date() < QDate.currentDate():
                self._set_status(tr("Deadline cannot be in the past."))
                return

        goal_choice = self.goal_combo.currentData()
        manual_goal = goal_choice != "__auto__"
        match_goals = None
        chosen_goal = None
        if manual_goal:
            all_goals = load_goals()
            chosen_goal = next(
                (g for g in all_goals if g.id == goal_choice), None
            ) if goal_choice else None
            match_goals = [chosen_goal] if chosen_goal is not None else []

        try:
            saved, match = create_task_with_goal_match(
                title,
                weight,
                deadline=deadline,
                task_type=DEFAULT_CATEGORY,
                description=description,
                embedder=self._embedder,
                goals=match_goals,
            )
            if manual_goal:
                # set_task_goal records goal_source="manual" (or no goal).
                set_task_goal(saved["id"], goal_choice)
        except ValueError as e:
            self._set_status(str(e))
            return
        except OSError as e:
            self._report_write_failure(get_tasks_file_path("tasks.json"), e)
            return
        except RuntimeError as e:
            self._set_status(f"Embedding model unavailable: {e}")
            return

        self.title_input.clear()
        self.description_input.clear()
        self.notes_toggle_button.setChecked(False)
        self.deadline_check.setChecked(False)
        self.deadline_time_check.setChecked(False)
        initial = QDateTime.currentDateTime()
        initial.setTime(QTime(23, 59))
        self.deadline_edit.setDateTime(initial)
        _select_combo_value(self.weight_combo, "medium")
        _select_combo_value(self.goal_combo, "__auto__")

        goals_by_id = {g.id: g for g in load_goals()}
        from goal_engine import MatchOutcome

        if manual_goal:
            self._pending_suggestion = None
            self.suggestion_bar.setVisible(False)
            if chosen_goal is not None:
                self._set_status(
                    f"Added '{saved['title']}' (linked to goal: {chosen_goal.text})"
                )
            else:
                self._set_status(f"Added '{saved['title']}' (no goal)")
        elif match.outcome is MatchOutcome.AUTO and match.goal_id in goals_by_id:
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
        self.tasks_changed.emit()

    def _show_task_context_menu(self, pos, source_list: QListWidget) -> None:
        """Right-click menu for task rows (replaces the old inline G button)."""
        item = source_list.itemAt(pos)
        if item is None or item.data(_ROW_KIND_ROLE) != "task":
            return
        title = str(item.data(Qt.DisplayRole) or "").strip()
        if not title:
            return
        menu = QMenu(_dialog_parent(self))
        action = menu.addAction(get_icon("goals"), "Convert to goal")
        action.setToolTip("Create an atomic goal from this task's title")
        action.triggered.connect(lambda: self._on_convert_to_goal_title(title))
        menu.exec(source_list.viewport().mapToGlobal(pos))

    def _on_convert_to_goal_title(self, title: str) -> None:
        """Turn a task title into an atomic goal."""
        title = str(title or "").strip()
        if not title:
            return
        try:
            add_goal(title, 3, embedder=self._embedder)
        except (ValueError, OSError, RuntimeError) as exc:
            self._set_status(str(exc))
            return
        self._set_status(f'Added goal: "{title}"')
        self._refresh_goal_combo()
        self._refresh_list()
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
        self.add_goal_button.setObjectName("confirmPrimary")
        self.add_goal_button.setIcon(get_icon("add", role="sys_color_on_primary"))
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
        primary = tokens.get("sys_color_primary", "#5b9bf8")
        text_secondary = tokens.get("sys_color_text_secondary", "#9ba5b4")
        self.header_label.setStyleSheet(f"font-size: 16px; font-weight: bold; color: {primary};")
        self.subtitle_label.setStyleSheet(f"font-size: 12px; color: {text_secondary};")

    def refresh_goals(self, *, today: date | None = None) -> None:
        from goal_engine import evaluate_goal, is_snoozed

        current_day = today or date.today()
        goals = load_goals()
        settings = load_goal_settings()
        all_tasks = load_all_goal_tasks(default_date=current_day)

        self.goals_table.setRowCount(len(goals))
        self.goals_table.setVisible(bool(goals))
        self.goals_empty.setVisible(not goals)
        for row, goal in enumerate(goals):
            status = evaluate_goal(goal, all_tasks, current_day, settings)
            state_label, state_color = _goal_state_display().get(
                status.state, (status.state.value.upper(), "#edf0f5")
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
                if is_snoozed(goal, current_day) and goal.snooze_until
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
        except (ValueError, OSError, RuntimeError) as exc:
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

        form.addRow("Goal:", text_edit)
        form.addRow("Impact (1–5):", impact_combo)
        form.addRow("Plan window (days):", plan_row_w)
        form.addRow("Progress window (days):", prog_row_w)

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
        try:
            updated = update_goal(
                goal_id,
                text=new_text,
                impact=new_impact,
                plan_window_days=new_plan,
                progress_window_days=new_prog,
                embedder=self._embedder,
            )
            self.status_label.setText(
                f"Updated '{updated.text}' (impact {updated.impact}/5)."
            )
            self.refresh_goals()
            self.goals_changed.emit()
        except (ValueError, OSError) as exc:
            self.status_label.setText(f"Could not update goal: {exc}")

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
        self.ok_btn.setIcon(get_icon("confirm_add", role="sys_color_on_primary"))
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
        effect.setColor(token_color(derive_tokens(tokens), "sys_color_shadow"))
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
        self.ok_btn.setIcon(get_icon("confirm_add", role="sys_color_on_primary"))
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
        effect.setColor(token_color(derive_tokens(tokens), "sys_color_shadow"))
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
            QMessageBox.warning(self, "No Goals Selected", "Select at least one goal.")
            return

        errors = []
        for row, goal in selected:
            if not 1 <= int(goal["impact"]) <= 5:
                errors.append(
                    f"Row {row + 1}: impact must be a whole number from 1 to 5."
                )
        if errors:
            QMessageBox.warning(self, "Invalid Goals", "\n".join(errors))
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
