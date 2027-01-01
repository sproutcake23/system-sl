"""Painted Glass Black ambient backdrop for the main window canvas.

Drawn with QPainter only (no external images, no translucency window flags, no
new dependencies) so it behaves identically on Wayland, Hyprland, Windows and
the offscreen test platform. The gradient stops, soft specular sheen, fine grid
and luminous frame all derive from the active theme tokens.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import QWidget

from system_sl.frontend.gui.theme import (
    _parse_css_color,
    derive_tokens,
    get_current_theme_tokens,
)

_FRAME_INSET = 8
_FRAME_RADIUS = 14
_GRID_STEP = 24


class AmbientBackdrop(QWidget):
    """Canvas widget that paints a calm ambient gradient and sculpted frame."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("mainCanvas")
        self._tokens = derive_tokens(get_current_theme_tokens())

    def refresh_theme(self, tokens: dict | None = None) -> None:
        self._tokens = derive_tokens(tokens or get_current_theme_tokens())
        self.update()

    def paintEvent(self, _event) -> None:
        t = self._tokens
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect().adjusted(
            _FRAME_INSET, _FRAME_INSET, -_FRAME_INSET, -_FRAME_INSET
        )
        if rect.isEmpty():
            return

        # Base subtle vertical depth gradient (Glass Black ambient_a -> ambient_b).
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0.0, QColor(t["sys_color_ambient_a"]))
        gradient.setColorAt(1.0, QColor(t["sys_color_ambient_b"]))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(gradient)
        painter.drawRoundedRect(rect, _FRAME_RADIUS, _FRAME_RADIUS)

        # Subtle top silver specular sheen (Fey "Morning recap" card feel).
        sheen = QLinearGradient(
            rect.topLeft(), QPointF(rect.left(), rect.top() + rect.height() * 0.35)
        )
        # QColor() cannot parse the rgba() token string; parse it first or the
        # sheen renders as an opaque black gradient over the light backdrop.
        highlight = _parse_css_color(t["sys_color_top_highlight"]) or QColor("#ffffff")
        fade = QColor(highlight)
        fade.setAlpha(0)
        sheen.setColorAt(0.0, highlight)
        sheen.setColorAt(0.4, fade)
        sheen.setColorAt(1.0, fade)
        painter.setBrush(sheen)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, _FRAME_RADIUS, _FRAME_RADIUS)

        # Subtle 24px architectural grid at ~3% alpha, only on the backdrop.
        grid = _parse_css_color(t["sys_color_edge_light"]) or QColor("#ffffff")
        grid.setAlpha(8)
        painter.setPen(QPen(grid, 1))
        for x in range(rect.left() + _GRID_STEP, rect.right(), _GRID_STEP):
            painter.drawLine(x, rect.top(), x, rect.bottom())
        for y in range(rect.top() + _GRID_STEP, rect.bottom(), _GRID_STEP):
            painter.drawLine(rect.left(), y, rect.right(), y)

        # Luminous 1px frame and soft inner top highlight.
        edge = _parse_css_color(t["sys_color_edge_light"]) or QColor("#96e6e6")
        painter.setPen(QPen(edge, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, _FRAME_RADIUS, _FRAME_RADIUS)

        highlight = _parse_css_color(t["sys_color_top_highlight"]) or QColor("#ffffff")
        painter.setPen(QPen(highlight, 1))
        painter.drawLine(
            rect.left() + _FRAME_RADIUS,
            rect.top() + 1,
            rect.right() - _FRAME_RADIUS,
            rect.top() + 1,
        )
        painter.end()
