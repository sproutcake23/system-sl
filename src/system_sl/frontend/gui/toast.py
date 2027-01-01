"""Compact, non-modal corner notifications for THE SYSTEM.

When the owning window is visible (not hidden to tray or minimized), toasts
render *inside* that window in a bottom-right overlay stack rather than
spawning separate OS windows. When no host window is visible, a toast falls
back to a small frameless corner tool window anchored to
``screen.availableGeometry()``.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.theme import get_current_theme_tokens

_MAX_VISIBLE_TOASTS = 4
_TOAST_WIDTH = 320
_EDGE_MARGIN = 14
_STACK_GAP = 6

_DEFAULT_DURATIONS = {
    "info": 3500,
    "success": 2800,
    "warning": 6000,
    "error": 8000,
}

_LEVEL_GLYPHS = {
    "info": "i",
    "success": "+",
    "warning": "!",
    "error": "x",
}


def _accent_for(level: str, tokens: dict) -> str:
    if level == "success":
        return tokens.get("sys_color_success", "#22c55e")
    if level == "warning":
        return tokens.get("sys_color_warning", "#f59e0b")
    if level == "error":
        return tokens.get("sys_color_alert", "#ef4444")
    return tokens.get("sys_color_primary", "#1fe0ff")


def _host_is_visible(host: QWidget | None) -> bool:
    if host is None:
        return False
    return bool(host.isVisible() and not host.isMinimized())


class NotificationToast(QFrame):
    """A single compact themed toast card."""

    closed = Signal(object)

    def __init__(
        self,
        message: str,
        *,
        level: str = "info",
        title: str = "",
        duration_ms: int | None = None,
        action_text: str = "",
        on_action: Callable[[], None] | None = None,
        parent: QWidget | None = None,
        floating: bool = False,
    ) -> None:
        super().__init__(parent)
        self._level = level if level in _LEVEL_GLYPHS else "info"
        self._floating = floating
        self._closing = False
        self._on_action = on_action
        self._message = message

        if floating:
            self.setWindowFlags(
                Qt.WindowType.ToolTip
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self.setObjectName("settingsSavedToast")
        self.setFixedWidth(_TOAST_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)

        root = QHBoxLayout(self)
        root.setContentsMargins(10, 8, 8, 8)
        root.setSpacing(8)

        self.glyph_label = QLabel(_LEVEL_GLYPHS[self._level])
        self.glyph_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        self.glyph_label.setFixedWidth(16)
        root.addWidget(self.glyph_label)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(2)

        self.title_label = QLabel(title)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        body.addWidget(self.title_label)
        self.title_label.setVisible(bool(title))

        self.message_label = QLabel(message)
        self.message_label.setTextFormat(Qt.TextFormat.PlainText)
        self.message_label.setWordWrap(True)
        self.message_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        body.addWidget(self.message_label)

        if action_text and on_action is not None:
            action_btn = QPushButton(action_text)
            action_btn.setObjectName("toastActionBtn")
            action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            action_btn.clicked.connect(self._handle_action)
            body.addWidget(action_btn, alignment=Qt.AlignmentFlag.AlignLeft)
            self.action_button = action_btn
        else:
            self.action_button = None

        root.addLayout(body, stretch=1)

        self.close_button = QPushButton("×")
        self.close_button.setObjectName("toastCloseBtn")
        self.close_button.setFixedSize(20, 20)
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setToolTip("Dismiss")
        self.close_button.clicked.connect(self.dismiss)
        root.addWidget(self.close_button, alignment=Qt.AlignmentFlag.AlignTop)

        self.refresh_theme()

        timeout = (
            _DEFAULT_DURATIONS.get(self._level, 3500)
            if duration_ms is None
            else duration_ms
        )
        self._timer: QTimer | None = None
        if timeout and timeout > 0:
            self._timer = QTimer(self)
            self._timer.setSingleShot(True)
            self._timer.timeout.connect(self.dismiss)
            self._timer.start(timeout)

    def refresh_theme(self, tokens: dict | None = None) -> None:
        tokens = tokens or get_current_theme_tokens()
        accent = _accent_for(self._level, tokens)
        surface = tokens.get("sys_color_surface_raised", "#0e1626")
        border = tokens.get("sys_color_border", "#2b394f")
        text = tokens.get("sys_color_text_main", "#e6eef9")
        secondary = tokens.get("sys_color_text_secondary", "#9ab0cc")
        self.setStyleSheet(
            f"#settingsSavedToast {{ background: {surface}; color: {text}; "
            f"border: 1px solid {border}; border-left: 3px solid {accent}; "
            "border-radius: 7px; }"
            f"#settingsSavedToast QLabel {{ color: {text}; font-size: 11px; "
            "background: transparent; border: none; }"
            f"#toastCloseBtn {{ background: transparent; border: none; "
            f"color: {secondary}; font-size: 14px; padding: 0px; }}"
            f"#toastCloseBtn:hover {{ color: {text}; }}"
            f"#toastActionBtn {{ background: transparent; border: 1px solid {accent}; "
            f"color: {accent}; border-radius: 4px; padding: 2px 8px; "
            "font-size: 10px; font-weight: 700; margin-top: 2px; }"
        )
        self.glyph_label.setStyleSheet(
            f"color: {accent}; font-weight: bold; font-size: 13px; "
            "background: transparent; border: none;"
        )
        self.title_label.setStyleSheet(
            f"color: {text}; font-weight: 700; font-size: 11px; "
            "background: transparent; border: none;"
        )
        self.message_label.setStyleSheet(
            f"color: {secondary if self.title_label.text() else text}; "
            "font-size: 11px; background: transparent; border: none;"
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 9, 14, 9)
        layout.setSpacing(8)
        check = QLabel("Saved")
        success = _accent_for("success", tokens)
        check.setStyleSheet(f"color: {success}; font-weight: bold; font-size: 11px;")
        layout.addWidget(check)
        layout.addWidget(QLabel(self._message))
        self.adjustSize()

    def dismiss(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._timer is not None:
            self._timer.stop()
        self.closed.emit(self)
        self.close()
        if not self._floating:
            self.deleteLater()

    def _handle_action(self) -> None:
        callback = self._on_action
        self.dismiss()
        if callback is not None:
            callback()


class UpdateProgressCard(QFrame):
    """A persistent bottom-right card for an in-progress app update."""

    closed = Signal(object)

    def __init__(
        self,
        title: str,
        status: str,
        *,
        parent: QWidget | None = None,
        floating: bool = False,
    ) -> None:
        super().__init__(parent)
        self._floating = floating
        self._closing = False
        self._on_layout_changed: Callable[[], None] | None = None

        if floating:
            self.setWindowFlags(
                Qt.WindowType.Tool
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self.setObjectName("updateProgressCard")
        self.setFixedWidth(_TOAST_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 9, 12, 10)
        root.setSpacing(4)

        self.title_label = QLabel(title)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        root.addWidget(self.title_label)

        self.status_label = QLabel(status)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        root.addWidget(self.status_label)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.setRange(0, 0)
        root.addWidget(self.progress)

        self.refresh_theme()

    def set_status(self, text: str, *, indeterminate: bool = True) -> None:
        self.status_label.setText(text)
        if indeterminate:
            self.progress.setRange(0, 0)
        self._relayout()

    def set_bytes(self, done: int, total: int) -> None:
        done = max(0, int(done))
        total = max(0, int(total))
        if total > 0:
            self.progress.setRange(0, 100)
            pct = max(0, min(100, int(done * 100 / total)))
            self.progress.setValue(pct)
            text = (
                f"Downloading update… {done / (1024 * 1024):.1f} / "
                f"{total / (1024 * 1024):.1f} MB"
            )
        else:
            self.progress.setRange(0, 0)
            text = f"Downloading update… {done / (1024 * 1024):.1f} MB"
        self.status_label.setText(text)
        self._relayout()

    def set_progress(self, percent: int) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(max(0, min(100, int(percent))))
        self._relayout()

    def _relayout(self) -> None:
        self.adjustSize()
        if self._on_layout_changed is not None:
            self._on_layout_changed()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        tokens = tokens or get_current_theme_tokens()
        surface = tokens.get("sys_color_surface_raised", "#0e1626")
        border = tokens.get("sys_color_border", "#2b394f")
        primary = tokens.get("sys_color_primary", "#1fe0ff")
        text = tokens.get("sys_color_text_main", "#e6eef9")
        secondary = tokens.get("sys_color_text_secondary", "#9ab0cc")
        self.setStyleSheet(
            f"#updateProgressCard {{ background: {surface}; "
            f"border: 1px solid {border}; border-left: 3px solid {primary}; "
            "border-radius: 7px; }"
            f"#updateProgressCard QLabel {{ color: {text}; font-size: 11px; "
            "background: transparent; border: none; }"
            f"QProgressBar {{ background: {border}; border: none; "
            "border-radius: 2px; }"
            f"QProgressBar::chunk {{ background: {primary}; border-radius: 2px; }}"
        )
        self.title_label.setStyleSheet(
            f"color: {text}; font-weight: 700; font-size: 11px; "
            "background: transparent; border: none;"
        )
        self.status_label.setStyleSheet(
            f"color: {secondary}; font-size: 10px; "
            "background: transparent; border: none;"
        )

    def dismiss(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.closed.emit(self)
        self.close()
        if not self._floating:
            self.deleteLater()


class CornerOverlayHost(QObject):
    """Positions compact toasts and progress cards inside a host window's bottom-right corner."""

    def __init__(self, host: QWidget) -> None:
        super().__init__(host)
        self._host = host
        self._toasts: list[NotificationToast] = []
        self._aux_widget: QWidget | None = None
        host.installEventFilter(self)

    def set_aux_widget(self, widget: QWidget | None) -> None:
        """Attach a sibling corner widget (e.g. ``BackgroundTasksWidget``) stacked above toasts."""
        self._aux_widget = widget
        if widget is not None:
            widget.setParent(self._host)
        self.reposition()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self._host and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
        ):
            self.reposition()
        return super().eventFilter(obj, event)

    def add_toast(self, toast: NotificationToast) -> None:
        toast.setParent(self._host)
        toast.closed.connect(self._on_toast_closed)
        if hasattr(toast, "_on_layout_changed"):
            toast._on_layout_changed = self.reposition
        self._toasts.append(toast)
        while len(self._toasts) > _MAX_VISIBLE_TOASTS:
            oldest = self._toasts.pop(0)
            oldest.dismiss()
        toast.adjustSize()
        toast.show()
        toast.raise_()
        self.reposition()

    def toasts(self) -> list[NotificationToast]:
        return list(self._toasts)

    def _on_toast_closed(self, toast: object) -> None:
        if toast in self._toasts:
            self._toasts.remove(toast)  # type: ignore[arg-type]
        self.reposition()

    def reposition(self) -> None:
        width = self._host.width()
        height = self._host.height()
        if width <= 0 or height <= 0:
            return
        bottom_y = height - _EDGE_MARGIN
        for toast in reversed(self._toasts):
            if not toast.isVisible():
                continue
            toast.adjustSize()
            tw = toast.width()
            th = toast.sizeHint().height()
            x = max(_EDGE_MARGIN, width - tw - _EDGE_MARGIN)
            y = max(_EDGE_MARGIN, bottom_y - th)
            toast.move(x, y)
            toast.raise_()
            bottom_y = y - _STACK_GAP

        aux = self._aux_widget
        if aux is not None and aux.isVisible():
            aux.adjustSize()
            aw = aux.width()
            ah = aux.sizeHint().height()
            x = max(_EDGE_MARGIN, width - aw - _EDGE_MARGIN)
            y = max(_EDGE_MARGIN, bottom_y - ah)
            aux.move(x, y)
            aux.raise_()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        for toast in list(self._toasts):
            toast.refresh_theme(tokens)
        if self._aux_widget is not None and hasattr(self._aux_widget, "refresh_theme"):
            self._aux_widget.refresh_theme(tokens)


