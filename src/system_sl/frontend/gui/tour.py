"""First-run guided tour: a dimmed spotlight walk over the app's features.

Everything renders *inside* the main window: a mouse-transparent overlay
dims the window with a cut-out around the featured widget (theme-coloured
border), and the tour card is a plain child widget floating beside it.
No top-level windows are created, so the tour never appears as separate
black OS windows or steals focus from the app.

Shown once on first launch (``guided_tour_completed`` QSettings key),
replayable from Settings. ``SYSTEM_SL_NO_TOUR=1`` suppresses the launch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSettings, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

log = logging.getLogger(__name__)

TOUR_COMPLETED_KEY = "guided_tour_completed"
_SETTINGS_ORG = "system-sl"
_SETTINGS_APP = "AppConfig"


def tour_completed() -> bool:
    settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
    return bool(settings.value(TOUR_COMPLETED_KEY, False, type=bool))


def mark_tour_completed() -> None:
    settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
    settings.setValue(TOUR_COMPLETED_KEY, True)
    settings.sync()


@dataclass
class TourStep:
    title: str
    text: str
    # Returns the widget to spotlight (window-local rect), or None to dim
    # the whole window and centre the card.
    target: Callable[[], QWidget | None]
    # Optional navigation run before highlighting (e.g. open a tab page).
    navigate: Callable[[], None] | None = None


def _theme_color(key: str, fallback: str) -> QColor:
    try:
        from system_sl.frontend.gui.theme import get_current_theme_tokens

        return QColor(get_current_theme_tokens().get(key, fallback))
    except Exception:
        return QColor(fallback)


class _SpotlightOverlay(QWidget):
    """Child of the main window: dims everything outside the target rect."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self._target: QRect | None = None
        self.hide()

    def set_target(self, rect: QRect | None) -> None:
        self._target = rect
        self.update()

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRect(self.rect())
        if self._target is not None and not self._target.isEmpty():
            path.addRoundedRect(self._target, 8, 8)
            painter.fillPath(path, QColor(0, 0, 0, 150))
            pen = QPen(_theme_color("sys_color_primary", "#ffd700"))
            pen.setWidth(2)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(self._target, 8, 8)
        else:
            painter.fillPath(path, QColor(0, 0, 0, 150))
        painter.end()
        super().paintEvent(event)


