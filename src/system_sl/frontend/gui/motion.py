"""Restrained desktop motion helpers with reduced-motion and offscreen guards.

All animations are short (150-200ms, ``QEasingCurve.OutCubic``) and are
short-circuited when running offscreen, when the OS requests reduced motion,
or when the in-app "Reduce motion" preference is enabled.

Qt animations created without a parent or a retained Python reference can be
garbage-collected before ``finished`` fires, leaving effects (such as a
``QGraphicsOpacityEffect`` at opacity 0.0) stuck on the widget. Every animation
here is parented to its target *and* tracked in ``_ACTIVE_ANIMATIONS`` until it
finishes; ``animate_width`` also arms a safety fallback timer so geometry can
never remain mid-transition.
"""

from __future__ import annotations

import os

try:
    import shiboken6
except Exception:  # pragma: no cover - shiboken6 may be missing in some envs
    shiboken6 = None

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QParallelAnimationGroup,
    QPropertyAnimation,
    QSettings,
    QTimer,
    Qt,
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

# Strong references to running animations (keyed by target object id).
_ACTIVE_ANIMATIONS: set[QObject] = set()
_TARGET_ANIMATIONS: dict[int, set[QObject]] = {}


def _cancel_for_target(target: QObject) -> None:
    for existing in list(_TARGET_ANIMATIONS.get(id(target), ())):
        try:
            existing.stop()
        except RuntimeError:
            pass
        _forget(existing)


def _forget(animation: QObject) -> None:
    _ACTIVE_ANIMATIONS.discard(animation)
    for key in list(_TARGET_ANIMATIONS):
        group = _TARGET_ANIMATIONS.get(key)
        if group is None:
            continue
        group.discard(animation)
        if not group:
            _TARGET_ANIMATIONS.pop(key, None)
    # Disarm any safety fallback timer tied to this animation; leaving it
    # armed makes it fire after a DeleteWhenStopped animation is gone.
    try:
        fallback = getattr(animation, "_fallback_timer", None)
    except RuntimeError:
        fallback = None
    if fallback is not None and (shiboken6 is None or shiboken6.isValid(fallback)):
        fallback.stop()
    if shiboken6 is not None and not shiboken6.isValid(animation):
        return
    # Children of a QParallelAnimationGroup are tracked with their target widget.
    parent = animation.parent()
    if isinstance(parent, QParallelAnimationGroup):
        _forget(parent)


def _track(animation: QObject, target: QObject, on_finished=None) -> None:
    """Cancel prior animations on ``target`` and keep this one alive."""
    _cancel_for_target(target)
    _ACTIVE_ANIMATIONS.add(animation)
    _TARGET_ANIMATIONS.setdefault(id(target), set()).add(animation)

    def _done() -> None:
        _forget(animation)
        if on_finished is not None:
            on_finished()

    animation.finished.connect(_done)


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
    animation = QPropertyAnimation(target, property_name, target)
    animation.setDuration(duration_ms)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.setEndValue(end_value)
    _track(animation, target, on_finished)
    animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
    return animation


def animate_width(
    widget: QWidget,
    end_width: int,
    on_finished=None,
    duration_ms: int = DEFAULT_DURATION_MS,
) -> None:
    """Smoothly resize a sidebar-like widget, or apply immediately."""
    applied = False

    def _apply_final() -> None:
        nonlocal applied
        if applied:
            return
        # Guard against deleted widget
        if shiboken6 is not None and not shiboken6.isValid(widget):
            return
        try:
            widget.setMinimumWidth(end_width)
            widget.setMaximumWidth(end_width)
        except RuntimeError:
            return
        applied = True
        if on_finished is not None:
            on_finished()

    if not motion_enabled():
        _apply_final()
        return

    start = widget.width()
    group = QParallelAnimationGroup(widget)
    for prop in (b"minimumWidth", b"maximumWidth"):
        animation = QPropertyAnimation(widget, prop, group)
        animation.setDuration(duration_ms)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.setStartValue(start)
        animation.setEndValue(end_width)
        group.addAnimation(animation)
    # Safety net: even if Qt drops the animation or the event loop stalls,
    # the widget always reaches its exact target geometry. The timer is
    # disarmed by _forget() when the animation finishes or is cancelled.
    fallback = QTimer(widget)
    fallback.setSingleShot(True)
    group._fallback_timer = fallback  # noqa: SLF001 - tracked for _forget()

    def _fallback_callback() -> None:
        # Check if group is still valid before stopping
        if shiboken6 is not None and not shiboken6.isValid(group):
            _apply_final()
            return
        try:
            group.stop()
        except RuntimeError:
            pass
        _apply_final()

    fallback.timeout.connect(_fallback_callback)
    _track(group, widget, _apply_final)
    group.start(QParallelAnimationGroup.DeletionPolicy.DeleteWhenStopped)
    fallback.start(duration_ms + 150)


def fade_in(widget: QWidget, duration_ms: int = DEFAULT_DURATION_MS) -> None:
    """Subtle opacity fade-in with guaranteed cleanup of the opacity effect."""
    if not motion_enabled():
        return
    effect = QGraphicsOpacityEffect(widget)
    widget.setGraphicsEffect(effect)
    effect.setOpacity(0.0)
    finished = False

    def _cleanup() -> None:
        nonlocal finished
        if finished:
            return
        # Guard against deleted widget
        if shiboken6 is not None and not shiboken6.isValid(widget):
            finished = True
            return
        finished = True
        # Never leave a partially transparent effect on a content pane.
        try:
            effect.setOpacity(1.0)
            widget.setGraphicsEffect(None)
        except RuntimeError:
            pass

    animation = QPropertyAnimation(effect, b"opacity", widget)
    animation.setDuration(duration_ms)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.setEndValue(1.0)
    fallback = QTimer(widget)
    fallback.setSingleShot(True)
    animation._fallback_timer = fallback  # noqa: SLF001 - tracked for _forget()
    fallback.timeout.connect(_cleanup)
    _track(animation, widget, _cleanup)
    animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
    fallback.start(duration_ms + 150)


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
        else:
            self.setWindowOpacity(1.0)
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
