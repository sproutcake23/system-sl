"""Small non-modal, auto-dismissing status toasts for the GUI."""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QWidget

from system_sl.frontend.gui.theme import get_current_theme_tokens


class _SavedToast(QFrame):
    """Frameless confirmation shown briefly near the parent window."""

    def __init__(self, anchor: QWidget, message: str, duration_ms: int = 2200):
        super().__init__(anchor)
        self.setWindowFlags(
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("settingsSavedToast")

        tokens = get_current_theme_tokens()
        success = tokens.get("sys_color_success", "#15803d")
        surface = tokens.get("sys_color_surface_raised", "#eef2f7")
        border = tokens.get("sys_color_border", "#cbd5e1")
        text = tokens.get("sys_color_text_main", "#0b1220")
        self.setStyleSheet(
            f"#settingsSavedToast {{ background: {surface}; color: {text}; "
            f"border: 1px solid {border}; border-radius: 8px; }}"
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 9, 14, 9)
        layout.setSpacing(8)
        check = QLabel("✓")
        check.setStyleSheet(f"color: {success}; font-weight: bold; font-size: 14px;")
        layout.addWidget(check)
        layout.addWidget(QLabel(message))
        self.adjustSize()

        geo = anchor.geometry()
        pos = anchor.mapToGlobal(
            QPoint(
                max(12, geo.width() - self.width() - 24),
                max(12, geo.height() - self.height() - 24),
            )
        )
        self.move(pos)
        QTimer.singleShot(duration_ms, self.close)
        self.show()


def show_saved_toast(widget: QWidget, message: str = "Settings saved") -> _SavedToast:
    """Pop up a brief, non-blocking 'Settings saved' box near the app window."""
    return _SavedToast(widget.window() or widget, message)
