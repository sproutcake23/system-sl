"""Activity window: a local day dashboard for window usage.

The raw tracker records what was focused; this window answers the question a
person actually asks: *where did the time go?* Pick a day, see the apps on a
donut, then explore a calm day band and continuous app sessions, with window
titles available inside each session.

Short pauses are stitched into a session (the window was open), while gaps at
or above the configured break threshold are shown as away time. Everything is
read from the local aggregation index. The window has no model integration and
the data is never offered to the chatbot.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.activity_charts import (
    DonutChart,
    SessionRibbon,
    TimelineWidget,
    app_color,
)
from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import get_current_theme_tokens
from system_sl.frontend.gui.toast import show_toast
from system_sl.services import activity_store
from system_sl.services.background_tasks import get_background_task_manager
from system_sl.utils.private_paths import activitywatch_dir
from system_sl.utils.worker_threads import new_worker_thread, run_in_background

log = logging.getLogger(__name__)

SHORT_VISIT_SECONDS = 60


def _format_day(day: date) -> str:
    return day.strftime("%A, %d %B %Y")


def _label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    label = QLabel(text)
    if name:
        label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


def _dot_icon(color: QColor) -> QIcon:
    pixmap = QPixmap(12, 12)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawEllipse(2, 2, 8, 8)
    painter.end()
    return QIcon(pixmap)


def _read_break_minutes() -> int:
    try:
        from system_sl.services import aw_daemon

        return aw_daemon.configured_break_minutes()
    except Exception:
        log.debug("could not read the break threshold", exc_info=True)
        return activity_store.FALLBACK_BREAK_MINUTES


class _SyncWorker(QObject):
    """Fetch a day of events off the GUI thread and rebuild the index."""

    finished = Signal(bool, str)

    def __init__(self, days: list[date], *, force: bool) -> None:
        super().__init__()
        self.days = days
        self.force = force

    def run(self) -> None:
        try:
            activity_store.sync_days(self.days, force=self.force)
        except activity_store.ActivityUnavailable as exc:
            self.finished.emit(False, str(exc))
        except Exception:
            log.debug("activity sync failed", exc_info=True)
            self.finished.emit(False, "Could not update activity data.")
        else:
            self.finished.emit(True, "")


class ActivityWindow(QWidget):
    """The Activity page: a local dashboard, not a model feature."""

    settings_requested = Signal()
    tracking_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("activityRoot")
        self.setWindowTitle("Activity")
        self.setMinimumSize(960, 640)
        self.resize(1120, 780)

        self._tokens = get_current_theme_tokens()
        self._dark = (
            QColor(str(self._tokens.get("sys_color_background") or "#0c0e12")).lightness()
            < 128
        )
        self._day = date.today()
        self._selected_app: str | None = None
        self._selected_title: str | None = None
        self._summary: dict = {
            "day": self._day.isoformat(),
            "total_seconds": 0,
            "active_seconds": 0,
            "apps": [],
            "break_seconds": 0,
            "breaks": [],
            "focus_blocks": 0,
            "longest_focus_seconds": 0,
            "first_activity_utc": None,
            "last_activity_utc": None,
        }
        self._timeline: dict = self._empty_timeline()
        self._detail: dict | None = None
        self._title_widgets: dict[str, QWidget] = {}
        self._title_rows: dict[str, QWidget] = {}
        self._show_titles = False
        self._sync_thread = None
        self._shutting_down = False
        self._last_error = ""
        # Environment probes (session support, daemon liveness, settings
        # files) are cheap-looking but some shell out to loginctl/systemctl
        # and read the tracker's PID. They only change on user action and do
        # not need to run on every 60 s refresh, so they are cached briefly.
        self._probe_cache: dict[str, tuple[float, object]] = {}
        self._break_minutes = _read_break_minutes()

        self._build_ui()
        self._apply_styles()

        self._timer = QTimer(self)
        self._timer.setInterval(60_000)
        self._timer.timeout.connect(self.refresh)

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _empty_timeline(self) -> dict:
        start, end = activity_store.day_bounds(self._day)
        return {
            "day": self._day.isoformat(),
            "start_utc": None,
            "end_utc": None,
            "day_start_utc": start,
            "day_end_utc": end,
            "lanes": [],
            "breaks": [],
        }

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(9)

        heading_row = QHBoxLayout()
        heading_row.setSpacing(8)
        title_block = QVBoxLayout()
        title_block.setSpacing(2)
        title_block.addWidget(_label("ACTIVITY", "activityHeading"))
        title_block.addWidget(
            _label(
                "Where the day went, kept on this machine.",
                "activitySub",
            )
        )
        heading_row.addLayout(title_block)
        heading_row.addStretch(1)
        heading_row.addWidget(
            _label("Local only · never sent to a model", "activityPrivacy")
        )
        root.addLayout(heading_row)

        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.previous_button = QPushButton()
        self.previous_button.setIcon(get_icon("previous"))
        self.previous_button.setToolTip("Previous day")
        self.previous_button.clicked.connect(lambda: self._shift_day(-1))
        controls.addWidget(self.previous_button)

        self.date_label = _label("", "activityDate")
        controls.addWidget(self.date_label)

        self.next_button = QPushButton()
        self.next_button.setIcon(get_icon("next"))
        self.next_button.setToolTip("Next day")
        self.next_button.clicked.connect(lambda: self._shift_day(1))
        controls.addWidget(self.next_button)

        self.today_button = QPushButton("Today")
        self.today_button.clicked.connect(lambda: self._set_day(date.today()))
        controls.addWidget(self.today_button)

        controls.addStretch(1)

        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setIcon(get_icon("refresh"))
        self.refresh_button.clicked.connect(lambda: self._start_sync(force=True))
        controls.addWidget(self.refresh_button)

        self.delete_button = QPushButton("Delete")
        self.delete_button.setIcon(get_icon("trash"))
        self.delete_button.setToolTip("Delete all recorded activity data")
        self.delete_button.clicked.connect(self._delete_history)
        controls.addWidget(self.delete_button)
        root.addLayout(controls)

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(6)
        self.focus_label = _label("Focus —", "activityKpiFocus")
        self.active_label = _label("Active —", "activityKpi")
        self.longest_label = _label("Longest —", "activityKpi")
        self.breaks_label = _label("Breaks 0", "activityKpi")
        for widget in (
            self.focus_label,
            self.active_label,
            self.longest_label,
            self.breaks_label,
        ):
            kpi_row.addWidget(widget)
        kpi_row.addStretch(1)
        self.range_label = _label("", "activityMeta")
        kpi_row.addWidget(self.range_label)
        root.addLayout(kpi_row)

        self.banner = QFrame()
        self.banner.setObjectName("activityBanner")
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(10, 7, 10, 7)
        banner_layout.setSpacing(8)
        self.banner_label = _label("", "activityBannerText", wrap=True)
        banner_layout.addWidget(self.banner_label, stretch=1)
        self.banner_action = QPushButton("Open Settings")
        self.banner_action.setIcon(get_icon("settings"))
        self.banner_action.clicked.connect(self.settings_requested.emit)
        banner_layout.addWidget(self.banner_action)
        self.banner.setVisible(False)
        root.addWidget(self.banner)

        body = QSplitter(Qt.Orientation.Horizontal)

        left = QFrame()
        left.setObjectName("activityPanel")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(12, 10, 12, 10)
        left_layout.setSpacing(7)
        left_layout.addWidget(_label("Applications", "activitySection"))

        self.donut = DonutChart(self._tokens)
        self.donut.setMinimumHeight(190)
        self.donut.app_selected.connect(self._on_donut_app)
        left_layout.addWidget(self.donut)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Application", "Focus", ""])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.table.setWordWrap(True)
        self.table.setIconSize(QSize(12, 12))
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(2, 74)
        self.table.itemSelectionChanged.connect(self._on_app_selected)
        left_layout.addWidget(self.table, stretch=1)
        body.addWidget(left)

        right_split = QSplitter(Qt.Orientation.Vertical)

        timeline_panel = QFrame()
        timeline_panel.setObjectName("activityPanel")
        timeline_layout = QVBoxLayout(timeline_panel)
        timeline_layout.setContentsMargins(12, 10, 12, 10)
        timeline_layout.setSpacing(5)
        timeline_head = QHBoxLayout()
        timeline_head.setSpacing(6)
        timeline_head.addWidget(_label("Day at a glance", "activitySection"))
        timeline_head.addStretch(1)
        self.timeline_range = _label("", "activityMeta")
        timeline_head.addWidget(self.timeline_range)
        timeline_layout.addLayout(timeline_head)

        self.timeline = TimelineWidget(self._tokens)
        self.timeline.setMinimumHeight(210)
        self.timeline.session_activated.connect(self._on_timeline_session)
        self.timeline.app_activated.connect(self._on_timeline_app)
        timeline_layout.addWidget(self.timeline, stretch=1)
        right_split.addWidget(timeline_panel)

        detail_panel = QFrame()
        detail_panel.setObjectName("activityPanel")
        detail_layout = QVBoxLayout(detail_panel)
        detail_layout.setContentsMargins(12, 10, 12, 10)
        detail_layout.setSpacing(5)
        detail_head = QHBoxLayout()
        detail_head.setSpacing(6)
        self.detail_heading = _label("Sessions", "activitySection")
        detail_head.addWidget(self.detail_heading)
        detail_head.addStretch(1)
        self.detail_meta = _label("", "activityMeta")
        detail_head.addWidget(self.detail_meta)
        detail_layout.addLayout(detail_head)

        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.detail_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.detail_body = QWidget()
        self.detail_layout = QVBoxLayout(self.detail_body)
        self.detail_layout.setContentsMargins(0, 0, 0, 0)
        self.detail_layout.setSpacing(7)
        # A scroll area honours the content's minimum size, not its hint. Without
        # this, a long session list is compressed into thin, clipped rows.
        self.detail_layout.setSizeConstraint(
            QLayout.SizeConstraint.SetMinimumSize
        )
        self.detail_scroll.setWidget(self.detail_body)
        detail_layout.addWidget(self.detail_scroll, stretch=1)
        right_split.addWidget(detail_panel)

        right_split.setStretchFactor(0, 1)
        right_split.setStretchFactor(1, 2)
        right_split.setSizes([280, 380])
        body.addWidget(right_split)

        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        body.setSizes([330, 700])
        root.addWidget(body, stretch=1)

        self.footer_label = _label("", "activityFooter")
        root.addWidget(self.footer_label)

        self._update_date_controls()
        self._update_footer()

    def _apply_styles(self) -> None:
        tokens = self._tokens
        self.setStyleSheet(
            f"""
            QWidget#activityRoot {{
                background-color: {tokens.get("sys_color_background", "#0c0e12")};
            }}
            QLabel#activityHeading {{
                color: {tokens.get("sys_color_primary", "#5b9bf8")};
                font-size: 15px;
                font-weight: 700;
                letter-spacing: 2px;
            }}
            QLabel#activitySub, QLabel#activityFooter {{
                color: {tokens.get("sys_color_text_muted", "#687385")};
                font-size: 11px;
            }}
            QLabel#activityPrivacy {{
                color: {tokens.get("sys_color_success", "#4ade80")};
                font-size: 11px;
            }}
            QLabel#activityDate {{
                color: {tokens.get("sys_color_text_main", "#edf0f5")};
                font-size: 13px;
                font-weight: 600;
                padding: 0 4px;
            }}
            QLabel#activityKpi, QLabel#activityKpiFocus {{
                color: {tokens.get("sys_color_text_secondary", "#9ba5b4")};
                background-color: {tokens.get("sys_color_surface_raised", "#1a1f28")};
                border: 1px solid {tokens.get("sys_color_border_muted", "#24282f")};
                border-radius: 6px;
                padding: 4px 10px;
                font-size: 12px;
            }}
            QLabel#activityKpiFocus {{
                color: {tokens.get("sys_color_primary", "#5b9bf8")};
                font-weight: 700;
            }}
            QLabel#activityMeta {{
                color: {tokens.get("sys_color_text_muted", "#687385")};
                font-size: 11px;
            }}
            QLabel#activitySection {{
                color: {tokens.get("sys_color_primary", "#5b9bf8")};
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 1px;
            }}
            QFrame#activityPanel {{
                background-color: {tokens.get("sys_color_surface", "#151920")};
                border: 1px solid {tokens.get("sys_color_border_muted", "#24282f")};
                border-radius: 8px;
            }}
            QFrame#activityBanner {{
                background-color: {tokens.get("sys_color_primary_dim", "rgba(0,217,255,0.08)")};
                border: 1px solid {tokens.get("sys_color_border", "#2e3137")};
                border-radius: 6px;
            }}
            QLabel#activityBannerText {{
                color: {tokens.get("sys_color_text_main", "#edf0f5")};
                font-size: 12px;
            }}
            QLabel#activityEmpty {{
                color: {tokens.get("sys_color_text_muted", "#687385")};
                font-size: 12px;
                padding: 18px;
            }}
            QLabel#activityTitleName {{
                color: {tokens.get("sys_color_text_main", "#edf0f5")};
                font-size: 12px;
            }}
            QLabel#activityTitleTime {{
                color: {tokens.get("sys_color_text_secondary", "#9ba5b4")};
                font-size: 12px;
                font-weight: 600;
            }}
            QLabel#activityTitleMeta {{
                color: {tokens.get("sys_color_text_muted", "#687385")};
                font-size: 10px;
            }}
            QLabel#activityShort {{
                color: {tokens.get("sys_color_text_muted", "#687385")};
                font-size: 11px;
            }}
            QToolButton#activityExpander {{
                color: {tokens.get("sys_color_text_secondary", "#9ba5b4")};
                background: transparent;
                border: none;
                padding: 1px 0;
                font-size: 11px;
            }}
            QToolButton#activityExpander:hover {{
                color: {tokens.get("sys_color_primary", "#5b9bf8")};
            }}
            QToolButton#activityExpander:checked,
            QToolButton#activityExpander:pressed {{
                background: transparent;
                border: none;
            }}
            QLabel#activitySpan {{
                color: {tokens.get("sys_color_text_secondary", "#9ba5b4")};
                font-size: 11px;
                padding: 1px 0;
            }}
            QFrame#activityCard {{
                background-color: {tokens.get("sys_color_surface_raised", "#1a1f28")};
                border: 1px solid {tokens.get("sys_color_border_muted", "#24282f")};
                border-radius: 7px;
            }}
            QFrame#activityCardActive {{
                background-color: {tokens.get("sys_color_surface_raised", "#1a1f28")};
                border: 1px solid {tokens.get("sys_color_primary", "#5b9bf8")};
                border-radius: 7px;
            }}
            QTableWidget {{
                background: transparent;
                color: {tokens.get("sys_color_text_main", "#edf0f5")};
                border: none;
                gridline-color: transparent;
            }}
            QHeaderView {{
                background-color: {tokens.get("sys_color_surface", "#151920")};
                border: none;
            }}
            QHeaderView::section {{
                background-color: {tokens.get("sys_color_surface", "#151920")};
                color: {tokens.get("sys_color_text_muted", "#687385")};
                border: none;
                padding: 2px 4px;
                font-size: 10px;
                letter-spacing: 1px;
            }}
            QTableCornerButton::section {{
                background-color: {tokens.get("sys_color_surface", "#151920")};
                border: none;
            }}
            QTableWidget::item:selected {{
                background-color: {tokens.get("sys_color_primary_dim", "rgba(0,217,255,0.10)")};
                color: {tokens.get("sys_color_text_main", "#edf0f5")};
            }}
            QProgressBar {{
                background-color: {tokens.get("sys_color_disabled_surface", "rgba(255,255,255,0.02)")};
                border: none;
                border-radius: 2px;
                max-height: 4px;
            }}
            QProgressBar::chunk {{
                background-color: {tokens.get("sys_color_primary", "#5b9bf8")};
                border-radius: 2px;
            }}
            """
        )

    def _update_footer(self) -> None:
        self.footer_label.setText(
            f"Pauses under {self._break_minutes} min stay in a session; longer "
            "gaps count as breaks. Delete removes the raw and derived databases."
        )

    # ------------------------------------------------------------------
    # Day navigation and refresh
    # ------------------------------------------------------------------

    def _update_date_controls(self) -> None:
        self.date_label.setText(_format_day(self._day))
        today = date.today()
        self.next_button.setEnabled(self._day < today)
        self.today_button.setEnabled(self._day != today)

    def _shift_day(self, offset: int) -> None:
        self._set_day(self._day + timedelta(days=offset))

    def _set_day(self, day: date) -> None:
        if day > date.today() or day == self._day:
            return
        self._day = day
        self._selected_app = None
        self._selected_title = None
        self._update_date_controls()
        self.refresh()

    def refresh(self, *, allow_sync: bool = True) -> None:
        """Reload the index; optionally request a fresh sync in the background."""
        self._update_date_controls()
        # The threshold is a cheap settings-file read; caching it left the
        # footer stale after the user changed it in Settings.
        self._break_minutes = _read_break_minutes()
        self._update_footer()
        self._load_data()
        self._update_banner()
        if allow_sync and self._tracking_enabled():
            try:
                needs_sync = activity_store.needs_sync(self._day)
            except Exception:
                log.debug("could not read the sync state", exc_info=True)
                needs_sync = False
            if needs_sync:
                self._start_sync()

    def _probe(self, key: str, fn, *, ttl: float = 5.0):
        """Return a cached environment probe, re-running it at most every ``ttl``.

        The Activity page refreshes on every day change and every minute, but
        the machine's session support and the tracker's liveness do not change
        that fast. Probes that shell out (loginctl/systemctl) would otherwise
        stall the GUI thread on each refresh.
        """
        now = time.monotonic()
        hit = self._probe_cache.get(key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
        value = fn()
        self._probe_cache[key] = (now, value)
        return value

    def _tracking_enabled(self) -> bool:
        try:
            return bool(activity_store.is_tracking_enabled())
        except Exception:
            log.debug("could not read the tracking preference", exc_info=True)
            return False

    def _load_data(self) -> None:
        gen = getattr(self, "_load_generation", 0) + 1
        self._load_generation = gen
        day = self._day

        def _fetch() -> tuple[dict, dict]:
            try:
                summary = activity_store.day_summary(day)
            except Exception:
                log.debug("could not read activity summary", exc_info=True)
                summary = {
                    "day": day.isoformat(),
                    "total_seconds": 0,
                    "active_seconds": 0,
                    "apps": [],
                    "break_seconds": 0,
                    "breaks": [],
                    "focus_blocks": 0,
                    "longest_focus_seconds": 0,
                    "first_activity_utc": None,
                    "last_activity_utc": None,
                }
            try:
                timeline = activity_store.day_timeline(day)
            except Exception:
                log.debug("could not read activity timeline", exc_info=True)
                timeline = self._empty_timeline()
            return summary, timeline

        def _apply(payload: tuple[dict, dict]) -> None:
            if self._shutting_down or gen != getattr(self, "_load_generation", 0):
                return
            self._summary, self._timeline = payload
            self._render_summary()

        run_in_background(_fetch, on_result=_apply)

    def _start_sync(self, *, force: bool = False) -> None:
        if self._shutting_down:
            return
        if self._sync_thread is not None and self._sync_thread.isRunning():
            return
        worker = _SyncWorker([self._day], force=force)
        worker.finished.connect(self._on_sync_finished)
        self._sync_thread = new_worker_thread(worker)
        self._sync_thread.start()

    def _on_sync_finished(self, ok: bool, message: str) -> None:
        if self._shutting_down:
            return
        self._sync_thread = None
        self._last_error = "" if ok else message
        self._load_data()
        self._update_banner()

    def _update_banner(self) -> None:
        gen = getattr(self, "_banner_generation", 0) + 1
        self._banner_generation = gen
        last_error = self._last_error

        def _probe() -> tuple[str, bool]:
            text = ""
            action = False
            try:
                from system_sl.services import aw_daemon
                from system_sl.services.aw_env import support_status

                support = self._probe("support", support_status, ttl=60)
                if not support.supported:
                    text = "ActivityWatch is not available on this machine."
                elif not self._tracking_enabled():
                    text = "ActivityWatch tracking is off. Turn it on in Settings to record activity."
                    action = True
                elif not aw_daemon.is_daemon_running():
                    text = "The tracker is not running right now. Showing saved activity."
                    action = True
                elif last_error:
                    text = last_error
            except Exception:
                log.debug("could not read tracking status", exc_info=True)
            return text, action

        def _apply(payload: tuple[str, bool]) -> None:
            if self._shutting_down or gen != getattr(self, "_banner_generation", 0):
                return
            text, action = payload
            self.banner_label.setText(text)
            self.banner_action.setVisible(action)
            self.banner.setVisible(bool(text))

        run_in_background(_probe, on_result=_apply)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _clear_detail(self) -> None:
        self._title_widgets = {}
        self._title_rows = {}
        while self.detail_layout.count():
            item = self.detail_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def _render_summary(self) -> None:
        apps = self._summary.get("apps") or []
        focus = int(self._summary.get("total_seconds") or 0)
        active = int(self._summary.get("active_seconds") or 0)
        longest = int(self._summary.get("longest_focus_seconds") or 0)
        breaks = self._summary.get("breaks") or []
        break_seconds = int(self._summary.get("break_seconds") or 0)

        self.focus_label.setText(f"Focus {activity_store.format_duration(focus)}")
        self.active_label.setText(f"Active {activity_store.format_duration(active)}")
        self.longest_label.setText(
            f"Longest {activity_store.format_duration(longest)}"
            if longest
            else "Longest —"
        )
        self.breaks_label.setText(
            f"Breaks {len(breaks)} · {activity_store.format_duration(break_seconds)}"
            if breaks
            else "Breaks 0"
        )

        first = self._summary.get("first_activity_utc")
        last = self._summary.get("last_activity_utc")
        if first and last:
            self.range_label.setText(
                f"{activity_store.format_clock(first)}–"
                f"{activity_store.format_clock(last)}"
            )
        else:
            self.range_label.setText("")

        previous = self._selected_app
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for row, entry in enumerate(apps):
            app = str(entry.get("app") or "Unknown")
            seconds = int(entry.get("seconds") or 0)
            active_seconds = int(entry.get("active_seconds") or 0)
            self.table.insertRow(row)

            color = app_color(app, self._dark)
            name = QTableWidgetItem(app)
            name.setIcon(_dot_icon(color))
            name.setData(Qt.ItemDataRole.UserRole, app)
            name.setToolTip(
                f"{activity_store.format_duration(seconds)} focus · "
                f"{activity_store.format_duration(active_seconds)} active\n"
                f"{float(entry.get('share') or 0.0) * 100:.0f}% of focus · "
                f"{entry.get('sessions', 0)} sessions"
            )
            self.table.setItem(row, 0, name)

            time_item = QTableWidgetItem(
                activity_store.format_duration(seconds)
            )
            time_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self.table.setItem(row, 1, time_item)

            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setValue(int(round(float(entry.get("share") or 0.0) * 1000)))
            bar.setTextVisible(False)
            bar.setAttribute(
                Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
            )
            bar.setStyleSheet(
                f"QProgressBar::chunk {{ background-color: {color.name()}; "
                "border-radius: 2px; }"
            )
            bar.setToolTip(
                f"{float(entry.get('share') or 0.0) * 100:.0f}% of focus time"
            )
            holder = QWidget()
            holder.setAttribute(
                Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
            )
            holder_layout = QHBoxLayout(holder)
            holder_layout.setContentsMargins(2, 0, 2, 0)
            holder_layout.addWidget(bar)
            self.table.setCellWidget(row, 2, holder)
        self.table.blockSignals(False)

        wanted = previous
        if not any(str(entry.get("app")) == wanted for entry in apps):
            wanted = str(apps[0].get("app")) if apps else None
        if wanted != previous:
            self._selected_title = None
            self._show_titles = False
        self._selected_app = wanted
        if wanted is not None:
            self._select_table_row(wanted)

        self.donut.set_data(apps, active, wanted)
        self._render_timeline()
        self._render_detail()

    def _render_timeline(self) -> None:
        now = (
            datetime.now().timestamp()
            if self._day == date.today()
            else None
        )
        self.timeline.set_data(self._timeline, self._selected_app, now)
        first = self._timeline.get("start_utc")
        last = self._timeline.get("end_utc")
        self.timeline_range.setText(
            f"{activity_store.format_clock(first)}–"
            f"{activity_store.format_clock(last)}"
            if first and last
            else ""
        )

    def _select_table_row(self, app: str) -> None:
        self.table.blockSignals(True)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == app:
                self.table.selectRow(row)
                break
        self.table.blockSignals(False)

    def _on_app_selected(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        item = self.table.item(row, 0)
        if item is None:
            return
        app = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(app, str):
            self._select_app(app)

    def _on_donut_app(self, app: str) -> None:
        self._select_app(app)

    def _on_timeline_app(self, app: str) -> None:
        self._select_app(app)

    def _on_timeline_session(self, app: str, title: str) -> None:
        self._select_app(app, title)

    def _select_app(self, app: str, title: str | None = None) -> None:
        if app == self._selected_app and title == self._selected_title:
            return
        if app != self._selected_app:
            self._show_titles = False
        self._selected_app = app
        self._selected_title = title
        self._select_table_row(app)
        self.donut.set_selected(app)
        self.timeline.set_selected(app)
        self._render_detail()
        if title:
            self._scroll_to_title(title)

    def _render_detail(self) -> None:
        scroll = self.detail_scroll.verticalScrollBar()
        value = scroll.value() if scroll is not None else 0
        try:
            self._render_detail_content()
        finally:
            if value and scroll is not None:
                QTimer.singleShot(0, lambda: scroll.setValue(value))

    def _render_detail_content(self) -> None:
        self._clear_detail()
        app = self._selected_app
        if not app:
            self.detail_heading.setText("Sessions")
            self.detail_meta.setText("")
            self.detail_layout.addWidget(
                _label("No activity recorded for this day.", "activityEmpty")
            )
            self.detail_layout.addStretch(1)
            return

        gen = getattr(self, "_detail_generation", 0) + 1
        self._detail_generation = gen
        day = self._day

        def _fetch_detail() -> dict:
            try:
                return activity_store.app_detail(day, app)
            except Exception:
                log.debug("could not read activity detail", exc_info=True)
                return {
                    "app": app,
                    "seconds": 0,
                    "active_seconds": 0,
                    "sessions": [],
                    "titles": [],
                }

        def _apply_detail(detail: dict) -> None:
            if (
                self._shutting_down
                or gen != getattr(self, "_detail_generation", 0)
                or app != self._selected_app
                or day != self._day
            ):
                return
            self._populate_detail_widgets(app, detail)

        run_in_background(_fetch_detail, on_result=_apply_detail)

    def _populate_detail_widgets(self, app: str, detail: dict) -> None:
        self._clear_detail()
        self._detail = detail
        total = int(detail.get("seconds") or 0)
        active = int(detail.get("active_seconds") or 0)
        sessions = detail.get("sessions") or []
        titles = detail.get("titles") or []

        self.detail_heading.setText(app)
        self.detail_meta.setText(
            f"{activity_store.format_duration(total)} focus · "
            f"{activity_store.format_duration(active)} active · "
            f"{len(sessions)} sessions"
        )

        if not sessions:
            self.detail_layout.addWidget(
                _label(
                    "No sessions recorded for this application.",
                    "activityEmpty",
                )
            )
            self.detail_layout.addStretch(1)
            return

        color = app_color(app, self._dark)
        visible = [
            session
            for session in sessions
            if int(session.get("seconds") or 0) >= SHORT_VISIT_SECONDS
        ]
        short = [
            session
            for session in sessions
            if int(session.get("seconds") or 0) < SHORT_VISIT_SECONDS
        ]
        if not visible and short:
            visible = short
            short = []

        for session in visible:
            self._render_session_card(session, color)
        if short:
            self._render_short_summary(short, "visit")

        self._render_titles_section(titles, color)
        self.detail_layout.addStretch(1)

        if self._selected_title:
            QTimer.singleShot(0, lambda: self._scroll_to_title(self._selected_title))

    def _make_expander(self, text: str, expanded: bool) -> QToolButton:
        button = QToolButton()
        button.setObjectName("activityExpander")
        button.setText(text)
        button.setCheckable(True)
        button.setChecked(expanded)
        button.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        button.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        button.setAutoRaise(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.toggled.connect(
            lambda checked, target=button: target.setArrowType(
                Qt.ArrowType.DownArrow
                if checked
                else Qt.ArrowType.RightArrow
            )
        )
        return button

    def _render_session_card(self, session: dict, color: QColor) -> None:
        name = str(session.get("title") or "(untitled)")
        card = QFrame()
        card.setObjectName(
            "activityCardActive"
            if name == self._selected_title
            else "activityCard"
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(5)

        seconds = int(session.get("seconds") or 0)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(_label(name, "activityTitleName", wrap=True), stretch=1)
        top.addWidget(
            _label(
                activity_store.format_duration(seconds),
                "activityTitleTime",
            )
        )
        layout.addLayout(top)

        layout.addWidget(
            _label(
                f"{session.get('start', '')}–{session.get('end', '')} · "
                f"{activity_store.format_duration(seconds)} focus",
                "activityTitleMeta",
            )
        )

        meta = QHBoxLayout()
        meta.setSpacing(6)
        active_seconds = int(session.get("active_seconds") or 0)
        if active_seconds > 0:
            meta.addWidget(
                _label(
                    f"{activity_store.format_duration(active_seconds)} active",
                    "activityTitleMeta",
                )
            )
        spans = session.get("titles") or []
        count = int(session.get("title_count") or len(spans))
        if count > 1:
            meta.addWidget(
                _label(f"{count} window titles", "activityTitleMeta")
            )
        meta.addStretch(1)
        layout.addLayout(meta)

        if spans:
            ribbon = SessionRibbon(self._tokens, color)
            ribbon.set_data(spans, continuous=True)
            layout.addWidget(ribbon)

        if len(spans) > 1:
            toggle = self._make_expander("Show title changes", False)
            box = QWidget()
            box_layout = QVBoxLayout(box)
            box_layout.setContentsMargins(8, 2, 0, 0)
            box_layout.setSpacing(2)
            meaningful = [
                span
                for span in spans
                if int(span.get("seconds") or 0) >= SHORT_VISIT_SECONDS
            ]
            brief = [
                span
                for span in spans
                if int(span.get("seconds") or 0) < SHORT_VISIT_SECONDS
            ]
            if not meaningful and brief:
                meaningful = brief
                brief = []
            for span in meaningful:
                box_layout.addWidget(
                    _label(
                        f"{span.get('title') or '(untitled)'}  ·  "
                        f"{span.get('start', '')}–{span.get('end', '')} · "
                        f"{activity_store.format_duration(int(span.get('seconds') or 0))}",
                        "activitySpan",
                    )
                )
            if brief:
                seconds_brief = sum(
                    int(span.get("seconds") or 0) for span in brief
                )
                box_layout.addWidget(
                    _label(
                        f"+ {len(brief)} brief "
                        f"{'switch' if len(brief) == 1 else 'switches'} · "
                        f"{activity_store.format_duration(seconds_brief)}",
                        "activityShort",
                    )
                )
            box.setVisible(False)
            toggle.toggled.connect(box.setVisible)
            layout.addWidget(toggle)
            layout.addWidget(box)

        self._title_widgets.setdefault(name, card)
        self.detail_layout.addWidget(card)

    def _render_short_summary(self, items: list[dict], noun: str) -> None:
        seconds = sum(int(item.get("seconds") or 0) for item in items)
        card = QFrame()
        card.setObjectName("activityCard")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(10, 7, 10, 7)
        label = _label(
            f"+ {len(items)} short {noun if len(items) == 1 else noun + 's'} · "
            f"{activity_store.format_duration(seconds)}",
            "activityShort",
        )
        label.setToolTip(
            "\n".join(
                f"{item.get('title') or item.get('app')}: "
                f"{activity_store.format_duration(int(item.get('seconds') or 0))}"
                for item in items
            )
        )
        layout.addWidget(label)
        self.detail_layout.addWidget(card)

    def _render_titles_section(self, titles: list[dict], color: QColor) -> None:
        if not titles:
            return
        toggle = self._make_expander(
            f"Window titles · {len(titles)}", self._show_titles
        )
        toggle.toggled.connect(self._on_titles_toggled)
        self.detail_layout.addWidget(toggle)
        if not self._show_titles:
            return

        visible = [
            title
            for title in titles
            if int(title.get("seconds") or 0) >= SHORT_VISIT_SECONDS
        ]
        short = [
            title
            for title in titles
            if int(title.get("seconds") or 0) < SHORT_VISIT_SECONDS
        ]
        if not visible and short:
            visible = short
            short = []
        for title in visible:
            self._render_title_row(title, color)
        if short:
            self._render_short_summary(short, "title")

    def _on_titles_toggled(self, checked: bool) -> None:
        self._show_titles = bool(checked)
        self._render_detail()

    def _render_title_row(self, title: dict, color: QColor) -> None:
        name = str(title.get("title") or "(untitled)")
        card = QFrame()
        card.setObjectName("activityCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(_label(name, "activityTitleName", wrap=True), stretch=1)
        top.addWidget(
            _label(
                activity_store.format_duration(int(title.get("seconds") or 0)),
                "activityTitleTime",
            )
        )
        layout.addLayout(top)

        sessions = title.get("sessions") or []
        layout.addWidget(
            _label(
                f"{float(title.get('share') or 0.0) * 100:.0f}% of "
                f"{self._selected_app} · "
                f"{len(sessions)} {'session' if len(sessions) == 1 else 'sessions'}",
                "activityTitleMeta",
            )
        )

        ribbon = SessionRibbon(self._tokens, color)
        ribbon.set_data(sessions)
        layout.addWidget(ribbon)

        self._title_rows.setdefault(name, card)
        self.detail_layout.addWidget(card)

    def _scroll_to_title(self, title: str) -> None:
        widget = self._title_widgets.get(title) or self._title_rows.get(title)
        if widget is not None:
            self.detail_scroll.ensureWidgetVisible(widget, 0, 30)

    # ------------------------------------------------------------------
    # Actions and lifecycle
    # ------------------------------------------------------------------

    def _delete_history(self) -> None:
        reply = QMessageBox.question(
            self,
            "Delete activity history",
            "Delete all recorded window activity?\n\n"
            "This stops the tracker and removes the local raw and derived "
            "activity databases. Quests, goals and chats are not affected.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        manager = get_background_task_manager()
        if manager.is_running("activity-delete"):
            return

        def _done(_res=None) -> None:
            self._selected_app = None
            self._selected_title = None
            self._last_error = ""
            self._probe_cache.clear()
            self.refresh(allow_sync=False)
            self._update_banner()
            self.tracking_changed.emit(self._tracking_enabled())
            show_toast(self, "Activity history deleted.", level="success", title="Activity")

        def _failed(_err: str, _cancelled: bool) -> None:
            log.debug("could not delete activity data: %s", _err)
            self._probe_cache.clear()
            self.refresh(allow_sync=False)
            self.tracking_changed.emit(self._tracking_enabled())
            show_toast(
                self,
                "Some files could not be removed. Close the app and delete "
                f"{activitywatch_dir()} manually.",
                level="warning",
                title="Could not delete activity history",
            )

        manager.start_job(
            "activity-delete",
            "Deleting activity history",
            lambda _ctx: activity_store.delete_all_data(),
            kind="system",
            status_text="Removing databases…",
            cancellable=False,
            on_done=_done,
            on_error=_failed,
        )

    def showEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().showEvent(event)
        self._timer.start()
        # The user may have changed tracking in Settings while the window was
        # hidden; re-probe instead of showing a stale banner.
        self._probe_cache.clear()
        self.refresh()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._timer.stop()
        super().hideEvent(event)

    def refresh_theme(self, tokens: dict | None = None) -> None:
        """Recolour the dashboard when the app palette changes."""
        self._tokens = tokens or get_current_theme_tokens()
        self._dark = (
            QColor(str(self._tokens.get("sys_color_background") or "#0c0e12")).lightness()
            < 128
        )
        self.donut.set_tokens(self._tokens)
        self.timeline.set_tokens(self._tokens)
        self._apply_styles()
        self.refresh(allow_sync=False)

    def shutdown(self) -> None:
        """Stop the refresh timer when the app is quitting."""
        self._shutting_down = True
        self._timer.stop()