class CenterOverlayHost(QObject):
    """Keeps a reminder card centered inside its visible application window."""

    def __init__(self, host: QWidget) -> None:
        super().__init__(host)
        self._host = host
        self._toasts: list[NotificationToast] = []
        host.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self._host and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
        ):
            self.reposition()
        return super().eventFilter(obj, event)

    def add_toast(self, toast: NotificationToast) -> None:
        toast.setParent(self._host)
        toast.closed.connect(self._on_toast_closed)
        self._toasts.append(toast)
        toast.adjustSize()
        toast.show()
        self.reposition()

    def _on_toast_closed(self, toast: object) -> None:
        if toast in self._toasts:
            self._toasts.remove(toast)  # type: ignore[arg-type]

    def reposition(self) -> None:
        for toast in self._toasts:
            if not toast.isVisible():
                continue
            toast.adjustSize()
            toast.move(
                max(0, (self._host.width() - toast.width()) // 2),
                max(0, (self._host.height() - toast.height()) // 2),
            )
            toast.raise_()


_hosts: dict[int, CornerOverlayHost] = {}
_center_hosts: dict[int, CenterOverlayHost] = {}
_floating_toasts: list[NotificationToast] = []


def get_corner_overlay(widget: QWidget) -> CornerOverlayHost:
    """Return (creating if needed) the ``CornerOverlayHost`` for ``widget``'s top-level window."""
    host = widget.window() or widget
    key = id(host)
    overlay = _hosts.get(key)
    if overlay is None or overlay._host is not host:
        overlay = CornerOverlayHost(host)
        _hosts[key] = overlay
        host.destroyed.connect(lambda _obj=None, k=key: _hosts.pop(k, None))
    return overlay


def show_center_toast(
    widget: QWidget | None,
    message: str,
    *,
    level: str = "info",
    title: str = "",
    duration_ms: int | None = None,
    action_text: str = "",
    on_action: Callable[[], None] | None = None,
) -> NotificationToast:
    """Show a compact card centered in the app or on the active display."""
    host = (widget.window() or widget) if widget is not None else None
    if _host_is_visible(host):
        assert host is not None
        key = id(host)
        overlay = _center_hosts.get(key)
        if overlay is None or overlay._host is not host:
            overlay = CenterOverlayHost(host)
            _center_hosts[key] = overlay
            host.destroyed.connect(lambda _obj=None, k=key: _center_hosts.pop(k, None))
        toast = NotificationToast(
            message,
            level=level,
            title=title,
            duration_ms=duration_ms,
            action_text=action_text,
            on_action=on_action,
            parent=host,
        )
        overlay.add_toast(toast)
        return toast

    toast = NotificationToast(
        message,
        level=level,
        title=title,
        duration_ms=duration_ms,
        action_text=action_text,
        on_action=on_action,
        parent=None,
        floating=True,
    )
    toast.closed.connect(_on_floating_closed)
    _floating_toasts.append(toast)
    screen = host.screen() if host is not None else None
    screen = screen or QGuiApplication.primaryScreen()
    if screen is not None:
        geo = screen.availableGeometry()
        toast.adjustSize()
        toast.move(
            geo.x() + max(0, (geo.width() - toast.width()) // 2),
            geo.y() + max(0, (geo.height() - toast.height()) // 2),
        )
    toast.show()
    return toast


def _position_floating_toasts() -> None:
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return
    geo = screen.availableGeometry()
    bottom_y = geo.y() + geo.height() - _EDGE_MARGIN
    for toast in reversed(_floating_toasts):
        toast.adjustSize()
        x = geo.x() + max(_EDGE_MARGIN, geo.width() - toast.width() - _EDGE_MARGIN)
        y = geo.y() + max(_EDGE_MARGIN, bottom_y - geo.y() - toast.sizeHint().height())
        toast.move(QPoint(x, y))
        bottom_y = y - _STACK_GAP


def _on_floating_closed(toast: object) -> None:
    if toast in _floating_toasts:
        _floating_toasts.remove(toast)  # type: ignore[arg-type]
    _position_floating_toasts()


def show_progress_toast(
    widget: QWidget | None,
    title: str,
    status: str,
) -> UpdateProgressCard:
    """Show a persistent bottom-right progress card for an app update."""
    host = (widget.window() or widget) if widget is not None else None
    if _host_is_visible(host):
        assert host is not None
        card = UpdateProgressCard(title, status, parent=host)
        overlay = get_corner_overlay(host)
        card._on_layout_changed = overlay.reposition
        overlay.add_toast(card)
        return card

    card = UpdateProgressCard(title, status, parent=None, floating=True)
    card._on_layout_changed = _position_floating_toasts
    card.closed.connect(_on_floating_closed)
    _floating_toasts.append(card)
    while len(_floating_toasts) > _MAX_VISIBLE_TOASTS:
        oldest = _floating_toasts.pop(0)
        oldest.dismiss()
    card.adjustSize()
    _position_floating_toasts()
    card.show()
    return card


def show_toast(
    widget: QWidget | None,
    message: str,
    *,
    level: str = "info",
    title: str = "",
    duration_ms: int | None = None,
    action_text: str = "",
    on_action: Callable[[], None] | None = None,
) -> NotificationToast:
    """Show a compact corner toast inside ``widget``'s window, or on the screen corner."""
    host = (widget.window() or widget) if widget is not None else None
    if _host_is_visible(host):
        assert host is not None
        toast = NotificationToast(
            message,
            level=level,
            title=title,
            duration_ms=duration_ms,
            action_text=action_text,
            on_action=on_action,
            parent=host,
            floating=False,
        )
        get_corner_overlay(host).add_toast(toast)
        return toast

    toast = NotificationToast(
        message,
        level=level,
        title=title,
        duration_ms=duration_ms,
        action_text=action_text,
        on_action=on_action,
        parent=None,
        floating=True,
    )
    toast.closed.connect(_on_floating_closed)
    _floating_toasts.append(toast)
    while len(_floating_toasts) > _MAX_VISIBLE_TOASTS:
        oldest = _floating_toasts.pop(0)
        oldest.dismiss()
    toast.adjustSize()
    _position_floating_toasts()
    toast.show()
    return toast


def show_saved_toast(widget: QWidget, message: str = "Settings saved") -> NotificationToast:
    """Pop up a brief, non-blocking 'Settings saved' box in the corner."""
    return show_toast(widget, message, level="success", duration_ms=2200)
