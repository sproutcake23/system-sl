"""Settings preview of the Dynamic palette, with its wallpaper controls.

Shown only in Dynamic mode: a caption, a row of colour swatches for the
palette on screen so the player can see what was picked up, and:

* Refresh from wallpaper: look at the wallpaper again now;
* Choose wallpaper…: take colours from a picked image instead of the
  detected wallpaper (for desktops where detection fails);
* Use detected wallpaper: drop that choice.
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import (
    THEME_MODE_LABELS,
    THEME_MODES,
    derive_tokens,
    get_theme_swatch_stylesheet,
)

# (token, label) for each swatch, in display order.
SWATCHES = (
    ("sys_color_background", "Background"),
    ("sys_color_surface", "Surface"),
    ("sys_color_primary", "Accent"),
    ("sys_color_text_main", "Text"),
    ("sys_color_success", "Success"),
    ("sys_color_alert", "Alert"),
    ("sys_color_accent_cta", "CTA accent"),
    ("sys_color_accent_data", "Data accent"),
)

IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.jxl *.avif *.heic *.heif)"
SWATCH_SIZE = 22

# Mini palette previews for the 4 mode cards (Dynamic uses live tokens).
_MODE_PREVIEWS = {
    "system": ("#0f1319", "#171d27", "#6ea8e5"),
    "light": ("#f6f7f9", "#ffffff", "#2563eb"),
    "dark": ("#0c0e12", "#151920", "#5b9bf8"),
}
_MODE_SUBTITLES = {
    "system": "Follows your desktop",
    "light": "Crisp daylight",
    "dark": "Calm graphite",
    "dynamic": "Colours from your wallpaper",
}


class _ThemeSwatchStrip(QWidget):
    """Paints a tiny three-tone palette strip without inline QSS."""

    def __init__(self, colors: tuple[str, str, str], parent=None):
        super().__init__(parent)
        self._colors = colors
        self.setFixedHeight(28)

    def set_colors(self, colors: tuple[str, str, str]) -> None:
        self._colors = colors
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        rect = self.rect().adjusted(0, 0, -1, -1)
        painter.setBrush(QColor(self._colors[0]))
        painter.drawRoundedRect(rect, 6, 6)
        painter.setBrush(QColor(self._colors[1]))
        painter.drawRoundedRect(rect.adjusted(6, 5, -34, -5), 4, 4)
        painter.setBrush(QColor(self._colors[2]))
        painter.drawRoundedRect(rect.adjusted(rect.width() - 30, 8, -8, -8), 4, 4)


class ThemeModeCards(QWidget):
    """Four selectable theme cards, including a live Dynamic (wallust) card."""

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self._manager = manager
        self._cards: dict[str, QPushButton] = {}
        self._strips: dict[str, _ThemeSwatchStrip] = {}

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        for mode in THEME_MODES:
            card = QPushButton()
            card.setObjectName("themeModeCard")
            card.setCheckable(True)
            card.setCursor(Qt.PointingHandCursor)
            card.setToolTip(f"Switch to {THEME_MODE_LABELS[mode]} theme")

            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(8, 8, 8, 8)
            card_layout.setSpacing(4)
            strip = _ThemeSwatchStrip(_MODE_PREVIEWS.get(mode, ("#0c0e12", "#151920", "#5b9bf8")))
            title = QLabel(THEME_MODE_LABELS[mode])
            title.setObjectName("themeModeCardTitle")
            subtitle = QLabel(_MODE_SUBTITLES[mode])
            subtitle.setObjectName("themeModeCardSubtitle")
            subtitle.setWordWrap(True)
            card_layout.addWidget(strip)
            card_layout.addWidget(title)
            card_layout.addWidget(subtitle)

            card.clicked.connect(lambda _checked=False, m=mode: manager.set_mode(m))
            row.addWidget(card, stretch=1)
            self._cards[mode] = card
            self._strips[mode] = strip

        manager.themeChanged.connect(self._sync)
        manager.modeChanged.connect(self._sync)
        self._sync(manager.tokens)

    def _sync(self, *_args) -> None:
        tokens = self._manager.tokens
        for mode, card in self._cards.items():
            card.setChecked(self._manager.mode == mode)
        dynamic = (
            tokens.get("sys_color_background", "#0c0e12"),
            tokens.get("sys_color_surface", "#151920"),
            tokens.get("sys_color_primary", "#5b9bf8"),
        )
        self._strips["dynamic"].set_colors(dynamic)


class ThemePreview(QWidget):
    """Dynamic-mode caption, palette swatches and wallpaper controls."""

    def __init__(self, manager, button_height: int | None = None, parent=None):
        super().__init__(parent)
        self._manager = manager

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self.caption = QLabel()
        self.caption.setObjectName("themePreviewCaption")
        root.addWidget(self.caption)

        swatch_row = QHBoxLayout()
        swatch_row.setSpacing(4)
        self._swatches: dict[str, QFrame] = {}
        for token, label in SWATCHES:
            swatch = QFrame()
            swatch.setObjectName("themeSwatch")
            swatch.setFixedSize(SWATCH_SIZE, SWATCH_SIZE)
            swatch.setAccessibleName(f"{label} colour")
            self._swatches[token] = swatch
            swatch_row.addWidget(swatch)
        swatch_row.addStretch(1)
        root.addLayout(swatch_row)

        self.refresh_button = QPushButton("Refresh from wallpaper")
        self.refresh_button.setIcon(get_icon("refresh"))
        self.refresh_button.setToolTip("Read the wallpaper's colours again now.")
        self.refresh_button.clicked.connect(self._manager.refresh_wallpaper)

        self.choose_button = QPushButton("Choose wallpaper…")
        self.choose_button.setToolTip(
            "Take the colours from an image you pick instead of the detected "
            "wallpaper. Useful when your desktop's wallpaper can't be detected."
        )
        self.choose_button.clicked.connect(self._choose_wallpaper)

        self.detected_button = QPushButton("Use detected wallpaper")
        self.detected_button.setToolTip("Go back to following your desktop wallpaper.")
        self.detected_button.clicked.connect(
            lambda: self._manager.set_wallpaper_override(None)
        )

        for button in (self.refresh_button, self.choose_button, self.detected_button):
            button.setCursor(Qt.PointingHandCursor)
            if button_height:
                button.setFixedHeight(button_height)
            root.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)

        manager.themeChanged.connect(self._paint)
        manager.modeChanged.connect(self._update_controls)
        manager.overrideChanged.connect(lambda _path: self._update_controls())
        # The source path can change without the colours changing.
        manager.statusChanged.connect(lambda _msg: self._update_caption())
        self._paint(manager.tokens)
        self._update_controls()

    def _paint(self, tokens: dict) -> None:
        base = get_theme_swatch_stylesheet(tokens)
        derived = derive_tokens(tokens)
        for token, label in SWATCHES:
            value = derived.get(token, "")
            swatch = self._swatches[token]
            # Border/radius come from the shared builder; only the swatch's
            # token colour is dynamic per widget.
            swatch.setStyleSheet(
                base + f"\nQFrame#themeSwatch {{ background: {value}; }}"
            )
            swatch.setToolTip(f"{label}: {value}")

    def _update_controls(self, *_args) -> None:
        self.setVisible(self._manager.mode == "dynamic")
        self.detected_button.setVisible(bool(self._manager.wallpaper_override))
        self._update_caption()

    def _update_caption(self) -> None:
        if self._manager.wallpaper_override:
            self.caption.setText("Colours from your chosen image")
        else:
            self.caption.setText("Colours from your wallpaper")
        # The full path is still available, just not shouting in red.
        self.caption.setToolTip(self._manager.palette_source)

    def _choose_wallpaper(self) -> None:
        current = self._manager.wallpaper_override
        start = os.path.dirname(current) if current else os.path.expanduser("~/Pictures")
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose a wallpaper for Dynamic colours", start, IMAGE_FILTER
        )
        if path:
            self._manager.set_wallpaper_override(path)
