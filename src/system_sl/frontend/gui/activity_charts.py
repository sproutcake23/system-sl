"""Custom-painted widgets for the Activity dashboard.

The Activity window deliberately avoids a charting dependency: these widgets
are small, theme-aware, and paint with ``QPainter`` so the frozen build gains
no extra module and the colours follow the active palette.

Nothing here reads ActivityWatch directly. The window hands in plain dicts
from :mod:`system_sl.services.activity_store`; no model or chatbot path touches
this module.
"""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

from system_sl.services.activity_store import format_clock, format_duration

SHORT_BLOCK_SECONDS = 60


def app_color(app: str, dark: bool = True) -> QColor:
    """A deterministic, theme-friendly colour for an app name.

    The hue comes from a hash of the name, so the same app keeps the same
    colour on the donut, the app list and the timeline. A continuous hue
    (rather than a short fixed palette) keeps neighbouring apps from landing
    on exactly the same colour.
    """
    label = str(app or "Unknown")
    if label == "Other":
        return QColor("#64748b")
    digest = hashlib.sha1(label.encode("utf-8")).digest()
    hue = int.from_bytes(digest[:2], "big") % 360
    if dark:
        return QColor.fromHsl(hue, 170, 160)
    return QColor.fromHsl(hue, 185, 115)


def _color(tokens: dict, key: str, fallback: str) -> QColor:
    from system_sl.frontend.gui.theme import _parse_css_color

    value = tokens.get(key) if tokens else None
    color = _parse_css_color(value) if value else None
    return color if color is not None and color.isValid() else QColor(fallback)


def _is_dark(tokens: dict) -> bool:
    return _color(tokens, "sys_color_background", "#04161f").lightness() < 128


