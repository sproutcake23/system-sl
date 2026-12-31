"""Task-reminder window: a centred panel that stays until dismissed.

This is the original notification window rather than the corner toast. It is
a fixed-size panel in the middle of the screen with a DISMISS button, and it
does not disappear on a timer. It appears without stealing focus; clicking a
task lets the Player select it and press C to mark it completed, like the
Tasks window.
"""

import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QButtonGroup,
    QFrame,
)

from system_sl.utils.audio_manager import play_sound, get_current_sound
from system_sl.frontend.gui.theme import get_current_theme_tokens
from system_sl.utils.i18n import tr
from system_sl.utils.task_display import (
    CONTEXT_COLORS,
    QUADRANT_DISPLAY,
    compact_task_badges,
    format_context_banner,
    quadrant_accent,
    why_here_reason,
)

log = logging.getLogger(__name__)

# Resolved only if the notification is used without a controller. Keeping it
# module-level leaves it patchable for tests and avoids importing core.tasks
# (and the goal engine) during GUI start-up.
mark_task_completed = None


_WINDOW_WIDTH = 800
_WINDOW_HEIGHT = 500


class SystemNotification(QWidget):
    # (task key, task title). The key is the stable task id when available,
    # falling back to the title for legacy tasks.
    task_completed = Signal(str, str)
    # (task key, task title, snooze-until datetime or None for indefinite).
    task_snoozed = Signal(str, str, object)

    def __init__(self):
        super().__init__()
        self.task_rows: list[QPushButton] = []
        self._completion_callback = None
        self._snooze_callback = None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(_WINDOW_WIDTH, _WINDOW_HEIGHT)
        self._center_window()
        self._setup_ui()
        self.refresh_theme()

    def _center_window(self):
        screen = self.screen()
        if screen is None:
            return
        geometry = screen.geometry()
        self.move(
            (geometry.width() - self.width()) // 2,
            (geometry.height() - self.height()) // 2,
        )

    def _setup_ui(self):
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)

        self.container = QFrame()
        self.container.setObjectName("systemWindow")
        self.container_layout = QVBoxLayout(self.container)

        self.header_frame = QFrame()
        self.header_frame.setObjectName("header")
        header_layout = QHBoxLayout(self.header_frame)
        self.header_text = QLabel(tr("NOTIFICATION"))
        self.header_text.setObjectName("headerText")
        header_layout.addStretch()
        header_layout.addWidget(self.header_text)
        header_layout.addStretch()

        self.context_strip = QLabel("")
        self.context_strip.setObjectName("notifContext")
        self.context_strip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.context_strip.setVisible(False)

        self.content_area = QFrame()
        self.content_layout = QVBoxLayout(self.content_area)
        self.content_layout.setContentsMargins(24, 0, 24, 0)
        self.content_layout.setSpacing(8)

        self._task_group = QButtonGroup(self)
        self._task_group.setExclusive(True)
        self._task_group.buttonToggled.connect(self._on_selection_changed)

        self.reason_label = QLabel("")
        self.reason_label.setObjectName("notifReason")
        self.reason_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.reason_label.setWordWrap(True)
        self.reason_label.setVisible(False)

        self.container_layout.addWidget(self.header_frame)
        self.container_layout.addSpacing(6)
        self.container_layout.addWidget(self.context_strip)
        self.container_layout.addStretch()
        self.container_layout.addWidget(self.content_area)
        self.container_layout.addSpacing(6)
        self.container_layout.addWidget(self.reason_label)
        self.hint_label = QLabel(tr("Select a task, then press C to complete it, or snooze it below"))
        self.hint_label.setObjectName("notifHint")
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.container_layout.addSpacing(4)
        self.container_layout.addWidget(self.hint_label)
        self.container_layout.addStretch()

        button_layout = QHBoxLayout()
        button_layout.addStretch()
        self.snooze_1h_btn = QPushButton(tr("SNOOZE 1H"))
        self.snooze_1h_btn.setObjectName("snoozeButton")
        self.snooze_1h_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.snooze_1h_btn.setToolTip(tr("Stop reminding about the selected task for 1 hour"))
        self.snooze_1h_btn.clicked.connect(lambda: self._snooze_selected(hours=1))
        button_layout.addWidget(self.snooze_1h_btn)
        self.snooze_tomorrow_btn = QPushButton(tr("SNOOZE TOMORROW"))
        self.snooze_tomorrow_btn.setObjectName("snoozeButton")
        self.snooze_tomorrow_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.snooze_tomorrow_btn.setToolTip(tr("Stop reminding about the selected task until tomorrow"))
        self.snooze_tomorrow_btn.clicked.connect(lambda: self._snooze_selected(tomorrow=True))
        button_layout.addWidget(self.snooze_tomorrow_btn)
        self.mute_btn = QPushButton(tr("MUTE TASK"))
        self.mute_btn.setObjectName("snoozeButton")
        self.mute_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mute_btn.setToolTip(tr("Never remind about the selected task again (until you unmute it)"))
        self.mute_btn.clicked.connect(lambda: self._snooze_selected(indefinite=True))
        button_layout.addWidget(self.mute_btn)
        self.dismiss_btn = QPushButton(tr("DISMISS"))
        self.dismiss_btn.setObjectName("dismissButton")
        self.dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dismiss_btn.clicked.connect(self.hide)
        button_layout.addWidget(self.dismiss_btn)
        button_layout.addStretch()
        self.container_layout.addLayout(button_layout)

        self.main_layout.addWidget(self.container)

        # Match the Tasks window: C marks the selected task completed.
        self.complete_shortcut = QShortcut(QKeySequence(Qt.Key_C), self)
        self.complete_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.complete_shortcut.activated.connect(self._complete_selected)

    def show_system_style(self):
        self.refresh_theme()
        self._center_window()
        self.show()
        self.raise_()
        # Deliberately no activateWindow(): appearing must not steal focus.
        # Clicking a task lets the user focus the window and press C.

    def refresh_theme(self, tokens=None):
        """Re-apply the stylesheet using the current theme tokens."""
        if tokens is None:
            tokens = get_current_theme_tokens()

        bg = tokens.get("sys_color_background", "#060912")
        primary = tokens.get("sys_color_primary", "#00d9ff")
        on_primary = tokens.get("sys_color_on_primary", "#04121a")
        text_main = tokens.get("sys_color_text_main", "#d6e7ff")
        text_secondary = tokens.get("sys_color_text_secondary", "#8fa3bf")
        surface = tokens.get("sys_color_surface", "#0b0f1a")

        self.setStyleSheet(f"""
            QWidget {{
                background: transparent;
                font-family: 'Montserrat', sans-serif;
            }}
            #systemWindow {{
                background-color: {bg};
                border: 1px solid {primary};
                border-radius: 8px;
            }}
            #header {{
                border: 1px solid {primary};
                margin: 40px 100px 0px 100px;
                max-height: 50px;
            }}
            #headerText {{ color: {text_main}; font-size: 20px; letter-spacing: 4px; }}
            #notifMessage {{ font-size: 22px; color: {text_main}; }}
            #notifContext {{ font-size: 11px; font-weight: 700; letter-spacing: 0.4px; color: {text_secondary}; }}
            #notifReason {{ font-size: 11px; color: {text_secondary}; }}
            #notifHint {{ font-size: 12px; color: {text_secondary}; }}
            QPushButton {{
                border: 1px solid {primary};
                color: {primary};
                background: {surface};
                padding: 8px 35px;
                font-weight: 700;
            }}
            QPushButton:hover {{ background: {primary}; color: {on_primary}; }}
            #taskRow {{
                background: {surface};
                color: {text_main};
                border: 1px solid {surface};
                padding: 10px 16px;
                text-align: left;
                font-weight: 600;
            }}
            #taskRow:hover {{
                background: {surface};
                color: {text_main};
                border-color: {primary};
            }}
            #taskRow:checked {{
                background: {bg};
                color: {primary};
                border-color: {primary};
            }}
        """)

    @staticmethod
    def _normalize_entry(item) -> tuple[str, str, dict]:
        """Return ``(key, title, meta_dict)`` for a task dict or legacy title string."""
        if isinstance(item, dict):
            title = str(item.get("title") or "")
            key = str(item.get("id") or title)
            return key, title, item
        title = str(item)
        return title, title, {}

    @staticmethod
    def _is_dark_theme(tokens: dict) -> bool:
        return QColor(tokens.get("sys_color_background", "#060912")).lightnessF() < 0.5

    def _on_selection_changed(self, _button, _checked: bool) -> None:
        row = self.selected_task()
        if row is None:
            self.reason_label.setText("")
            self.reason_label.setVisible(False)
            return
        meta = getattr(row, "task_meta", None) or {}
        if meta.get("quadrant"):
            self.reason_label.setText(why_here_reason(meta))
            self.reason_label.setVisible(True)
        else:
            self.reason_label.setText("")
            self.reason_label.setVisible(False)

    def _build_task_card(
        self, key: str, title: str, meta: dict, tokens: dict
    ) -> tuple[QFrame, QPushButton]:
        is_dark = self._is_dark_theme(tokens)
        primary = tokens.get("sys_color_primary", "#00d9ff")
        text_secondary = tokens.get("sys_color_text_secondary", "#8fa3bf")
        surface = tokens.get("sys_color_surface", "#0b0f1a")
        quad = str(meta.get("quadrant") or "")
        accent = quadrant_accent(quad, is_dark=is_dark) if quad else primary

        card = QFrame()
        card.setObjectName("notifTaskCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        row = QPushButton(title)
        # Task titles are literal text; never render one as HTML.
        row.setObjectName("taskRow")
        row.setCheckable(True)
        row.setAutoDefault(False)
        row.setDefault(False)
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        row.setToolTip(str(meta.get("reason") or tr("Select this task")))
        row.task_key = key
        row.task_title = title
        row.task_meta = meta
        row.card_widget = card
        if quad:
            c = QColor(accent)
            tint = f"rgba({c.red()}, {c.green()}, {c.blue()}, {0.07 if is_dark else 0.05:.2f})"
            row.setStyleSheet(
                f"QPushButton#taskRow {{ border-left: 3px solid {accent}; background: {tint}; }}"
                f"QPushButton#taskRow:checked {{ border-color: {accent}; color: {primary}; }}"
            )
        card_layout.addWidget(row)

        if quad or meta.get("goal_name") or meta.get("suggested_goal_name"):
            meta_row = QFrame()
            meta_layout = QHBoxLayout(meta_row)
            meta_layout.setContentsMargins(12, 2, 10, 4)
            meta_layout.setSpacing(6)
            meta_row.setStyleSheet(f"background: {surface}; border: none;")

            rank = meta.get("rank")
            if isinstance(rank, int):
                rk_lbl = QLabel(f"#{rank}")
                rk_lbl.setStyleSheet(
                    f"font-size: 10px; font-weight: 700; color: {accent}; background: transparent;"
                )
                meta_layout.addWidget(rk_lbl)

            if quad in QUADRANT_DISPLAY:
                q_lbl = QLabel(QUADRANT_DISPLAY[quad]["short"])
                q_lbl.setStyleSheet(
                    f"font-size: 9px; font-weight: 700; letter-spacing: 0.5px;"
                    f" color: {accent}; background: transparent;"
                )
                meta_layout.addWidget(q_lbl)

            for label, kind in compact_task_badges(meta)[:4]:
                if kind == "core":
                    col = "#4ade80" if is_dark else "#16a34a"
                elif kind in ("suggest", "warn"):
                    col = "#f59e0b"
                elif kind == "alert":
                    col = "#f87171" if is_dark else "#dc2626"
                elif kind == "goal":
                    col = primary
                else:
                    col = text_secondary
                chip = QLabel(label)
                chip.setStyleSheet(
                    f"font-size: 9px; font-weight: 600; color: {col};"
                    f" border: 1px solid {col}; border-radius: 3px; padding: 0px 4px;"
                    " background: transparent;"
                )
                meta_layout.addWidget(chip)

            meta_layout.addStretch(1)
            card_layout.addWidget(meta_row)

        return card, row

    def display_message(
        self, message: list, *, context: dict | None = None, silent: bool = False
    ) -> None:
        """Show the reminder panel. ``silent`` skips the sound (login popups)."""
        entries = [
            self._normalize_entry(item)
            for item in (message or [])
            if item is not None
        ]
        entries = [(key, title, meta) for key, title, meta in entries if title.strip()]
        if not entries:
            return

        tokens = get_current_theme_tokens()
        self.refresh_theme(tokens)

        if isinstance(context, dict):
            ctx_name = str(context.get("context") or "growth").lower()
            w_i = float(context.get("importance_weight", 0.6))
            w_u = float(context.get("urgency_weight", 0.4))
            low_e = bool(context.get("low_energy", False))
            banner = format_context_banner(ctx_name, w_i, w_u, low_energy=low_e)
            sug_count = sum(
                1 for _, _, m in entries if not m.get("goal_name") and m.get("suggested_goal_name")
            )
            if sug_count:
                banner += f"  ·  {sug_count} pending goal"
            ctx_color = CONTEXT_COLORS.get(ctx_name, "#22c55e")
            self.context_strip.setText(banner)
            self.context_strip.setStyleSheet(
                f"font-size: 11px; font-weight: 700; color: {ctx_color};"
            )
            self.context_strip.setVisible(True)
        else:
            self.context_strip.setText("")
            self.context_strip.setVisible(False)

        self.reason_label.setText("")
        self.reason_label.setVisible(False)

        while self.content_layout.count():
            item = self.content_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for existing in list(self.task_rows):
            self._task_group.removeButton(existing)
        self.task_rows = []

        for key, title, meta in entries:
            card, row = self._build_task_card(key, title, meta, tokens)
            self._task_group.addButton(row)
            self.task_rows.append(row)
            self.content_layout.addWidget(card)

        if not silent:
            play_sound(get_current_sound())
        self.show_system_style()

    def selected_task(self) -> QPushButton | None:
        """Return the currently selected task row, if any."""
        for row in self.task_rows:
            if row.isChecked():
                return row
        return None

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_C and not (
            event.modifiers()
            & (
                Qt.KeyboardModifier.ControlModifier
                | Qt.KeyboardModifier.AltModifier
                | Qt.KeyboardModifier.MetaModifier
            )
        ):
            if self.selected_task() is not None:
                self._complete_selected()
                event.accept()
                return
        super().keyPressEvent(event)

    def set_completion_callback(self, callback) -> None:
        """Let the controller perform and record task completion."""
        self._completion_callback = callback

    def set_snooze_callback(self, callback) -> None:
        """Let the controller persist per-task snoozes."""
        self._snooze_callback = callback

    def _snooze_selected(self, *, hours: float | None = None, tomorrow: bool = False, indefinite: bool = False) -> None:
        """Snooze the selected task so the notifier stops showing it."""
        from datetime import datetime, timedelta

        row = self.selected_task()
        if row is None:
            return
        key = getattr(row, "task_key", "")
        title = getattr(row, "task_title", "")
        if indefinite:
            until = None
        elif tomorrow:
            until = datetime.combine(
                datetime.now().date() + timedelta(days=1), datetime.min.time()
            )
        else:
            until = datetime.now() + timedelta(hours=hours or 1)
        self._remove_task_row(row)
        if self._snooze_callback is not None:
            self._snooze_callback(key, title, until)
        self.task_snoozed.emit(key, title, until)

    def _complete_selected(self) -> None:
        """Complete the selected task, mirroring the GUI's C shortcut."""
        row = self.selected_task()
        if row is None:
            return
        key = getattr(row, "task_key", "")
        title = getattr(row, "task_title", "")
        self._remove_task_row(row)

        handled = False
        if self._completion_callback is not None:
            self._completion_callback(key, title)
            handled = True
        self.task_completed.emit(key, title)
        if not handled:
            self._mark_completed_directly(key, title)

    def _remove_task_row(self, row: QPushButton) -> None:
        self.task_rows = [r for r in self.task_rows if r is not row]
        self._task_group.removeButton(row)
        card = getattr(row, "card_widget", row)
        self.content_layout.removeWidget(card)
        card.deleteLater()
        if self.task_rows:
            # Keep the next task ready for another C press.
            self.task_rows[0].setChecked(True)
        else:
            self.reason_label.setText("")
            self.reason_label.setVisible(False)
            self.hide()

    def _mark_completed_directly(self, key: str, title: str) -> None:
        mark = mark_task_completed
        if mark is None:
            from system_sl.core.tasks import mark_task_completed as mark
        try:
            if key:
                mark(task_id=key)
            else:
                mark(task_title=title)
        except (ValueError, OSError) as e:
            log.warning("Could not complete task %r from notification: %s", title or key, e)
