"""Restrained desktop motion helpers with reduced-motion and offscreen guards.

All animations are short (150-200ms, ``QEasingCurve.OutCubic``) and are
short-circuited when running offscreen, when the OS requests reduced motion,
or when the in-app "Reduce motion" preference is enabled.
"""

from __future__ import annotations

import os

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPropertyAnimation,
    QSettings,
    QTimer,
    Qt,
    QObject,
)
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsOpacityEffect,
    QLabel,
    QWidget,
)

REDUCE_MOTION_KEY = "reduce_motion"
DEFAULT_DURATION_MS = 180
_TOAST_OBJECT_NAME = "appToast"


def motion_enabled(settings: QSettings | None = None) -> bool:
    """False when animations should be skipped entirely."""
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return False
    if os.environ.get("SYSTEM_SL_REDUCE_MOTION", "") == "1":
        return False
    app = QApplication.instance()
    if app is not None:
        hints = app.styleHints()
        if getattr(hints, "reducedMotion", None) is True:
            return False
        if not hints.useHoverEffects():
            return False
    config = settings or QSettings("system-sl", "AppConfig")
    return not bool(config.value(REDUCE_MOTION_KEY, False, type=bool))


def animate_property(
    target: QObject,
    property_name: bytes | str,
    end_value,
    duration_ms: int = DEFAULT_DURATION_MS,
    on_finished=None,
) -> QPropertyAnimation | None:
    """Animate a Qt property, or set it immediately when motion is disabled."""
    if not motion_enabled():
        name = (
            property_name.decode("utf-8")
            if isinstance(property_name, bytes)
            else property_name
        )
        target.setProperty(name, end_value)
        if on_finished is not None:
            on_finished()
        return None
    animation = QPropertyAnimation(target, property_name)
    animation.setDuration(duration_ms)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.setEndValue(end_value)
    if on_finished is not None:
        animation.finished.connect(on_finished)
    animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
    return animation


def animate_width(
    widget: QWidget, end_width: int, on_finished=None, duration_ms: int = DEFAULT_DURATION_MS
) -> None:
    """Smoothly resize a sidebar-like widget, or apply immediately."""
    if not motion_enabled():
        widget.setMinimumWidth(end_width)
        widget.setMaximumWidth(end_width)
        if on_finished is not None:
            on_finished()
        return
    start = widget.width()
    group = QParallelAnimationGroup()
    for prop in (b"minimumWidth", b"maximumWidth"):
        animation = QPropertyAnimation(widget, prop)
        animation.setDuration(duration_ms)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.setStartValue(start)
        animation.setEndValue(end_width)
        group.addAnimation(animation)
    if on_finished is not None:
        group.finished.connect(on_finished)
    group.start(QParallelAnimationGroup.DeletionPolicy.DeleteWhenStopped)


def fade_in(widget: QWidget, duration_ms: int = DEFAULT_DURATION_MS) -> None:
    """Subtle opacity fade-in for an active pane or newly shown widget."""
    if not motion_enabled():
        return
    effect = QGraphicsOpacityEffect(widget)
    widget.setGraphicsEffect(effect)
    effect.setOpacity(0.0)

    def _cleanup():
        widget.setGraphicsEffect(None)

    animation = QPropertyAnimation(effect, b"opacity")
    animation.setDuration(duration_ms)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.setEndValue(1.0)
    animation.finished.connect(_cleanup)
    animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)


class ToastLabel(QLabel):
    """Non-blocking, self-dismissing status pill anchored to a parent widget."""

    def __init__(self, parent: QWidget, duration_ms: int = 2200):
        super().__init__(parent)
        self.setObjectName(_TOAST_OBJECT_NAME)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._duration_ms = duration_ms
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)

    def show_message(self, message: str) -> None:
        from system_sl.frontend.gui.theme import derive_tokens, get_current_theme_tokens

        t = derive_tokens(get_current_theme_tokens())
        self.setText(message)
        self.adjustSize()
        self.setStyleSheet(
            f"QLabel#{_TOAST_OBJECT_NAME} {{"
            f" background-color: {t['sys_color_surface_raised']};"
            f" color: {t['sys_color_text_main']};"
            f" border: 1px solid {t['sys_color_border_hairline']};"
            f" border-radius: {t['radius_pill']};"
            " padding: 7px 16px; font-size: 12px; font-weight: 500; }"
        )
        parent = self.parentWidget()
        if parent is not None:
            x = max(8, (parent.width() - self.width()) // 2)
            y = max(8, parent.height() - self.height() - 24)
            self.move(x, y)
        self.show()
        self.raise_()
        if motion_enabled():
            self.setWindowOpacity(0.0)
            animate_property(self, b"windowOpacity", 1.0, 160)
        self._timer.start(self._duration_ms)

    def dismiss(self) -> None:
        if motion_enabled():
            animate_property(self, b"windowOpacity", 0.0, 140, self.hide)
        else:
            self.hide()


def show_toast(parent: QWidget, message: str, duration_ms: int = 2200) -> ToastLabel:
    """Show a lightweight toast on ``parent``, reusing the existing one."""
    toast = parent.findChild(ToastLabel, _TOAST_OBJECT_NAME)
    if toast is None:
        toast = ToastLabel(parent, duration_ms=duration_ms)
    toast.show_message(message)
    return toast