class DonutChart(QWidget):
    """App share as a ring, with the focus and active totals in the middle."""

    app_selected = Signal(str)

    def __init__(self, tokens: dict | None = None, parent=None) -> None:
        super().__init__(parent)
        self._tokens = tokens or {}
        self._apps: list[dict] = []
        self._total = 0.0
        self._active = 0.0
        self._selected: str | None = None
        self._hover: str | None = None
        self._segments: list[tuple[str, float, float, QColor]] = []
        self._ring_outer = 0.0
        self._ring_width = 0.0
        self._dark = _is_dark(self._tokens)
        self.setMinimumSize(190, 190)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_tokens(self, tokens: dict | None = None) -> None:
        """Re-tint the ring for a new palette and repaint."""
        self._tokens = tokens or {}
        self._dark = _is_dark(self._tokens)
        self.update()

    # ------------------------------------------------------------------
    # Data
    # ------------------------------------------------------------------

    def set_data(
        self,
        apps: list[dict],
        active_seconds: float = 0.0,
        selected_app: str | None = None,
    ) -> None:
        self._apps = list(apps or [])
        self._total = sum(float(entry.get("seconds") or 0) for entry in self._apps)
        self._active = float(active_seconds or 0)
        self._selected = selected_app
        self.update()

    def set_selected(self, app: str | None) -> None:
        self._selected = app
        self.update()

    def _display_apps(self) -> list[dict]:
        apps = [
            entry
            for entry in self._apps
            if float(entry.get("seconds") or 0) > 0
        ]
        apps.sort(
            key=lambda entry: (
                -float(entry.get("seconds") or 0),
                str(entry.get("app") or "").lower(),
            )
        )
        if len(apps) <= 6:
            return apps

        top = apps[:6]
        rest = apps[6:]
        if self._selected and not any(
            str(entry.get("app")) == self._selected for entry in top
        ):
            chosen = next(
                (
                    entry
                    for entry in rest
                    if str(entry.get("app")) == self._selected
                ),
                None,
            )
            if chosen is not None:
                replaced = top[-1]
                top[-1] = chosen
                rest = [
                    entry
                    for entry in rest
                    if str(entry.get("app")) != self._selected
                ]
                rest.append(replaced)

        other_seconds = sum(float(entry.get("seconds") or 0) for entry in rest)
        other_active = sum(float(entry.get("active_seconds") or 0) for entry in rest)
        if other_seconds > 0:
            top = top + [
                {
                    "app": "Other",
                    "seconds": other_seconds,
                    "active_seconds": other_active,
                }
            ]
        return top

    def _layout_segments(self) -> None:
        self._segments = []
        if self._total <= 0:
            return
        cursor = 0.0
        for entry in self._display_apps():
            share = float(entry.get("seconds") or 0) / self._total
            sweep = share * 360.0
            if sweep <= 0:
                continue
            app = str(entry.get("app") or "Unknown")
            self._segments.append((app, cursor, sweep, app_color(app, self._dark)))
            cursor += sweep

    # ------------------------------------------------------------------
    # Painting and interaction
    # ------------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._layout_segments()

        tokens = self._tokens
        width = float(self.width())
        height = float(self.height())
        side = min(width, height) - 18.0
        if side <= 8:
            return
        ring_rect = QRectF((width - side) / 2, (height - side) / 2, side, side)
        ring = max(9.0, side * 0.13)
        self._ring_outer = side / 2
        self._ring_width = ring
        arc_rect = ring_rect.adjusted(ring / 2, ring / 2, -ring / 2, -ring / 2)

        track = _color(tokens, "sys_color_border_muted", "#24282f")
        painter.setPen(QPen(track, ring, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(arc_rect, 0, 360 * 16)

        gap = 1.6 if len(self._segments) > 1 else 0.0
        for app, start, sweep, color in self._segments:
            draw_start = 90.0 - (start + gap / 2.0)
            draw_span = -max(0.6, sweep - gap)
            pen_width = ring
            if app == self._selected:
                pen_width = ring + 4.0
            elif app == self._hover:
                pen_width = ring + 2.0
            segment_color = QColor(color)
            if (
                self._selected
                and app != self._selected
                and app != "Other"
            ):
                segment_color.setAlpha(110)
            selected = app == self._selected or app == self._hover

            # Soft glow behind the focused arc.
            if selected:
                glow = QColor(segment_color)
                glow.setAlpha(60)
                painter.setPen(
                    QPen(glow, pen_width + 8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                )
                painter.drawArc(arc_rect, int(draw_start * 16), int(draw_span * 16))

            # Gradient-filled arc with rounded stroke caps.
            gradient = QLinearGradient(arc_rect.topLeft(), arc_rect.bottomRight())
            bright = QColor(segment_color)
            bright.setAlpha(255)
            tip = QColor(bright)
            tip.setRed(min(255, tip.red() + 55))
            tip.setGreen(min(255, tip.green() + 55))
            tip.setBlue(min(255, tip.blue() + 55))
            gradient.setColorAt(0.0, bright)
            gradient.setColorAt(1.0, tip)
            painter.setPen(
                QPen(gradient, pen_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            )
            painter.drawArc(arc_rect, int(draw_start * 16), int(draw_span * 16))

            # Bright tip cap on the focused segment.
            if selected:
                angle = math.radians(90.0 - (start + sweep - gap))
                radius = arc_rect.width() / 2
                tip_pos = QPointF(
                    arc_rect.center().x() + radius * math.cos(angle),
                    arc_rect.center().y() - radius * math.sin(angle),
                )
                cap = QColor(tip)
                cap.setAlpha(220)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(cap))
                painter.drawEllipse(tip_pos, 2.5, 2.5)

        self._paint_centre(painter, ring_rect, ring)

    def _paint_centre(
        self, painter: QPainter, ring_rect: QRectF, ring: float
    ) -> None:
        assets = _color(self._tokens, "sys_color_text_main", "#edf0f5")
        muted = _color(self._tokens, "sys_color_text_muted", "#687385")
        centre = ring_rect.adjusted(
            ring + 6, ring + 6, -(ring + 6), -(ring + 6)
        )
        if self._total <= 0:
            font = QFont(self.font())
            font.setPointSizeF(max(9.0, ring_rect.width() * 0.035))
            painter.setFont(font)
            painter.setPen(muted)
            painter.drawText(centre, Qt.AlignmentFlag.AlignCenter, "No activity")
            return

        main_font = QFont(self.font())
        main_font.setPointSizeF(max(12.0, ring_rect.width() * 0.068))
        main_font.setBold(True)
        small_font = QFont(self.font())
        small_font.setPointSizeF(max(7.5, ring_rect.width() * 0.032))

        main_height = QFontMetrics(main_font).height()
        small_height = QFontMetrics(small_font).height()
        gap = 1.0
        block_height = main_height + small_height * 2 + gap * 2
        top = centre.center().y() - block_height / 2

        painter.setFont(main_font)
        painter.setPen(assets)
        painter.drawText(
            QRectF(centre.left(), top, centre.width(), main_height),
            Qt.AlignmentFlag.AlignCenter,
            format_duration(self._total),
        )
        painter.setFont(small_font)
        painter.setPen(muted)
        painter.drawText(
            QRectF(
                centre.left(),
                top + main_height + gap,
                centre.width(),
                small_height,
            ),
            Qt.AlignmentFlag.AlignCenter,
            "focus",
        )
        painter.drawText(
            QRectF(
                centre.left(),
                top + main_height + small_height + gap * 2,
                centre.width(),
                small_height,
            ),
            Qt.AlignmentFlag.AlignCenter,
            f"{format_duration(self._active)} active",
        )

    def _app_at(self, point: QPointF) -> str | None:
        if self._total <= 0 or self._ring_width <= 0:
            return None
        centre = QPointF(self.width() / 2.0, self.height() / 2.0)
        dx = point.x() - centre.x()
        dy = point.y() - centre.y()
        distance = math.hypot(dx, dy)
        inner = self._ring_outer - self._ring_width
        if distance < inner or distance > self._ring_outer:
            return None
        angle = math.degrees(math.atan2(-dy, dx)) % 360.0
        clockwise = (90.0 - angle) % 360.0
        for app, start, sweep, _color_value in self._segments:
            if start <= clockwise < start + sweep:
                return app
        return None

    def _tooltip_for(self, app: str) -> str:
        entry = next(
            (
                item
                for item in self._display_apps()
                if str(item.get("app")) == app
            ),
            None,
        )
        if entry is None:
            return app
        seconds = float(entry.get("seconds") or 0)
        active = float(entry.get("active_seconds") or 0)
        share = (seconds / self._total * 100.0) if self._total else 0.0
        lines = [app, f"{format_duration(seconds)} focus"]
        if active > 0:
            lines.append(f"{format_duration(active)} active")
        lines.append(f"{share:.0f}% of focus")
        return "\n".join(lines)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        app = self._app_at(event.position())
        if app != self._hover:
            self._hover = app
            self.update()
            if app:
                QToolTip.showText(
                    event.globalPosition().toPoint(),
                    self._tooltip_for(app),
                    self,
                )
            else:
                QToolTip.hideText()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._hover = None
        QToolTip.hideText()
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if event.button() == Qt.MouseButton.LeftButton:
            app = self._app_at(event.position())
            if app and app != "Other":
                self.app_selected.emit(app)
                return
        super().mousePressEvent(event)


class TimelineWidget(QWidget):
    """A calm day view: one stacked band, then continuous app rows.

    The band answers "what did the day look like" at a glance, while the rows
    show meaningful app-level sessions. Window-title changes do not create
    visual stripes; breaks are a quiet neutral wash instead of hatching.
    """

    session_activated = Signal(str, str)  # app, dominant title
    app_activated = Signal(str)

    GUTTER = 118.0
    TOP = 28.0
    BAND_HEIGHT = 16.0
    BAND_GAP = 10.0
    BOTTOM = 8.0
    MAX_LANES = 8

    def __init__(self, tokens: dict | None = None, parent=None) -> None:
        super().__init__(parent)
        self._tokens = tokens or {}
        self._all_lanes: list[dict] = []
        self._lanes: list[dict] = []
        self._breaks: list[dict] = []
        self._start: float | None = None
        self._end: float | None = None
        self._day_start: float | None = None
        self._day_end: float | None = None
        self._selected: str | None = None
        self._hover: tuple | None = None
        self._now: float | None = None
        self._band_regions: list[tuple[QRectF, str, dict]] = []
        self._regions: list[tuple[QRectF, str, str, dict]] = []
        self._lane_regions: list[tuple[QRectF, str]] = []
        self._break_regions: list[tuple[QRectF, dict]] = []
        self._dark = _is_dark(self._tokens)
        self.setMouseTracking(True)
        self.setMinimumHeight(230)

    def set_tokens(self, tokens: dict | None = None) -> None:
        """Re-tint the timeline for a new palette and repaint."""
        self._tokens = tokens or {}
        self._dark = _is_dark(self._tokens)
        self.update()

    # ------------------------------------------------------------------
    # Data
    # ------------------------------------------------------------------

    def set_data(
        self,
        timeline: dict,
        selected_app: str | None = None,
        now_utc: float | None = None,
    ) -> None:
        self._all_lanes = list(timeline.get("lanes") or [])
        self._breaks = list(timeline.get("breaks") or [])
        self._start = timeline.get("start_utc")
        self._end = timeline.get("end_utc")
        self._day_start = timeline.get("day_start_utc")
        self._day_end = timeline.get("day_end_utc")
        self._selected = selected_app
        self._now = now_utc
        self._collapse_lanes()
        self.updateGeometry()
        self.update()

    def set_selected(self, app: str | None) -> None:
        self._selected = app
        self._collapse_lanes()
        self.update()

    def _collapse_lanes(self) -> None:
        lanes = [dict(lane) for lane in self._all_lanes]
        if len(lanes) <= self.MAX_LANES:
            self._lanes = lanes
            return

        top = lanes[: self.MAX_LANES - 1]
        rest = lanes[self.MAX_LANES - 1 :]
        if self._selected and not any(
            str(lane.get("app")) == self._selected for lane in top
        ):
            chosen = next(
                (
                    lane
                    for lane in rest
                    if str(lane.get("app")) == self._selected
                ),
                None,
            )
            if chosen is not None:
                replaced = top[-1]
                top[-1] = chosen
                rest = [
                    lane
                    for lane in rest
                    if str(lane.get("app")) != self._selected
                ]
                rest.append(replaced)

        other_sessions = [
            session
            for lane in rest
            for session in (lane.get("sessions") or [])
        ]
        other_sessions.sort(key=lambda item: item.get("start_utc") or 0)
        top.append(
            {
                "app": "Other",
                "seconds": sum(int(lane.get("seconds") or 0) for lane in rest),
                "active_seconds": sum(
                    int(lane.get("active_seconds") or 0) for lane in rest
                ),
                "sessions": other_sessions,
            }
        )
        self._lanes = top

    def _domain(self) -> tuple[float, float]:
        day_start = float(self._day_start or 0.0)
        day_end = float(self._day_end or 0.0)
        if day_end <= day_start:
            values = [
                float(session.get("start_utc") or 0.0)
                for lane in self._lanes
                for session in (lane.get("sessions") or [])
            ]
            if values:
                day_start = min(values) - 3600.0
                day_end = max(values) + 3600.0
            else:
                now = self._now or datetime.now().timestamp()
                day_start, day_end = now - 12 * 3600, now + 12 * 3600

        if self._start is None or self._end is None or self._end <= self._start:
            return day_start, day_end

        pad = 10 * 60.0
        start = max(day_start, float(self._start) - pad)
        end = min(day_end, float(self._end) + pad)
        if self._now is not None and day_start <= self._now <= day_end:
            end = min(day_end, max(end, self._now + 60.0))
        minimum = 2 * 3600.0
        if end - start < minimum:
            centre = (start + end) / 2.0
            start = max(day_start, centre - minimum / 2.0)
            end = min(day_end, start + minimum)
            start = max(day_start, end - minimum)
        return start, end

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt naming)
        rows = max(1, len(self._lanes))
        height = (
            self.TOP
            + self.BAND_HEIGHT
            + self.BAND_GAP
            + rows * 30
            + self.BOTTOM
        )
        return QSize(560, int(height))

    # ------------------------------------------------------------------
    # Painting
    # ------------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tokens = self._tokens
        plot = QRectF(
            self.GUTTER,
            self.TOP,
            max(10.0, self.width() - self.GUTTER - 10.0),
            max(10.0, self.height() - self.TOP - self.BOTTOM),
        )
        self._band_regions = []
        self._regions = []
        self._lane_regions = []
        self._break_regions = []

        if not self._lanes:
            painter.setPen(_color(tokens, "sys_color_text_muted", "#687385"))
            painter.drawText(
                plot,
                Qt.AlignmentFlag.AlignCenter,
                "No activity recorded for this day.",
            )
            return

        start, end = self._domain()
        if end <= start:
            return
        span = end - start

        def x_of(value: float) -> float:
            clamped = max(start, min(end, value))
            return plot.left() + (clamped - start) / span * plot.width()

        background = _color(tokens, "sys_color_surface", "#151920")
        background.setAlpha(80)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(background)
        painter.drawRoundedRect(plot, 6, 6)

        band = QRectF(plot.left(), plot.top() + 2, plot.width(), self.BAND_HEIGHT)
        rows_top = band.bottom() + self.BAND_GAP

        self._paint_grid(painter, plot, start, end, x_of)
        self._paint_away(painter, plot, band, start, end, x_of)
        self._paint_band(painter, band, start, end, x_of)
        self._paint_lanes(
            painter, plot, rows_top, start, end, x_of
        )
        self._paint_away_labels(painter, band, start, end, x_of)
        self._paint_now(painter, plot, start, end, x_of)

    def _paint_grid(
        self,
        painter: QPainter,
        plot: QRectF,
        start: float,
        end: float,
        x_of,
    ) -> None:
        tokens = self._tokens
        grid = _color(tokens, "sys_color_border_muted", "#24282f")
        muted = _color(tokens, "sys_color_text_muted", "#687385")
        span_hours = (end - start) / 3600.0
        label_step = 1 if span_hours <= 6 else 2 if span_hours <= 12 else 3

        tick = datetime.fromtimestamp(start).replace(
            minute=0, second=0, microsecond=0
        )
        if tick.timestamp() < start:
            tick += timedelta(hours=1)
        label_font = QFont(self.font())
        label_font.setPointSizeF(7.5)
        painter.setFont(label_font)

        # Fine low-alpha horizontal gridlines for depth.
        from system_sl.frontend.gui.theme import derive_tokens, get_current_theme_tokens

        edge = _color(
            derive_tokens(get_current_theme_tokens()),
            "sys_color_edge_light",
            "#48e4ff",
        )
        edge.setAlpha(28)
        for ratio in (0.25, 0.5, 0.75):
            y = plot.top() + plot.height() * ratio
            painter.setPen(QPen(edge, 1))
            painter.drawLine(QPointF(plot.left() + 2, y), QPointF(plot.right() - 2, y))

        while tick.timestamp() <= end:
            x = x_of(tick.timestamp())
            painter.setPen(QPen(grid, 1))
            painter.drawLine(
                QPointF(x, plot.top() + 2),
                QPointF(x, plot.bottom() - 2),
            )
            if tick.hour % label_step == 0:
                painter.setPen(muted)
                label = (
                    tick.strftime("%H:%M")
                    if label_step == 1
                    else tick.strftime("%H")
                )
                painter.drawText(
                    QRectF(x - 26, 2, 52, 18),
                    Qt.AlignmentFlag.AlignCenter,
                    label,
                )
            tick += timedelta(hours=1)

    def _paint_away(
        self,
        painter: QPainter,
        plot: QRectF,
        band: QRectF,
        start: float,
        end: float,
        x_of,
    ) -> None:
        """A quiet neutral wash for breaks, never a hatched fence."""
        wash = _color(self._tokens, "sys_color_text_muted", "#687385")
        wash.setAlpha(16)
        for break_entry in self._breaks:
            break_start = max(start, float(break_entry.get("start_utc") or start))
            break_end = min(end, float(break_entry.get("end_utc") or start))
            if break_end <= break_start:
                continue
            x1 = x_of(break_start)
            x2 = x_of(break_end)
            rect = QRectF(
                x1,
                band.top() - 1,
                max(1.0, x2 - x1),
                plot.bottom() - band.top() + 1,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(wash)
            painter.drawRect(rect)
            self._break_regions.append((rect, break_entry))

    def _band_runs(self, start: float, end: float) -> list[dict]:
        """Dominant app in each five-minute slice, merged into runs.

        A day band is an overview, not a replay. Bucketing keeps a rapid
        app-switching day from turning into a barcode while leaving real
        breaks as empty track.
        """
        bucket = 5 * 60.0
        sessions = [
            session
            for lane in self._lanes
            for session in (lane.get("sessions") or [])
        ]
        sessions.sort(key=lambda item: item.get("start_utc") or 0)
        runs: list[dict] = []
        cursor = max(start, math.floor(start / bucket) * bucket)
        while cursor < end:
            bucket_end = min(end, cursor + bucket)
            best_app = None
            best_seconds = 0.0
            best_session = None
            for session in sessions:
                low = max(cursor, float(session.get("start_utc") or cursor))
                high = min(bucket_end, float(session.get("end_utc") or cursor))
                overlap = high - low
                if overlap > best_seconds:
                    best_seconds = overlap
                    best_app = str(session.get("app") or "Unknown")
                    best_session = session
            if (
                best_app is not None
                and best_session is not None
                and best_seconds >= min(30.0, (bucket_end - cursor) * 0.25)
            ):
                last = runs[-1] if runs else None
                if (
                    last is not None
                    and last["app"] == best_app
                    and abs(last["end"] - cursor) < 1.0
                ):
                    last["end"] = bucket_end
                    last["seconds"] += best_seconds
                else:
                    runs.append(
                        {
                            "app": best_app,
                            "start": cursor,
                            "end": bucket_end,
                            "seconds": best_seconds,
                            "session": best_session,
                        }
                    )
            cursor = bucket_end
        return runs

    def _paint_band(
        self,
        painter: QPainter,
        band: QRectF,
        start: float,
        end: float,
        x_of,
    ) -> None:
        tokens = self._tokens
        track = _color(tokens, "sys_color_border_muted", "#24282f")
        track.setAlpha(120)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(band, 4, 4)

        for run in self._band_runs(start, end):
            run_start = max(start, run["start"])
            run_end = min(end, run["end"])
            if run_end <= run_start:
                continue
            x1 = x_of(run_start)
            x2 = x_of(run_end)
            app = run["app"]
            color = app_color(app, self._dark)
            if self._selected and app != self._selected:
                color.setAlpha(95)
            rect = QRectF(x1, band.top(), max(1.5, x2 - x1), band.height())
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(rect, 3, 3)
            session = dict(run["session"])
            session.update(
                {
                    "app": app,
                    "start": format_clock(run_start),
                    "end": format_clock(run_end),
                    "start_utc": run_start,
                    "end_utc": run_end,
                    "seconds": int(round(run["seconds"])),
                    "active_seconds": 0,
                }
            )
            self._band_regions.append((rect, app, session))

    def _paint_lanes(
        self,
        painter: QPainter,
        plot: QRectF,
        rows_top: float,
        start: float,
        end: float,
        x_of,
    ) -> None:
        tokens = self._tokens
        text_main = _color(tokens, "sys_color_text_main", "#edf0f5")
        text_muted = _color(tokens, "sys_color_text_muted", "#687385")
        track = _color(tokens, "sys_color_border_muted", "#24282f")
        label_font = QFont(self.font())
        label_font.setPointSizeF(9.0)

        area_height = max(1.0, plot.bottom() - rows_top)
        row_height = min(
            30.0, max(18.0, area_height / max(1, len(self._lanes)))
        )
        content_height = row_height * len(self._lanes)
        top = rows_top + max(0.0, (area_height - content_height) / 2.0)

        for index, lane in enumerate(self._lanes):
            y = top + index * row_height
            middle = y + row_height / 2.0
            app = str(lane.get("app") or "Unknown")
            color = app_color(app, self._dark)

            painter.setPen(QPen(track, 1))
            painter.drawLine(
                QPointF(plot.left(), middle),
                QPointF(plot.right(), middle),
            )

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(QRectF(4, middle - 4, 8, 8))

            selected = self._selected is not None
            painter.setPen(
                text_main if not selected or app == self._selected else text_muted
            )
            painter.setFont(label_font)
            available = self.GUTTER - 22.0
            label = QFontMetrics(label_font).elidedText(
                app, Qt.TextElideMode.ElideRight, int(available)
            )
            painter.drawText(
                QRectF(16, y, available, row_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                label,
            )
            self._lane_regions.append(
                (QRectF(0, y, self.GUTTER, row_height), app)
            )

            for session in lane.get("sessions") or []:
                session_start = max(
                    start, float(session.get("start_utc") or start)
                )
                session_end = min(end, float(session.get("end_utc") or start))
                if session_end <= session_start:
                    continue
                x1 = x_of(session_start)
                x2 = x_of(session_end)
                session_app = str(session.get("app") or app)
                block_color = app_color(session_app, self._dark)
                short = float(session.get("seconds") or 0) < SHORT_BLOCK_SECONDS
                if self._selected and session_app != self._selected:
                    block_color.setAlpha(75)
                elif short:
                    block_color.setAlpha(150)
                block = QRectF(
                    x1, y + 3, max(2.0, x2 - x1), row_height - 6
                )
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(block_color)
                painter.drawRoundedRect(block, 4, 4)
                if session_app == self._selected:
                    painter.setPen(QPen(QColor(255, 255, 255, 120), 1))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRoundedRect(block, 4, 4)
                self._regions.append(
                    (
                        block,
                        session_app,
                        str(session.get("title") or "(untitled)"),
                        session,
                    )
                )

        if self._hover is not None and self._hover[0] == "session":
            for block, app, _title, session in self._regions:
                key = ("session", app, session.get("start_utc"))
                if key == self._hover:
                    painter.setPen(
                        QPen(text_main, 1.5, Qt.PenStyle.SolidLine)
                    )
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRoundedRect(
                        block.adjusted(-1, -1, 1, 1), 5, 5
                    )

    def _paint_away_labels(
        self,
        painter: QPainter,
        band: QRectF,
        start: float,
        end: float,
        x_of,
    ) -> None:
        label_color = _color(self._tokens, "sys_color_text_muted", "#687385")
        label_font = QFont(self.font())
        label_font.setPointSizeF(7.5)
        painter.setFont(label_font)
        for break_entry in self._breaks:
            break_start = max(start, float(break_entry.get("start_utc") or start))
            break_end = min(end, float(break_entry.get("end_utc") or start))
            if break_end <= break_start:
                continue
            x1 = x_of(break_start)
            x2 = x_of(break_end)
            if x2 - x1 < 58:
                continue
            painter.setPen(label_color)
            painter.drawText(
                QRectF(x1, band.top() - 1, x2 - x1, band.height() + 2),
                Qt.AlignmentFlag.AlignCenter,
                f"Away {format_duration(break_entry.get('seconds') or 0)}",
            )

    def _paint_now(
        self,
        painter: QPainter,
        plot: QRectF,
        start: float,
        end: float,
        x_of,
    ) -> None:
        if self._now is None or not (start <= self._now <= end):
            return
        primary = _color(self._tokens, "sys_color_primary", "#5b9bf8")
        painter.setPen(QPen(primary, 1.5, Qt.PenStyle.DashLine))
        x = x_of(self._now)
        painter.drawLine(
            QPointF(x, plot.top() + 2), QPointF(x, plot.bottom() - 2)
        )

    # ------------------------------------------------------------------
    # Interaction
    # ------------------------------------------------------------------

    def _region_at(self, point: QPointF):
        for block, app, title, session in reversed(self._regions):
            if block.contains(point):
                return app, title, session
        for block, app, session in reversed(self._band_regions):
            if block.contains(point):
                return app, str(session.get("title") or "(untitled)"), session
        return None

    def _break_at(self, point: QPointF) -> dict | None:
        for rect, break_entry in reversed(self._break_regions):
            if rect.contains(point):
                return break_entry
        return None

    def _lane_at(self, point: QPointF) -> str | None:
        for rect, app in reversed(self._lane_regions):
            if rect.contains(point):
                return app
        return None

    def _session_tooltip(self, app: str, session: dict) -> str:
        lines = [
            f"{app} · {session.get('title') or '(untitled)'}",
            (
                f"{session.get('start', '')}–{session.get('end', '')}"
                f" · {format_duration(session.get('seconds') or 0)} focus"
            ),
        ]
        active = int(session.get("active_seconds") or 0)
        if active > 0:
            lines.append(f"{format_duration(active)} active")
        count = int(
            session.get("title_count")
            or len(session.get("titles") or [])
        )
        if count > 1:
            lines.append(f"{count} window titles")
        return "\n".join(lines)

    @staticmethod
    def _break_tooltip(break_entry: dict) -> str:
        return (
            f"Away {break_entry.get('start', '')}–{break_entry.get('end', '')}"
            f" · {format_duration(break_entry.get('seconds') or 0)}"
        )

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        hit = self._region_at(event.position())
        key = None
        tooltip = ""
        if hit is not None:
            app, _title, session = hit
            key = ("session", app, session.get("start_utc"))
            tooltip = self._session_tooltip(app, session)
        else:
            break_entry = self._break_at(event.position())
            if break_entry is not None:
                key = ("break", break_entry.get("start_utc"))
                tooltip = self._break_tooltip(break_entry)

        if key != self._hover:
            self._hover = key
            self.update()
            if tooltip:
                QToolTip.showText(
                    event.globalPosition().toPoint(), tooltip, self
                )
            else:
                QToolTip.hideText()
        self.setCursor(
            Qt.CursorShape.PointingHandCursor
            if hit is not None or self._lane_at(event.position())
            else Qt.CursorShape.ArrowCursor
        )
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._hover = None
        QToolTip.hideText()
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if event.button() == Qt.MouseButton.LeftButton:
            hit = self._region_at(event.position())
            if hit is not None:
                app, title, _session = hit
                self.session_activated.emit(app, title)
                return
            lane = self._lane_at(event.position())
            if lane and lane != "Other":
                self.app_activated.emit(lane)
                return
        super().mousePressEvent(event)


class SessionRibbon(QWidget):
    """A compact bar showing where a title's sessions fall in its span."""

    def __init__(
        self,
        tokens: dict | None = None,
        color: QColor | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._tokens = tokens or {}
        self._color = QColor(color) if color is not None else app_color("app")
        self._sessions: list[dict] = []
        self._continuous = False
        self.setFixedHeight(9)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

    def set_data(
        self,
        sessions: list[dict],
        color: QColor | None = None,
        *,
        continuous: bool = False,
    ) -> None:
        self._sessions = list(sessions or [])
        self._continuous = bool(continuous)
        if color is not None:
            self._color = QColor(color)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if not self._sessions:
            return
        starts = [
            float(session.get("start_utc") or 0) for session in self._sessions
        ]
        ends = [
            float(session.get("end_utc") or 0) for session in self._sessions
        ]
        start = min(starts)
        end = max(ends)
        if end <= start:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = _color(self._tokens, "sys_color_border_muted", "#24282f")
        track.setAlpha(120)
        width = float(self.width()) - 2
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(QRectF(1, 2, width, 5), 2.5, 2.5)

        bar_gradient = QLinearGradient(QPointF(1, 0), QPointF(1 + width, 0))
        bright_tip = QColor(self._color)
        bright_tip.setRed(min(255, bright_tip.red() + 60))
        bright_tip.setGreen(min(255, bright_tip.green() + 60))
        bright_tip.setBlue(min(255, bright_tip.blue() + 60))
        bar_gradient.setColorAt(0.0, self._color)
        bar_gradient.setColorAt(1.0, bright_tip)

        if self._continuous:
            # One smooth gradient bar with a bright tip cap and quiet title ticks.
            glow = QColor(self._color)
            glow.setAlpha(55)
            painter.setBrush(QBrush(glow))
            painter.drawRoundedRect(QRectF(1, 0, width, 9), 4.5, 4.5)
            painter.setBrush(QBrush(bar_gradient))
            painter.drawRoundedRect(QRectF(1, 2, width, 5), 2.5, 2.5)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(bright_tip))
            painter.drawEllipse(QPointF(1 + width - 3, 4.5), 2.0, 2.0)
            tick = _color(self._tokens, "sys_color_surface", "#0b3444")
            tick.setAlpha(150)
            painter.setPen(QPen(tick, 1))
            for session in self._sessions[1:]:
                value = float(session.get("start_utc") or start)
                if not start < value < end:
                    continue
                x = 1 + (value - start) / (end - start) * width
                painter.drawLine(
                    QPointF(x, 2.5), QPointF(x, 6.5)
                )
            return

        painter.setBrush(QBrush(bar_gradient))
        for session in self._sessions:
            session_start = float(session.get("start_utc") or start)
            session_end = float(session.get("end_utc") or start)
            if session_end <= session_start:
                continue
            x1 = 1 + (session_start - start) / (end - start) * width
            x2 = 1 + (session_end - start) / (end - start) * width
            painter.drawRoundedRect(
                QRectF(x1, 2, max(2.0, x2 - x1), 5), 2.5, 2.5
            )