class GuidedTour(QObject):
    """Spotlight controller: overlay + card, both children of the main window."""

    def __init__(self, window: QWidget, steps: list[TourStep]):
        super().__init__(window)
        self._window = window
        self._steps = list(steps)
        self._index = -1
        self._finished = False
        self._current_target: QWidget | None = None

        self._overlay = _SpotlightOverlay(window)

        self.card = QWidget(window)
        self.card.setObjectName("tourCard")
        self.card.setWindowTitle("Guided tour")
        layout = QVBoxLayout(self.card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = QLabel("")
        layout.addWidget(self.title_label)

        self.body_label = QLabel("")
        self.body_label.setWordWrap(True)
        self.body_label.setMinimumWidth(300)
        self.body_label.setMaximumWidth(340)
        self.body_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        layout.addWidget(self.body_label)

        self.counter_label = QLabel("")
        layout.addWidget(self.counter_label)

        buttons = QHBoxLayout()
        self.skip_button = QPushButton("Skip tour")
        self.skip_button.clicked.connect(self.finish)
        buttons.addWidget(self.skip_button)
        buttons.addStretch(1)
        self.back_button = QPushButton("Back")
        self.back_button.clicked.connect(self.back)
        buttons.addWidget(self.back_button)
        self.next_button = QPushButton("Next")
        self.next_button.clicked.connect(self.next)
        buttons.addWidget(self.next_button)
        layout.addLayout(buttons)
        self._apply_theme()
        self.card.hide()

    # -- theme ----------------------------------------------------------
    def _apply_theme(self) -> None:
        try:
            from system_sl.frontend.gui.theme import get_current_theme_tokens

            tokens = get_current_theme_tokens()
        except Exception:
            tokens = {}
        bg = tokens.get("sys_color_surface_raised", "#111827")
        border = tokens.get("sys_color_border", "#334155")
        primary = tokens.get("sys_color_primary", "#ffd700")
        text = tokens.get("sys_color_text_main", "#e2e8f0")
        muted = tokens.get("sys_color_text_secondary", "#94a3b8")
        # Scope to the card itself: a bare QWidget selector would also
        # border every label/button inside it.
        self.card.setStyleSheet(
            f"QWidget#tourCard {{ background: {bg}; border: 1px solid {border}; "
            f"border-radius: 8px; color: {text}; }}"
        )
        self.title_label.setStyleSheet(
            f"font-weight: bold; font-size: 14px; color: {primary}; background: transparent;"
        )
        self.body_label.setStyleSheet(f"color: {text}; background: transparent;")
        self.counter_label.setStyleSheet(
            f"color: {muted}; font-size: 11px; background: transparent;"
        )

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        self._index = -1
        self._finished = False
        self._window.installEventFilter(self)
        self._window.raise_()
        self._window.activateWindow()
        self.next()

    def finish(self) -> None:
        if not self._finished:
            self._finished = True
            mark_tour_completed()
        try:
            self._window.removeEventFilter(self)
        except Exception:
            pass
        self._overlay.hide()
        self.card.hide()
        self._overlay.deleteLater()
        self.card.deleteLater()

    def next(self) -> None:
        if self._index + 1 >= len(self._steps):
            self.finish()
            return
        self._index += 1
        self._show_step(self._index)

    def back(self) -> None:
        if self._index <= 0:
            return
        self._index -= 1
        self._show_step(self._index)

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is self._window and event.type() == QEvent.Type.Resize:
            self._place_current()
        return super().eventFilter(watched, event)

    # -- rendering ------------------------------------------------------
    def _show_step(self, index: int) -> None:
        step = self._steps[index]
        if step.navigate is not None:
            try:
                step.navigate()
            except Exception:
                log.debug("tour navigation failed", exc_info=True)
        self.title_label.setText(step.title)
        self.body_label.setText(step.text)
        self.counter_label.setText(f"Step {index + 1} of {len(self._steps)}")
        self.back_button.setEnabled(index > 0)
        self.next_button.setText("Finish" if index == len(self._steps) - 1 else "Next")

        target = None
        try:
            target = step.target()
        except Exception:
            log.debug("tour target lookup failed", exc_info=True)
        self._current_target = target
        self._apply_theme()
        self._overlay.setGeometry(self._window.rect())
        self._overlay.show()
        self.card.show()
        self._place_current()
        self._overlay.raise_()
        self.card.raise_()

    def _place_current(self) -> None:
        if self._finished or self._index < 0:
            return
        self._overlay.setGeometry(self._window.rect())
        self.card.adjustSize()
        rect = self._target_local_rect()
        if rect is None:
            self._overlay.set_target(None)
            self._place_card_centered()
            return
        self._overlay.set_target(rect.adjusted(-5, -5, 5, 5))
        self._place_card_near(rect)

    def _target_local_rect(self) -> QRect | None:
        """Target widget's rect in main-window coordinates, clipped to it."""
        target = self._current_target
        if target is None or not target.isVisible():
            return None
        try:
            top_left = self._window.mapFromGlobal(target.mapToGlobal(QPoint(0, 0)))
        except Exception:
            return None
        local = QRect(top_left, target.size()).intersected(self._window.rect())
        if local.width() < 24 or local.height() < 18:
            return None
        return local

    def _place_card_centered(self) -> None:
        win_rect = self._window.rect()
        x = win_rect.x() + max(8, (win_rect.width() - self.card.width()) // 2)
        y = win_rect.y() + max(8, (win_rect.height() - self.card.height()) // 2)
        self.card.move(x, y)

    def _place_card_near(self, rect: QRect) -> None:
        win_rect = self._window.rect()
        cw, ch = self.card.width(), self.card.height()
        x, y = rect.x(), rect.bottom() + 14
        if y + ch > win_rect.bottom() - 8:
            y = rect.top() - ch - 14
        if y < win_rect.top() + 8:
            # Target is taller than the space above/below: go beside it.
            x = rect.right() + 14
            y = rect.y()
            if x + cw > win_rect.right() - 8:
                x = rect.left() - cw - 14
        x = min(max(x, win_rect.left() + 8), max(win_rect.left() + 8, win_rect.right() - cw - 8))
        y = min(max(y, win_rect.top() + 8), max(win_rect.top() + 8, win_rect.bottom() - ch - 8))
        self.card.move(x, y)
