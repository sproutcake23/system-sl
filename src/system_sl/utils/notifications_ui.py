"""Task-reminder window: a centred panel that stays until dismissed.

This is the original notification window rather than the corner toast. It is
a fixed-size panel in the middle of the screen with a DISMISS button, and it
does not disappear on a timer. It appears without stealing focus; clicking a
task lets the Player select it and press C to mark it completed, like the
Tasks window.
"""

import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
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

    def __init__(self):
        super().__init__()
        self.task_rows: list[QPushButton] = []
        self._completion_callback = None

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

        self.content_area = QFrame()
        self.content_layout = QVBoxLayout(self.content_area)
        self.content_layout.setContentsMargins(24, 0, 24, 0)
        self.content_layout.setSpacing(8)

        self._task_group = QButtonGroup(self)
        self._task_group.setExclusive(True)

        self.container_layout.addWidget(self.header_frame)
        self.container_layout.addStretch()
        self.container_layout.addWidget(self.content_area)
        self.hint_label = QLabel(tr("Select a task, then press C to mark it completed"))
        self.hint_label.setObjectName("notifHint")
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.container_layout.addSpacing(4)
        self.container_layout.addWidget(self.hint_label)
        self.container_layout.addStretch()

        button_layout = QHBoxLayout()
        button_layout.addStretch()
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
    def _normalize_task(item) -> tuple[str, str]:
        """Return ``(key, title)`` for a task dict or legacy title string."""
        if isinstance(item, dict):
            title = str(item.get("title") or "")
            key = str(item.get("id") or title)
            return key, title
        title = str(item)
        return title, title

    def display_message(self, message: list) -> None:
        entries = [
            self._normalize_task(item)
            for item in (message or [])
            if item is not None
        ]
        entries = [(key, title) for key, title in entries if title.strip()]
        if not entries:
            return

        self.refresh_theme()
        while self.content_layout.count():
            item = self.content_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                self._task_group.removeButton(widget)
                widget.deleteLater()
        self.task_rows = []

        for key, title in entries:
            row = QPushButton(title)
            # Task titles are literal text; never render one as HTML.
            row.setObjectName("taskRow")
            row.setCheckable(True)
            row.setAutoDefault(False)
            row.setDefault(False)
            row.setCursor(Qt.CursorShape.PointingHandCursor)
            row.setToolTip(tr("Select this task"))
            row.task_key = key
            row.task_title = title
            self._task_group.addButton(row)
            self.task_rows.append(row)
            self.content_layout.addWidget(row)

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
        self.content_layout.removeWidget(row)
        row.deleteLater()
        if self.task_rows:
            # Keep the next task ready for another C press.
            self.task_rows[0].setChecked(True)
        if not self.task_rows:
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
