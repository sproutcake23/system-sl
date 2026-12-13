import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import (
    QDate,
    QObject,
    QRect,
    QRegularExpression,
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
    QMessageBox,
    QInputDialog,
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

from system_sl.core.priority_engine_new import run_prioritization
from system_sl.core.tasks import (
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
from system_sl.processing.builder import default_db_path, load_user_aliases, record_user_alias
from system_sl.processing.expander import expand_title

def prompt_for_clarification(parent, title: str, db_path=None) -> str | None:
    """Ask what an ambiguous short form means; record the answer as an alias.

    Returns the recorded expansion, or None when the title needs no
    clarification or the user keeps it as is. Never raises: clarification
    is an enhancement on top of a successful add, not a gate on it.
    """
    try:
        db = Path(db_path) if db_path is not None else default_db_path()
        result = expand_title(title, load_user_aliases(db))
        if not result.needs_clarification:
            return None
        box = QMessageBox(parent)
        box.setWindowTitle("Quick clarification")
        box.setIcon(QMessageBox.Question)
        box.setText(result.question)
        option_buttons = [
            box.addButton(opt, QMessageBox.AcceptRole) for opt in result.options[:3]
        ]
        custom_button = box.addButton("Type something else...", QMessageBox.ActionRole)
        keep_button = box.addButton("Keep as is", QMessageBox.RejectRole)
        box.setDefaultButton(keep_button)
        box.exec()
        clicked = box.clickedButton()
        if clicked is keep_button or clicked is None:
            return None
        if clicked is custom_button:
            typed, ok = QInputDialog.getText(
                parent, "What does it mean?", result.question
            )
            if not ok or not typed.strip():
                return None
            expansion = typed.strip()
        else:
            expansion = result.options[option_buttons.index(clicked)]
            if result.abbreviation.lower() == "cv" and expansion.lower().startswith("resume"):
                expansion = "curriculum vitae resume"
        record_user_alias(db, result.abbreviation, expansion)
        return expansion
    except Exception:
        log.warning("Title clarification prompt failed", exc_info=True)
        return None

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
        arrow_color = tokens.get("sys_color_button_text", "#67e8ff")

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
    """Minimal task row: plain rank number in a fixed-width column + title."""

    def __init__(self, parent=None, rank_chip_width: int = 0):
        super().__init__(parent)
        self._rank_chip_width = rank_chip_width

    def set_rank_chip_width(self, width: int) -> None:
        self._rank_chip_width = width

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
        rank = index.data(_RANK_ROLE)

        tokens = get_current_theme_tokens()
        primary_color = tokens.get("sys_color_primary", "#ffd700")
        text_color = tokens.get("sys_color_text_main", "#cccccc")

        painter.save()

        # Rank column: plain theme-colored number, no chip background. The
        # fixed width keeps titles aligned; left alignment keeps 1 and 11 in
        # the same column across every quadrant.
        if rank is not None:
            chip_font = QFont(opt.font)
            chip_font.setPointSizeF(max(7.0, opt.font.pointSizeF() - 1.0))
            chip_font.setBold(True)
            painter.setFont(chip_font)
            chip_w = self._rank_chip_width
            chip_rect = QRect(rect.left(), rect.top(), chip_w, rect.height())
            painter.setPen(QColor(primary_color))
            painter.drawText(
                chip_rect,
                Qt.AlignVCenter | Qt.AlignLeft,
                str(rank),
            )
            title_x = rect.left() + chip_w + 6
        else:
            title_x = rect.left()

        # Title.
        title_font = QFont(opt.font)
        painter.setFont(title_font)
        if selected:
            painter.setPen(QColor(primary_color))
        else:
            painter.setPen(QColor(text_color))
        title_rect = QRect(title_x, rect.top(), rect.right() - title_x, rect.height())
        painter.drawText(title_rect, Qt.AlignVCenter | Qt.AlignLeft, title)

        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.data(_ROW_KIND_ROLE) == "task":
            metrics = QFontMetrics(option.font)
            size.setHeight(max(size.height(), metrics.height() + 6))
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


# Quadrant → display config for the Eisenhower matrix.
# Grid lines follow the app theme (sys_color_primary).
_QUADRANT_CONFIG = {
    "Q1": {"title": "DO NOW", "icon": "quadrant_q1"},
    "Q2": {"title": "SCHEDULE", "icon": "quadrant_q2"},
    "Q3": {"title": "DEFER", "icon": "quadrant_q3"},
    "Q4": {"title": "CONSIDER DROPPING", "icon": "quadrant_q4"},
}

_QUADRANT_ORDER = ("Q1", "Q2", "Q3", "Q4")


class _QuadrantPanel(QFrame):
    """A single quadrant panel in the Eisenhower matrix.

    Black panel with theme-colored title text. Grid borders are painted
    by the parent container using the app's primary color.
    """

    def __init__(self, quadrant_key: str, parent=None, rank_chip_width: int = 0):
        super().__init__(parent)
        self.quadrant_key = quadrant_key
        cfg = _QUADRANT_CONFIG[quadrant_key]

        self.setObjectName(f"quadrantPanel{quadrant_key}")
        self.setFrameShape(QFrame.NoFrame)

        tokens = get_current_theme_tokens()
        title_color = tokens.get("sys_color_primary", "#ffd700")
        selected_color = tokens.get("sys_color_primary", "#ffd700")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(4)

        # Header: quadrant title in theme color only (no count badge).
        title_lbl = QLabel(cfg["title"])
        title_lbl.setStyleSheet(
            f"font-weight: bold; font-size: 11px; letter-spacing: 1px; color: {title_color};"
        )
        self.title_label = title_lbl
        layout.addWidget(title_lbl)

        # Task list inside the panel.
        self.list = QListWidget()
        self.list.setItemDelegate(_TaskRowDelegate(self.list, rank_chip_width))
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setFrameShape(QFrame.NoFrame)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: transparent; border: none; padding: 2px 4px; }"
            f"QListWidget::item:selected {{ background: #2a2a2a; color: {selected_color}; }}"
        )
        layout.addWidget(self.list)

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
        """Recolour the panel header after a palette change."""
        tokens = tokens or get_current_theme_tokens()
        primary = tokens.get("sys_color_primary", "#ffd700")
        self.title_label.setStyleSheet(
            f"font-weight: bold; font-size: 11px; letter-spacing: 1px; color: {primary};"
        )
        self.list.viewport().update()


class _MatrixContainer(QWidget):
    """Lays out quadrant panels adaptively based on which quadrants have tasks.

    Draws a graph-like Eisenhower matrix: black background, yellow cross
    lines dividing the four quadrants, axis labels on the edges.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._panels: dict[str, _QuadrantPanel] = {}
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        self.refresh_theme()

        for q in _QUADRANT_ORDER:
            panel = _QuadrantPanel(q, self)
            self._panels[q] = panel

    def refresh_theme(self, tokens: dict | None = None) -> None:
        """Follow the app palette instead of a hardcoded black background."""
        tokens = tokens or get_current_theme_tokens()
        background = tokens.get("sys_color_background", "#0a0a0a")
        self.setStyleSheet(f"QWidget {{ background-color: {background}; }}")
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

        # Apply quadrant panel borders for graph-like cross lines using theme color.
        tokens = get_current_theme_tokens()
        grid_color = tokens.get("sys_color_primary", "#ffd700")

        # Scope each rule to the panel's object name: a bare ``QFrame`` selector
        # would also match the QListWidget inside every panel (QListWidget is a
        # QFrame), drawing stray in-quadrant lines instead of just the cross.
        def _border_rule(quadrant: str, declarations: str) -> str:
            return f"QFrame#quadrantPanel{quadrant} {{ {declarations} }}"

        if n == 4:
            # Q1: bottom + right border; Q2: bottom border; Q3: right border; Q4: none
            self._panels["Q1"].setStyleSheet(
                _border_rule(
                    "Q1",
                    f"border-bottom: 1px solid {grid_color};"
                    f" border-right: 1px solid {grid_color};",
                )
            )
            self._panels["Q2"].setStyleSheet(
                _border_rule("Q2", f"border-bottom: 1px solid {grid_color};")
            )
            self._panels["Q3"].setStyleSheet(
                _border_rule("Q3", f"border-right: 1px solid {grid_color};")
            )
            self._panels["Q4"].setStyleSheet(_border_rule("Q4", "border: none;"))
        else:
            for q, panel in self._panels.items():
                panel.setStyleSheet(_border_rule(q, "border: none;"))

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


class TasksWindow(QWidget):
    """Priority-ranked task window powered by ``goal_engine`` and ``priority_engine``."""

    def __init__(self, *, embedder=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Tasks")
        # A standalone window keeps its comfortable size; an embedded tab must
        # not force the whole main window to be ~860px wide.
        if parent is None:
            self.setMinimumSize(QSize(860, 480))
        self._embedder = embedder
        self._active_quadrants: list[str] = []
        self._matrix_style = "side_by_side"

        self._order = []
        self._text_to_task = {}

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

        # Minimal header: context badge + Low-Energy toggle only (no title).
        header_row = QHBoxLayout()
        header_row.setContentsMargins(8, 4, 8, 4)

        self.context_badge = QLabel()
        self.context_badge.setObjectName("contextBadge")
        header_row.addWidget(self.context_badge)

        header_row.addStretch(1)

        self.low_energy_button = QPushButton()
        self.low_energy_button.setIcon(get_icon("energy"))
        self.low_energy_button.setCheckable(True)
        self.low_energy_button.setCursor(Qt.PointingHandCursor)
        self.low_energy_button.clicked.connect(self._on_toggle_low_energy)
        self.low_energy_button.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid #333333; "
            "color: #aaaaaa; padding: 2px 8px; font-size: 11px; }"
            "QPushButton:checked { border-color: #ffd700; color: #ffd700; }"
        )
        header_row.addWidget(self.low_energy_button)
        root.addLayout(header_row)

        # Eisenhower matrix view (ranked tasks) + fallback list view (unranked)
        self.view_stack = QStackedWidget()

        # Matrix: adaptive quadrant panels
        self.matrix = _MatrixContainer(self)
        self.view_stack.addWidget(self.matrix)

        # Fallback list: sequential unranked tasks
        self.tasks_list_widget = QListWidget()
        self.tasks_list_widget.setItemDelegate(_TaskRowDelegate(self.tasks_list_widget))
        self.tasks_list_widget.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tasks_list_widget.hide()
        self.view_stack.addWidget(self.tasks_list_widget)

        root.addWidget(self.view_stack, stretch=1)

        # Bottom action bar: styled with the rest of the app via theme.py.
        self.bottom_bar = QFrame()
        self.bottom_bar.setObjectName("bottomBar")
        self.bottom_bar.setFrameShape(QFrame.NoFrame)
        bar_layout = QHBoxLayout(self.bottom_bar)
        bar_layout.setContentsMargins(10, 8, 10, 8)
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

        self.weight_combo = _make_weight_combo("medium")
        bar_layout.addWidget(self.weight_combo)

        self.deadline_check, self.deadline_edit = _make_optional_deadline()
        self.deadline_edit.setToolTip(
            "Tick Deadline and pick a date (defaults to today); leave unticked for no deadline"
        )
        bar_layout.addWidget(self.deadline_check)
        bar_layout.addWidget(self.deadline_edit)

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
        self.low_energy_button.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid "
            f"{tokens.get('sys_color_border', '#333333')}; "
            f"color: {tokens.get('sys_color_text_secondary', '#aaaaaa')}; "
            "padding: 2px 8px; font-size: 11px; }"
            f"QPushButton:checked {{ border-color: {tokens.get('sys_color_primary', '#ffd700')};"
            f" color: {tokens.get('sys_color_primary', '#ffd700')}; }}"
        )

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
        # Subtle badge: icon + coloured bold text, no button-like background.
        icon = get_icon(_CONTEXT_ICONS.get(key, "info"), color=color, size=12)
        self.context_badge.setPixmap(icon.pixmap(QSize(12, 12)))
        self.context_badge.setStyleSheet(
            f"padding: 2px 6px; font-weight: bold; font-size: 11px; color: {color};"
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
            self.view_stack.setCurrentWidget(self.matrix)
            signature = self._ranking_render_signature(result, counts)
            if signature != self._render_signature:
                self._render_matrix(self._order, counts)
                self._render_signature = signature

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

        # Compute a fixed rank-column width using the same smaller bold font
        # the delegate paints with, so 1 and 11 start in the same column.
        max_rank = 0
        for task in tasks:
            r = task.get("rank")
            if isinstance(r, int) and r > max_rank:
                max_rank = r
        chip_width = 0
        if max_rank > 0:
            rank_font = QFont(self.font())
            rank_font.setPointSizeF(max(7.0, rank_font.pointSizeF() - 1.0))
            rank_font.setBold(True)
            fm = QFontMetrics(rank_font)
            chip_width = fm.horizontalAdvance(str(max_rank)) + 10
        for panel in self.matrix.panels().values():
            panel.set_rank_chip_width(chip_width)

        for task in tasks:
            self._add_task_to_matrix(task)

    def _render_list(self, tasks: list[dict]) -> None:
        """Render unranked tasks sequentially in the fallback list."""
        self.tasks_list_widget.clear()
        self._text_to_task = {}
        for task in tasks:
            self._add_task_to_list(task)

    def _add_task_to_matrix(self, task: dict) -> None:
        title = str(task.get("title") or "untitled")
        quad = str(task.get("quadrant") or "")

        item = QListWidgetItem(title)
        key = task.get("id") or title
        item.setData(Qt.UserRole, key)
        item.setData(_ROW_KIND_ROLE, "task")
        item.setData(_RANK_ROLE, task.get("rank"))
        item.setData(_QUADRANT_ROLE, quad or None)
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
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
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        tooltip = str(task.get("reason") or "")
        if tooltip:
            item.setToolTip(tooltip)
        self.tasks_list_widget.addItem(item)
        self._text_to_task[key] = task

    def _selected(self):
        if self.view_stack.currentWidget() is self.matrix:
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

        dialog = QDialog(_dialog_parent(self))
        dialog.setWindowTitle(tr("Edit Task"))
        dialog.setModal(True)
        form = QFormLayout(dialog)

        title_edit = QLineEdit(title)
        form.addRow(tr("Title:"), title_edit)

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
            prompt_for_clarification(self, new_title)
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
        picked_date = _deadline_edit_value(self.deadline_check, self.deadline_edit)
        if picked_date is None:
            deadline = None
        elif picked_date < QDate.currentDate():
            self._set_status(tr("Deadline cannot be in the past."))
            return
        else:
            deadline = picked_date.toString("yyyy-MM-dd")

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
        except RuntimeError as e:
            self._set_status(f"Embedding model unavailable: {e}")
            return

        self.title_input.clear()
        self.deadline_check.setChecked(False)
        self.deadline_edit.setDate(QDate.currentDate())
        _select_combo_value(self.weight_combo, "medium")

        goals_by_id = {g.id: g for g in load_goals()}
        from goal_engine import MatchOutcome

        if match.outcome is MatchOutcome.AUTO and match.goal_id in goals_by_id:
            goal = goals_by_id[match.goal_id]
            self._set_status(
                f"Added '{saved['title']}' (auto-linked to goal: {goal.text})"
            )
        elif match.outcome is MatchOutcome.SUGGEST and match.goal_id in goals_by_id:
            goal = goals_by_id[match.goal_id]
            self._set_status(f"Added '{saved['title']}' (suggested goal: {goal.text})")
        else:
            self._set_status(f"Added '{saved['title']}'")

        prompt_for_clarification(self, title)
        self._refresh_list()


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
        from goal_engine import evaluate_goal, is_snoozed

        current_day = today or date.today()
        goals = load_goals()
        settings = load_goal_settings()
        all_tasks = load_all_goal_tasks(default_date=current_day)

        self.goals_table.setRowCount(len(goals))
        for row, goal in enumerate(goals):
            status = evaluate_goal(goal, all_tasks, current_day, settings)
            state_label, state_color = _goal_state_display().get(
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
        except (ValueError, OSError, RuntimeError) as exc:
            self.status_label.setText(f"Could not add goal: {exc}")
            return
        self.goal_input.clear()
        _select_combo_value(self.impact_combo, 3)
        self.status_label.setText(
            f"Added goal '{created.text}' (impact {created.impact}/5)."
        )
        prompt_for_clarification(self, text)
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
            prompt_for_clarification(self, new_text)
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

            state_label, state_color = _goal_state_display().get(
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
                # Basic format validation: date, or datetime with a time.
                if not QRegularExpression(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$").match(deadline).hasMatch():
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

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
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
        tint = QColor(tokens.get("sys_color_alert", "#ff6b8a"))
        tint.setAlpha(70)
        return tint

    def _style_header(self, tokens: dict) -> None:
        self._header.setStyleSheet(
            "font-weight: bold; font-size: 13px; "
            f"color: {tokens.get('sys_color_text_main', '#d6e7ff')};"
        )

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
