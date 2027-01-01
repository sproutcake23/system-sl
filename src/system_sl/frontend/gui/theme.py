"""Theme tokens, theme-mode resolution, and the application stylesheet.

The app has four modes:

* ``default``  – fixed ember/steel dark palette inspired by the artwork
* ``light``    – the built-in light palette
* ``dark``     – a softened charcoal palette (dark, not pitch black)
* ``dynamic``  – colours extracted from the wallpaper by wallust

Every UI target reads :func:`get_current_theme_tokens`, so switching modes (or
a wallpaper change in Dynamic mode) restyles the whole app, not one window.
"""

import base64
import logging
import re

from system_sl.utils.theme_palettes import (
    DARK_TOKENS,
    DEFAULT_TOKENS,
    LIGHT_TOKENS,
)

THEME_MODES = ("default", "light", "dark", "dynamic")
THEME_MODE_LABELS = {
    "default": "Ember & Steel",
    "light": "Light",
    "dark": "Dark",
    "dynamic": "Dynamic",
}
DEFAULT_THEME_MODE = "default"
# Fresh installs open in Light; the Ember & Steel palette stays selectable in
# Settings and for existing users who already chose it.
FIRST_RUN_THEME_MODE = "light"
# Bump when the meaning of a stored mode string changes. Version 1 used
# "default" for what is now "dark" and "system" for the OS-following palette.
THEME_MODE_SCHEMA_VERSION = 2
THEME_MODE_SCHEMA_KEY = "theme_mode_schema"

log = logging.getLogger(__name__)

_active_tokens = None
_theme_generation = 0


def theme_generation() -> int:
    """Return a counter bumped whenever the active palette changes.

    Pages with page-local stylesheets use this to detect a theme change they
    may have missed while hidden (or a refresh that aborted part-way) and
    re-apply their own styling on show.
    """
    return _theme_generation


def _default_tokens() -> dict:
    """Return the fixed Default (ember/steel) palette."""
    return dict(DEFAULT_TOKENS)


def normalize_theme_mode(mode) -> str:
    """Map legacy values to one of :data:`THEME_MODES`."""
    if mode in THEME_MODES:
        return mode
    if mode in ("system", "auto"):
        return DEFAULT_THEME_MODE
    return DEFAULT_THEME_MODE


def _resolve_saved_mode(settings) -> str:
    """Resolve a stored ``theme_mode`` taking its schema version into account."""
    schema = settings.value(THEME_MODE_SCHEMA_KEY, 1, type=int)
    raw = settings.value("theme_mode", None, type=str)
    if not raw:
        legacy_dynamic = settings.value("dynamic_theming", False, type=bool)
        return "dynamic" if legacy_dynamic else FIRST_RUN_THEME_MODE
    if schema < THEME_MODE_SCHEMA_VERSION and raw == "default":
        # Pre-2.0 configs called the dark palette "default".
        return "dark"
    return normalize_theme_mode(raw)


def get_saved_theme_mode(settings=None) -> str:
    """Read ``theme_mode``; never writes (see :func:`migrate_saved_theme_mode`).

    Settings saved before ``theme_mode`` existed hold a ``dynamic_theming``
    boolean instead, which is honoured here.
    """
    from PySide6.QtCore import QSettings

    settings = settings or QSettings("system-sl", "AppConfig")
    return _resolve_saved_mode(settings)


def migrate_saved_theme_mode(settings=None) -> None:
    """Rewrite a legacy or unknown saved mode as a current one, once.

    Kept out of :func:`get_saved_theme_mode` so reading the mode has no side
    effects and works on a read-only config directory.
    """
    from PySide6.QtCore import QSettings

    settings = settings or QSettings("system-sl", "AppConfig")
    raw = settings.value("theme_mode", None, type=str)
    schema = settings.value(THEME_MODE_SCHEMA_KEY, 1, type=int)
    mode = _resolve_saved_mode(settings)
    if raw == mode and schema == THEME_MODE_SCHEMA_VERSION:
        return
    settings.setValue("theme_mode", mode)
    settings.setValue(THEME_MODE_SCHEMA_KEY, THEME_MODE_SCHEMA_VERSION)
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        log.warning("Could not save the migrated theme mode")


def get_tokens_for_mode(mode: str = FIRST_RUN_THEME_MODE) -> dict:
    """Return a complete token dict for *mode*."""
    mode = normalize_theme_mode(mode)
    if mode == "light":
        return dict(LIGHT_TOKENS)
    if mode == "dark":
        return dict(DARK_TOKENS)
    if mode == "dynamic":
        from system_sl.utils.wallust_theme import cached_wallust_tokens

        return cached_wallust_tokens()
    return _default_tokens()


def set_active_tokens(tokens=None) -> None:
    """Record the tokens the ThemeManager applied; used by every UI target."""
    global _active_tokens, _theme_generation
    new_tokens = dict(tokens) if tokens else None
    if new_tokens != _active_tokens:
        _theme_generation += 1
    _active_tokens = new_tokens


def get_current_theme_tokens() -> dict:
    """Return the tokens currently painted, resolving the saved mode if needed."""
    if _active_tokens is not None:
        return dict(_active_tokens)
    return get_tokens_for_mode(get_saved_theme_mode())


def apply_theme(app, tokens=None):
    """Restyle the whole application, including icons, with the given tokens."""
    # Imported lazily: icons -> theme_gen would otherwise be a circular import
    # at startup.
    from system_sl.frontend.gui.icons import set_icon_theme

    if tokens is None:
        tokens = get_tokens_for_mode(FIRST_RUN_THEME_MODE)
    set_active_tokens(tokens)
    # Icons first: restyling repaints every widget, which is what recolours them.
    # Pass derived tokens too so icon roles can use QSS-only accents.
    set_icon_theme(derive_tokens(tokens))
    # The palette covers what the stylesheet does not reach: Qt's own file
    # and message dialogs, standard icons and some popups, which otherwise
    # follow the OS (a light file picker over a dark app).
    app.setPalette(build_palette(tokens))
    app.setStyleSheet(get_stylesheet(tokens))


_RGB_CSS_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})"
    r"(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)$",
    re.IGNORECASE,
)


def _parse_css_color(value: str):
    """Parse a hex or CSS ``rgb()``/``rgba()`` token into a valid ``QColor``."""
    from PySide6.QtGui import QColor

    text = str(value or "").strip()
    color = QColor(text)
    if color.isValid():
        return color
    match = _RGB_CSS_RE.match(text)
    if not match:
        return None
    red, green, blue = (min(255, int(match.group(i))) for i in (1, 2, 3))
    alpha_text = match.group(4)
    if alpha_text is None:
        alpha = 255
    elif "." in alpha_text:
        # CSS float alpha: 0.0..1.0 (also tolerate >1 by treating as /255).
        parsed = float(alpha_text)
        alpha = round(parsed * 255) if parsed <= 1.0 else round(parsed)
    else:
        parsed = int(alpha_text)
        # Integer alpha may be 0/1 fraction or 0..255 byte value.
        alpha = round(parsed * 255) if parsed <= 1 else parsed
    return QColor(red, green, blue, max(0, min(255, alpha)))


def token_color(tokens: dict, key: str, fallback: str | None = None):
    """Return a valid QColor for a theme token (hex or CSS rgba string).

    QColor() alone silently returns an invalid (black) colour for CSS
    ``rgba(r, g, b, a)`` strings, so QPainter code must route token lookups
    through here. Falls back to *fallback* (if parseable) or QColor().
    """
    from PySide6.QtGui import QColor

    for candidate in (tokens.get(key), fallback):
        if not candidate:
            continue
        color = _parse_css_color(candidate)
        if color is not None:
            return color
    return QColor()


def _qcolor(tokens: dict, key: str):
    """Return the token as a valid solid QColor for QPalette roles.

    Qt's ``QColor`` cannot parse CSS ``rgba(...)`` strings, so translucent
    tokens are composited over the active surface instead of silently
    falling back to the legacy built-in palette.
    """
    from PySide6.QtGui import QColor

    parsed = _parse_css_color(tokens.get(key, ""))
    if parsed is not None:
        if parsed.alpha() == 255:
            return parsed
        surface = _parse_css_color(tokens.get("sys_color_surface", "")) or QColor(
            _default_tokens()["sys_color_surface"]
        )
        ratio = parsed.alphaF()
        return QColor(
            int(round(parsed.red() * ratio + surface.red() * (1.0 - ratio))),
            int(round(parsed.green() * ratio + surface.green() * (1.0 - ratio))),
            int(round(parsed.blue() * ratio + surface.blue() * (1.0 - ratio))),
        )
    return _parse_css_color(_default_tokens().get(key, "")) or QColor()


def _color_rgb(value: str) -> tuple[int, int, int]:
    color = _parse_css_color(value)
    if color is None or not color.isValid():
        return (0, 0, 0)
    return (color.red(), color.green(), color.blue())


def _mix_hex(first: str, second: str, amount: float) -> str:
    a, b = _color_rgb(first), _color_rgb(second)
    return "#{:02x}{:02x}{:02x}".format(
        *(round(x * (1.0 - amount) + y * amount) for x, y in zip(a, b))
    )


def _rgba_hex(value: str, alpha: float) -> str:
    return "rgba({}, {}, {}, {:g})".format(*_color_rgb(value), alpha)


def _relative_luminance(rgb) -> float:
    """WCAG relative luminance for an ``(r, g, b)`` byte triple."""

    def linear(channel: int) -> float:
        value = channel / 255.0
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(int(c)) for c in rgb)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _glass_rgba(fill: str, alpha: float, backdrop: str, dark: bool) -> str:
    """Return a QSS ``rgba(...)`` glass fill whose composited luminance is safe.

    Dark glass stays at or below 0.18 relative luminance so light ink keeps
    >= 4.5:1 contrast; light glass stays at or above 0.72 so dark ink does too.
    """
    fg = _color_rgb(fill)
    bg = _color_rgb(backdrop)
    ceiling = 0.18 if dark else 0.72
    target = (0, 0, 0) if dark else (255, 255, 255)

    def composite(color) -> tuple[int, int, int]:
        return tuple(
            int(round(c * alpha + b * (1.0 - alpha))) for c, b in zip(color, bg)
        )

    adjusted = fg
    for step in range(11):
        blend = step / 10.0
        candidate = tuple(
            int(round(c * (1.0 - blend) + t * blend)) for c, t in zip(fg, target)
        )
        adjusted = candidate
        lum = _relative_luminance(composite(candidate))
        if (dark and lum <= ceiling) or (not dark and lum >= ceiling):
            break
    return "rgba({}, {}, {}, {:g})".format(*adjusted, alpha)


def derive_tokens(tokens: dict | None = None) -> dict:
    """Add Petrol Glass derivation helpers without renaming any canonical key.

    The 21 ``sys_color_*`` keys stay untouched (including wallust-derived
    accents in Dynamic mode); QSS-only alpha borders, glass fills, luminance
    clamps, tints, radii and hover surfaces are derived from them for all modes.
    """
    t = dict(tokens or _default_tokens())
    dark = _qcolor(t, "sys_color_background").lightness() < 128
    tint = "#ffffff" if dark else "#0f172a"
    surface = t["sys_color_surface"]
    ambient_a = t["sys_color_background"]
    ambient_b = surface
    t["sys_color_surface_hover"] = _mix_hex(
        surface, t["sys_color_text_main"], 0.035 if dark else 0.05
    )
    t["sys_color_border_subtle"] = _rgba_hex(tint, 0.065)
    t["sys_color_border_hairline"] = _rgba_hex(tint, 0.105 if dark else 0.11)
    t["sys_color_primary_soft"] = _rgba_hex(
        t["sys_color_primary"], 0.12 if dark else 0.09
    )
    t["sys_color_top_highlight"] = _rgba_hex("#ffffff", 0.08 if dark else 0.75)
    t["sys_color_code_bg"] = _mix_hex(
        surface, t["sys_color_background"], 0.55 if dark else 0.5
    )
    t["sys_color_shadow"] = (
        "rgba(0, 0, 0, 0.42)" if dark else "rgba(15, 23, 42, 0.09)"
    )
    t["sys_color_warning"] = "#ffc53d" if dark else "#b45309"
    t["sys_color_warning_soft"] = (
        "rgba(255, 197, 61, 0.14)" if dark else "rgba(180, 83, 9, 0.09)"
    )
    t["sys_color_data_soft"] = _rgba_hex(
        t["sys_color_primary"], 0.14 if dark else 0.10
    )
    t["sys_color_danger_soft"] = (
        "rgba(255, 92, 138, 0.14)" if dark else "rgba(220, 38, 38, 0.09)"
    )
    # Selection highlights: soft translucent for both modes
    t["sys_color_selection_bg"] = (
        "rgba(255, 255, 255, 0.09)" if dark else "rgba(15, 23, 42, 0.08)"
    )
    t["sys_color_selection_text"] = t["sys_color_text_main"]

    # --- Vibrant Petrol Glass derived tokens (QSS-only, never in QPalette) ---
    t["sys_color_ambient_a"] = ambient_a
    t["sys_color_ambient_b"] = ambient_b
    primary_hex = t["sys_color_primary"].lower()
    if dark and primary_hex == "#f08a35":
        # Default (Ember / Steel): orange for primary actions, steel teal for
        # glass edges and data accents, mirroring the artwork's two halves.
        glass_fill, glass_raised_fill, interactive_fill = (
            "#18252c", "#1f3038", "#263a44"
        )
        edge_light = "rgba(92, 178, 206, 0.24)"
        accent_cta, on_accent_cta = "#f08a35", "#1a0e06"
    elif dark and primary_hex == "#1fe0ff":
        glass_fill, glass_raised_fill, interactive_fill = (
            "#0c2e3b", "#104052", "#14485a"
        )
        edge_light = "rgba(72, 228, 255, 0.24)"
        accent_cta, on_accent_cta = "#ff3d6e", "#18080e"
    elif dark and primary_hex == "#38bdf8":
        glass_fill, glass_raised_fill, interactive_fill = (
            "#0a2042", "#12345f", "#123462"
        )
        edge_light = "rgba(96, 180, 255, 0.22)"
        accent_cta, on_accent_cta = "#ff4f79", "#18080e"
    elif dark:
        # Dynamic wallust: tint glass from the wallpaper surface, never replace
        # the wallust-derived accent with a hardcoded coral.
        glass_fill = _mix_hex(surface, "#ffffff", 0.02)
        glass_raised_fill = _mix_hex(surface, "#ffffff", 0.05)
        interactive_fill = _mix_hex(surface, "#ffffff", 0.09)
        edge_light = _rgba_hex(t["sys_color_primary"], 0.22)
        accent_cta, on_accent_cta = t["sys_color_primary"], t["sys_color_on_primary"]
    else:
        glass_fill, glass_raised_fill, interactive_fill = "#ffffff", "#ffffff", "#ffffff"
        edge_light = "rgba(11, 34, 38, 0.14)"
        accent_cta, on_accent_cta = "#e11d48", "#ffffff"
    t["sys_color_edge_light"] = edge_light
    t["sys_color_border_default"] = edge_light
    t["sys_color_glass"] = _glass_rgba(
        glass_fill, 0.82 if dark else 0.88, ambient_b, dark
    )
    t["sys_color_glass_raised"] = _glass_rgba(
        glass_raised_fill, 0.9 if dark else 0.96, ambient_b, dark
    )
    t["sys_color_interactive"] = (
        _glass_rgba(interactive_fill, 0.96, ambient_b, dark)
        if dark else interactive_fill
    )
    t["sys_color_accent_cta"] = accent_cta
    t["sys_color_on_accent_cta"] = on_accent_cta
    if dark and primary_hex == "#f08a35":
        t["sys_color_accent_data"] = "#5bb2ce"
    else:
        t["sys_color_accent_data"] = (
            t["sys_color_primary_light"] if not dark else t["sys_color_primary"]
        )

    t["radius_sm"] = "8px"
    t["radius_md"] = "12px"
    t["radius_lg"] = "16px"
    t["radius_pill"] = "999px"
    return t


def build_palette(tokens: dict):
    """Build a QPalette that matches the stylesheet colours."""
    from PySide6.QtGui import QPalette

    role = QPalette.ColorRole
    palette = QPalette()
    roles = {
        role.Window: "sys_color_background",
        role.WindowText: "sys_color_text_main",
        role.Base: "sys_color_surface",
        role.AlternateBase: "sys_color_surface_raised",
        role.ToolTipBase: "sys_color_surface_raised",
        role.ToolTipText: "sys_color_text_main",
        role.PlaceholderText: "sys_color_text_muted",
        role.Text: "sys_color_text_main",
        role.Button: "sys_color_surface_raised",
        role.ButtonText: "sys_color_text_main",
        role.BrightText: "sys_color_on_alert",
        role.Highlight: "sys_color_primary",
        role.HighlightedText: "sys_color_on_primary",
        role.Link: "sys_color_primary",
        role.LinkVisited: "sys_color_primary_light",
        role.Light: "sys_color_border",
        role.Midlight: "sys_color_border_muted",
        role.Mid: "sys_color_border_muted",
        role.Dark: "sys_color_background",
        role.Shadow: "sys_color_background",
    }
    for palette_role, key in roles.items():
        palette.setColor(palette_role, _qcolor(tokens, key))
    disabled = QPalette.ColorGroup.Disabled
    for palette_role in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(disabled, palette_role, _qcolor(tokens, "sys_color_text_muted"))
    return palette


def _render_tick_png(color: str) -> bytes | None:
    """Paint the tick mark (#5b9bf8-style polyline) and return PNG bytes."""
    try:
        from PySide6.QtCore import QBuffer, QIODevice, Qt
        from PySide6.QtGui import QColor, QImage, QPainter, QPen

        image = QImage(24, 18, QImage.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color))
        pen.setWidth(4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(_tick_points())
        painter.end()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        return bytes(buffer.data())
    except Exception:
        return None


def _write_checkbox_cache_file(data: bytes, extension: str) -> str:
    """Write a checkbox asset to a per-user, locked-down cache file."""
    import hashlib
    import os
    import stat
    import tempfile
    from pathlib import Path

    digest = hashlib.sha256(data).hexdigest()[:16]
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    cache_dir = Path(tempfile.gettempdir()) / f"system-sl-checkboxes-{uid}"
    if cache_dir.is_symlink():
        raise OSError("checkbox cache directory is a symlink")
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(cache_dir)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("checkbox cache path is not a directory")
    if hasattr(os, "getuid"):
        if info.st_uid != os.getuid():
            raise OSError("checkbox cache directory belongs to another user")
        os.chmod(cache_dir, 0o700)
    target = cache_dir / f"check-{digest}{extension}"
    if target.is_symlink():
        raise OSError("checkbox cache entry is a symlink")
    if not target.is_file():
        fd, staging = tempfile.mkstemp(
            prefix=f".check-{digest}.", suffix=".tmp", dir=str(cache_dir)
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(staging, 0o600)
            os.replace(staging, target)
        except Exception:
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(staging)
            except OSError:
                pass
            raise
    return f"url({target.as_posix()})"


def _checkmark_uri(color: str) -> str:
    """Stylesheet image URL for checkbox ticks.

    ``data:`` URIs (SVG or PNG) silently fail to render as indicator
    images in Qt stylesheets — verified by pixel-diffing renders — so
    the painted tick is written to a content-addressed cache file and
    referenced by path. If PNG rendering is unavailable, an SVG asset is
    written to the same cache directory; a data URI is returned only if
    writing the cache file itself fails.
    """
    png = _render_tick_png(color)
    if png is not None:
        try:
            return _write_checkbox_cache_file(png, ".png")
        except Exception:
            pass
    svg = (
        '<svg width="14" height="11" viewBox="0 0 12 9" fill="none" '
        'xmlns="http://www.w3.org/2000/svg">'
        '<path d="M1 4.5L4.5 8L11 1" stroke="' + color + '" stroke-width="2.5" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    svg_bytes = svg.encode("utf-8")
    try:
        return _write_checkbox_cache_file(svg_bytes, ".svg")
    except Exception:
        encoded = base64.b64encode(svg_bytes).decode("ascii")
        return f"url(data:image/svg+xml;base64,{encoded})"


def _render_close_png(color: str) -> bytes | None:
    """Paint a small monochrome xmark for native ``QTabBar::close-button``."""
    try:
        from PySide6.QtCore import QBuffer, QIODevice, QPoint, Qt
        from PySide6.QtGui import QColor, QImage, QPainter, QPen

        image = QImage(16, 16, QImage.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color))
        pen.setWidth(2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPoint(4, 4), QPoint(12, 12))
        painter.drawLine(QPoint(12, 4), QPoint(4, 12))
        painter.end()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        return bytes(buffer.data())
    except Exception:
        return None


def _close_icon_uri(color: str) -> str:
    """Stylesheet URL for the themed tab close xmark (file cache, not data URI)."""
    png = _render_close_png(color)
    if png is not None:
        try:
            import hashlib
            import os
            import tempfile
            from pathlib import Path

            digest = hashlib.sha256(png).hexdigest()[:16]
            cache_dir = Path(tempfile.gettempdir()) / "system-sl-checkboxes"
            cache_dir.mkdir(parents=True, exist_ok=True)
            target = cache_dir / f"close-{digest}.png"
            if not target.is_file():
                staging = cache_dir / f".close-{digest}.{os.getpid()}.tmp"
                staging.write_bytes(png)
                os.replace(staging, target)
            return f"url({target.as_posix()})"
        except Exception:
            pass
    return "none"


def _render_chevron_png(color: str, up: bool = False) -> bytes | None:
    """Paint a small monochrome chevron for spinbox / date-edit arrows."""
    try:
        from PySide6.QtCore import QBuffer, QIODevice, QPoint, Qt
        from PySide6.QtGui import QColor, QImage, QPainter, QPen

        image = QImage(12, 12, QImage.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color))
        pen.setWidth(2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        try:
            if up:
                painter.drawLine(QPoint(3, 8), QPoint(6, 5))
                painter.drawLine(QPoint(6, 5), QPoint(9, 8))
            else:
                painter.drawLine(QPoint(3, 4), QPoint(6, 7))
                painter.drawLine(QPoint(6, 7), QPoint(9, 4))
        finally:
            painter.end()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        return bytes(buffer.data())
    except Exception:
        return None


def _chevron_icon_uri(color: str, up: bool = False) -> str:
    """Stylesheet URL for a themed up/down chevron (cached file, SVG fallback)."""
    png = _render_chevron_png(color, up)
    if png is not None:
        try:
            import hashlib
            import os
            import tempfile
            from pathlib import Path

            digest = hashlib.sha256(png).hexdigest()[:16]
            cache_dir = Path(tempfile.gettempdir()) / "system-sl-checkboxes"
            cache_dir.mkdir(parents=True, exist_ok=True)
            direction = "up" if up else "down"
            target = cache_dir / f"chevron-{direction}-{digest}.png"
            if not target.is_file():
                staging = cache_dir / f".chevron-{direction}-{digest}.{os.getpid()}.tmp"
                staging.write_bytes(png)
                os.replace(staging, target)
            return f"url({target.as_posix()})"
        except Exception:
            pass
    path = "M3 8L6 5L9 8" if up else "M3 4L6 7L9 4"
    svg = (
        '<svg width="12" height="12" viewBox="0 0 12 12" fill="none" '
        'xmlns="http://www.w3.org/2000/svg">'
        f'<path d="{path}" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"url(data:image/svg+xml;base64,{encoded})"


def _tick_points():
    from PySide6.QtCore import QPoint

    return [QPoint(3, 10), QPoint(9, 16), QPoint(21, 4)]

def get_stylesheet(t=None):
    """Generate the QSS string for a token dictionary."""
    t = derive_tokens(t)

    checked_mark = _checkmark_uri(t["sys_color_primary"])
    disabled_mark = _checkmark_uri(t["sys_color_text_muted"])
    arrow_up = _chevron_icon_uri(t["sys_color_button_text"], up=True)
    arrow_down = _chevron_icon_uri(t["sys_color_button_text"], up=False)
    arrow_up_muted = _chevron_icon_uri(t["sys_color_text_muted"], up=True)
    arrow_down_muted = _chevron_icon_uri(t["sys_color_text_muted"], up=False)

    return f"""
/* === THE SYSTEM theme === */

QWidget {{
    background-color: {t['sys_color_surface']};
    color: {t['sys_color_text_main']};
    font-family: "Geist", "Inter", "Segoe UI", "Noto Sans", "DejaVu Sans", sans-serif;
    font-size: 13px;
}}

QWidget#mainCanvas {{
    background: transparent;
}}

QMainWindow, QDialog {{
    background-color: {t['sys_color_ambient_a']};
}}

QLabel {{
    background-color: transparent;
    color: {t['sys_color_text_secondary']};
}}

/* --- Standing notice: explains why ranking is degraded --- */
QLabel#profileHint {{
    color: {t['sys_color_text_secondary']};
    font-size: 11px;
    padding: 4px 6px;
    border-left: 2px solid {t['sys_color_primary_dim']};
}}

/* --- Buttons --- */
QPushButton {{
    background-color: {t['sys_color_primary_soft']};
    color: {t['sys_color_button_text']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_sm']};
    padding: 6px 14px;
    font-weight: 600;
}}

QPushButton:hover {{
    background-color: {t['sys_color_primary_hover']};
    color: {t['sys_color_text_highlight']};
    border: 1px solid {t['sys_color_accent_data']};
}}

QPushButton:focus {{
    border: 2px solid {t['sys_color_accent_data']};
}}

QPushButton:pressed {{
    background-color: {t['sys_color_primary_pressed']};
    border: 1px solid {t['sys_color_primary_light']};
}}

QPushButton:checked {{
    background-color: {t['sys_color_primary_pressed']};
    color: {t['sys_color_text_highlight']};
    border: 1px solid {t['sys_color_primary']};
}}

QPushButton:disabled {{
    background-color: {t['sys_color_disabled_surface']};
    color: {t['sys_color_text_muted']};
    border: 1px solid {t['sys_color_border_subtle']};
}}

/* --- Sidebar collapse button: outlined so its edge lines up with the column --- */
QPushButton#sidebarToggle {{
    background-color: transparent;
    border: 1px solid {t['sys_color_border']};
    padding: 0px;
}}

QPushButton#sidebarToggle:hover {{
    background-color: {t['sys_color_primary_hover']};
    border: 1px solid {t['sys_color_primary']};
}}

QPushButton#sidebarToggle:pressed {{
    background-color: {t['sys_color_primary_pressed']};
    border: 1px solid {t['sys_color_primary_light']};
}}

/* --- Settings window --- */
QTabWidget::pane {{
    border: 1px solid {t['sys_color_border']};
}}

QTabBar::tab {{
    background-color: transparent;
    color: {t['sys_color_text_secondary']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_sm']} {t['radius_sm']} 0px 0px;
    padding: 7px 18px;
    margin-right: 4px;
}}

QTabBar::tab:hover {{
    background-color: {t['sys_color_surface_hover']};
    color: {t['sys_color_text_main']};
}}

QTabBar::tab:selected {{
    background-color: {t['sys_color_surface_raised']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_border_hairline']};
}}

QTabBar::tab:focus {{
    border: 2px solid {t['sys_color_primary']};
}}

QTabBar::tab:disabled {{
    color: {t['sys_color_text_muted']};
}}

/* --- Main tab workspace: calm segmented pill tab bar --- */
/* Browser-style focused tabs: active tab merges into the pane surface below. */
QTabWidget#mainTabs::pane {{
    background-color: {t['sys_color_surface']};
    border: 1px solid {t['sys_color_border_default']};
    border-top: none;
    border-radius: 0px {t['radius_md']} {t['radius_md']} {t['radius_md']};
}}

QTabWidget#mainTabs > QTabBar {{
    background-color: transparent;
    border: none;
    padding: 6px 6px 0px 6px;
}}

QTabWidget#mainTabs > QTabBar::tab {{
    background-color: transparent;
    border: 1px solid transparent;
    border-bottom: none;
    border-radius: 9px 9px 0px 0px;
    color: {t['sys_color_text_muted']};
    /* 9px vertical padding makes the tab 36px tall so QTabWidget's pane
       starts flush with the 36px bar (which hosts the corner controls). */
    padding: 9px 20px 9px 14px;
    margin-right: 2px;
    margin-bottom: -1px;
}}

QTabWidget#mainTabs > QTabBar::tab:hover {{
    background-color: {t['sys_color_surface_hover']};
    color: {t['sys_color_text_secondary']};
}}

QTabWidget#mainTabs > QTabBar::tab:selected {{
    background-color: {t['sys_color_surface']};
    border: 1px solid {t['sys_color_border_default']};
    /* Flush merge into the pane: the pane draws no border-top and the tab
       draws no border-bottom, so the two surfaces meet with zero seam and
       no double hairline; the tab's -1px bottom margin tucks its background
       over the join. */
    border-bottom: none;
    color: {t['sys_color_text_main']};
    font-weight: 600;
}}

/* Native QTabBar close button: explicitly themed to never leak Qt's grey/red default. */
QTabBar::close-button {{
    image: {_close_icon_uri(t['sys_color_text_muted'])};
    subcontrol-position: right;
    width: 16px;
    height: 16px;
    margin-right: 4px;
    border: none;
    background-color: transparent;
    border-radius: 4px;
}}
QTabBar::close-button:hover {{
    image: {_close_icon_uri(t['sys_color_text_main'])};
    background-color: {t['sys_color_primary_soft']};
}}
QTabBar::close-button:selected {{
    image: {_close_icon_uri(t['sys_color_text_secondary'])};
    background-color: transparent;
}}
QTabBar::close-button:selected:hover {{
    image: {_close_icon_uri(t['sys_color_text_main'])};
    background-color: {t['sys_color_primary_soft']};
}}

/* Themed close button supplied by the tab workspace (qtawesome xmark). */
QToolButton#tabClose {{
    background-color: transparent;
    border: none;
    padding: 0px 6px 0px 0px;
}}

QToolButton#tabClose:hover {{
    background-color: {t['sys_color_primary_soft']};
    border-radius: 4px;
}}

QToolButton#tabClose:pressed {{
    background-color: {t['sys_color_primary_hover']};
    border-radius: 4px;
}}

/* Overflow scroll buttons for long tab strips. */
QTabWidget#mainTabs > QTabBar::scroller {{
    background-color: transparent;
}}
QToolButton#mainTabs_scroller {{
    background-color: {t['sys_color_surface']};
    border: none;
    color: {t['sys_color_text_secondary']};
}}

/* The single Hide/Show Agent toggle shares the sidebarToggle chrome; the
   corner row centers it with the Low-Energy pill via the layout margins. */
QTabWidget#mainTabs QPushButton#sidebarToggle {{
    margin: 0px;
}}

/* Wide, clearly grabbable divider between the tab workspace and Agent dock. */
QSplitter#mainSplitter::handle {{
    background-color: {t['sys_color_border']};
    margin: 2px 0px;
}}
QSplitter#mainSplitter::handle:hover {{
    background-color: {t['sys_color_primary']};
}}

QLabel#detachedTitle {{
    color: {t['sys_color_button_text']};
    font-weight: bold;
}}

QLabel#settingsHeading {{
    color: {t['sys_color_button_text']};
    font-weight: bold;
}}

QLabel#themeStatus {{
    color: {t['sys_color_alert']};
    font-size: 11px;
}}

QLabel#themePreviewCaption {{
    color: {t['sys_color_text_secondary']};
    font-size: 11px;
}}

/* --- Checkbox --- */
QCheckBox {{
    color: {t['sys_color_text_secondary']};
    spacing: 10px;
    background-color: transparent;
    font-size: 13px;
}}

QCheckBox::indicator {{
    width: 18px;
    height: 18px;
    border: 2px solid {t['sys_color_border']};
    border-radius: 4px;
    background-color: {t['sys_color_surface']};
    image: none;
}}

QCheckBox::indicator:hover {{
    border: 2px solid {t['sys_color_primary']};
}}

QCheckBox::indicator:checked {{
    background-color: {t['sys_color_surface']};
    border: 2px solid {t['sys_color_primary']};
    image: {checked_mark};
}}

QCheckBox::indicator:disabled {{
    background-color: {t['sys_color_background']};
    border: 2px solid {t['sys_color_border_muted']};
    color: {t['sys_color_text_muted']};
}}

QCheckBox::indicator:checked:disabled {{
    background-color: {t['sys_color_background']};
    border: 2px solid {t['sys_color_border_muted']};
    image: {disabled_mark};
}}

/* --- Text inputs --- */
QLineEdit, QDateEdit, QDateTimeEdit, QTimeEdit, QTextEdit, QComboBox,
QSpinBox, QDoubleSpinBox, QPlainTextEdit {{
    background-color: {t['sys_color_interactive']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_sm']};
    padding: 5px 8px;
    selection-background-color: {t['sys_color_border']};
    selection-color: {t['sys_color_selection_text']};
}}

/* Reserve the right-hand column for the themed spin arrows. */
QSpinBox, QDoubleSpinBox, QTimeEdit {{
    padding-right: 24px;
}}

QLineEdit:focus, QDateEdit:focus, QDateTimeEdit:focus, QTimeEdit:focus,
QTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,
QPlainTextEdit:focus {{
    border: 1px solid {t['sys_color_accent_data']};
}}

QLineEdit:disabled, QDateEdit:disabled, QDateTimeEdit:disabled,
QTimeEdit:disabled, QComboBox:disabled, QTextEdit:disabled,
QSpinBox:disabled, QDoubleSpinBox:disabled, QPlainTextEdit:disabled {{
    background-color: {t['sys_color_disabled_surface']};
    color: {t['sys_color_text_muted']};
    border: 1px solid {t['sys_color_border_subtle']};
}}

/* --- Spin box arrows: QSS needs explicit chevrons or Qt paints empty slivers --- */
QSpinBox::up-button, QDoubleSpinBox::up-button, QTimeEdit::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 18px;
    border: none;
    border-left: 1px solid {t['sys_color_edge_light']};
    border-top-right-radius: {t['radius_sm']};
    background-color: transparent;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button, QTimeEdit::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 18px;
    border: none;
    border-left: 1px solid {t['sys_color_edge_light']};
    border-bottom-right-radius: {t['radius_sm']};
    background-color: transparent;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover,
QTimeEdit::up-button:hover, QTimeEdit::down-button:hover {{
    background-color: {t['sys_color_primary_soft']};
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow, QTimeEdit::up-arrow {{
    image: {arrow_up};
    width: 8px;
    height: 8px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow, QTimeEdit::down-arrow {{
    image: {arrow_down};
    width: 8px;
    height: 8px;
}}
QSpinBox:disabled::up-arrow, QDoubleSpinBox:disabled::up-arrow,
QTimeEdit:disabled::up-arrow {{
    image: {arrow_up_muted};
}}
QSpinBox:disabled::down-arrow, QDoubleSpinBox:disabled::down-arrow,
QTimeEdit:disabled::down-arrow {{
    image: {arrow_down_muted};
}}

/* --- Inline task confirmation bar --- */
QFrame#taskConfirmBar {{
    background-color: {t['sys_color_glass_raised']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_md']};
}}
QFrame#taskConfirmBar QLabel {{
    color: {t['sys_color_text_main']};
    border: none;
    background: transparent;
}}

/* --- Tasks window bottom action bar --- */
QFrame#bottomBar, QFrame#taskComposer {{
    background-color: {t['sys_color_interactive']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_md']};
}}

QLabel#barHint {{
    color: {t['sys_color_text_muted']};
    font-size: 11px;
}}

/* --- Queued messages badge --- */
QLabel#queueBadge {{
    color: {t['sys_color_text_secondary']};
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_pill']};
    padding: 2px 9px;
    font-size: 11px;
}}
QLabel#queueBadge:hover {{
    color: {t['sys_color_accent_data']};
}}

/* --- List widget (task list) --- */
QListWidget {{
    background-color: {t['sys_color_glass_raised']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_md']};
    outline: 0;
}}

QListWidget::item {{
    padding: 6px 8px;
    border-bottom: 1px solid {t['sys_color_border_subtle']};
}}

QListWidget::item:hover {{
    background-color: {t['sys_color_primary_dim']};
}}

QListWidget::item:selected {{
    background-color: {t['sys_color_primary_hover']};
    color: {t['sys_color_text_highlight']};
    border-left: 2px solid {t['sys_color_primary']};
}}

/* --- Sliders --- */
QSlider:horizontal {{
    height: 22px;
}}
QSlider::groove:horizontal {{
    height: 4px;
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: {t['radius_pill']};
}}
QSlider::sub-page:horizontal {{
    background-color: {t['sys_color_primary']};
    border-radius: {t['radius_pill']};
}}
QSlider::add-page:horizontal {{
    background-color: {t['sys_color_surface_raised']};
    border-radius: {t['radius_pill']};
}}
QSlider::handle:horizontal {{
    width: 14px;
    height: 14px;
    margin: -6px 0;
    background-color: {t['sys_color_primary']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_pill']};
}}
QSlider::handle:horizontal:hover {{
    background-color: {t['sys_color_primary_light']};
}}
QSlider::handle:horizontal:disabled {{
    background-color: {t['sys_color_text_muted']};
}}

/* --- Progress bar --- */
QProgressBar {{
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: {t['radius_pill']};
    text-align: center;
    color: {t['sys_color_text_secondary']};
    height: 22px;
    font-size: 12px;
}}

QProgressBar::chunk {{
    background-color: {t['sys_color_primary']};
    border-radius: {t['radius_pill']};
}}

/* --- Combo box popup --- */
QComboBox::drop-down {{
    border: none;
    width: 18px;
    background-color: transparent;
}}

QComboBox::down-arrow {{
    background: transparent;
    image: none;
    width: 0px;
    height: 0px;
    margin-right: 14px;
}}

QComboBox QAbstractItemView {{
    background-color: {t['sys_color_surface_raised']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_border']};
    selection-background-color: {t['sys_color_primary_dim']};
    selection-color: {t['sys_color_text_highlight']};
}}

/* --- Date edit / calendar popup --- */
QDateEdit::drop-down, QDateTimeEdit::drop-down {{
    subcontrol-origin: border;
    subcontrol-position: right;
    border: none;
    border-left: 1px solid {t['sys_color_edge_light']};
    width: 18px;
}}
QDateEdit::down-arrow, QDateTimeEdit::down-arrow {{
    image: {arrow_down};
    width: 8px;
    height: 8px;
}}

QCalendarWidget {{
    background-color: {t['sys_color_surface_raised']};
}}

QCalendarWidget QWidget {{
    background-color: {t['sys_color_surface_raised']};
    color: {t['sys_color_text_main']};
}}

QCalendarWidget QWidget#qt_calendar_navigationbar {{
    background-color: {t['sys_color_background']};
}}

QCalendarWidget QToolButton {{
    color: {t['sys_color_text_highlight']};
    background-color: transparent;
    border: 1px solid transparent;
    padding: 4px 8px;
}}

QCalendarWidget QToolButton:hover {{
    background-color: {t['sys_color_primary_hover']};
    border: 1px solid {t['sys_color_primary']};
}}

QCalendarWidget QSpinBox {{
    background-color: {t['sys_color_surface_raised']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_border']};
}}

QCalendarWidget QAbstractItemView:enabled {{
    background-color: {t['sys_color_surface_raised']};
    color: {t['sys_color_text_main']};
    selection-background-color: {t['sys_color_primary_hover']};
    selection-color: {t['sys_color_selection_text']};
}}

QCalendarWidget QAbstractItemView:disabled {{
    color: {t['sys_color_text_muted']};
}}

/* --- Scrollbars --- */
QScrollBar:vertical {{
    background-color: transparent;
    width: 10px;
    border: none;
    margin: 2px;
}}

QScrollBar::handle:vertical {{
    background-color: {t['sys_color_border']};
    min-height: 24px;
    border: none;
    border-radius: 5px;
}}

QScrollBar::handle:vertical:hover {{
    background-color: {t['sys_color_text_muted']};
}}

QScrollBar:horizontal {{
    background-color: transparent;
    height: 10px;
    border: none;
    margin: 2px;
}}

QScrollBar::handle:horizontal {{
    background-color: {t['sys_color_border']};
    min-width: 24px;
    border: none;
    border-radius: 5px;
}}

QScrollBar::handle:horizontal:hover {{
    background-color: {t['sys_color_text_muted']};
}}

QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
    width: 0;
    height: 0;
    background: none;
    border: none;
}}

/* --- Message boxes --- */
QMessageBox {{
    background-color: {t['sys_color_background']};
}}

QMessageBox QLabel {{
    color: {t['sys_color_text_main']};
    background-color: transparent;
}}

/* --- Menus / context menus --- */
QMenu {{
    background-color: {t['sys_color_surface_raised']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: {t['radius_sm']};
    padding: 4px;
}}

QMenu::item {{
    padding: 6px 16px;
    border-radius: 6px;
}}

QMenu::item:selected {{
    background-color: {t['sys_color_primary_soft']};
    color: {t['sys_color_text_highlight']};
}}

/* --- Daily Intel --- */
QLabel#intelHeading {{
    color: {t['sys_color_primary']};
    font-size: 22px;
    font-weight: bold;
}}

QLabel#intelDate {{
    color: {t['sys_color_text_secondary']};
    font-size: 12px;
}}

QLabel#intelMeta {{
    color: {t['sys_color_text_muted']};
    font-size: 11px;
}}

QLabel#intelSection {{
    color: {t['sys_color_primary']};
    font-size: 15px;
    font-weight: bold;
}}

QLabel#intelSectionSub {{
    color: {t['sys_color_text_muted']};
    font-size: 11px;
}}

QFrame#intelCard {{
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: {t['radius_md']};
}}

QFrame#intelCard:hover {{
    background-color: {t['sys_color_surface_hover']};
    border: 1px solid {t['sys_color_border']};
}}

QLabel#intelTitle {{
    color: {t['sys_color_text_main']};
    font-size: 15px;
    font-weight: bold;
}}

QLabel#intelBadge {{
    color: {t['sys_color_button_text']};
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_pill']};
    font-size: 10px;
    font-weight: 600;
    padding: 2px 8px;
}}

QLabel#intelRelevance {{
    color: {t['sys_color_text_highlight']};
    font-size: 11px;
    font-weight: bold;
}}

QLabel#intelKicker {{
    color: {t['sys_color_text_muted']};
    font-size: 10px;
    font-weight: bold;
}}

QLabel#intelBody {{
    color: {t['sys_color_text_secondary']};
    font-size: 12px;
}}

QLabel#intelWhy {{
    color: {t['sys_color_text_main']};
    font-size: 12px;
}}

QLabel#intelReason {{
    color: {t['sys_color_text_muted']};
    font-size: 10px;
}}

QLabel#intelWarning {{
    color: {t['sys_color_alert']};
    font-size: 11px;
}}

QFrame#intelSuggestion {{
    background-color: {t['sys_color_primary_soft']};
    border-left: 2px solid {t['sys_color_primary']};
    border-radius: 0px {t['radius_sm']} {t['radius_sm']} 0px;
}}

QLabel#intelSuggestionText {{
    color: {t['sys_color_text_secondary']};
    font-size: 11px;
}}

QLabel#intelState {{
    color: {t['sys_color_text_main']};
    font-size: 14px;
    font-weight: 600;
}}
QFrame#intelStateCard {{
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_lg']};
}}
QPushButton#intelEnablePrimary, QPushButton#confirmPrimary {{
    background-color: {t['sys_color_primary']};
    border: none;
    color: {t['sys_color_on_primary']};
    font-weight: 600;
}}
QPushButton#intelEnablePrimary:hover, QPushButton#confirmPrimary:hover {{
    background-color: {t['sys_color_primary_light']};
    color: {t['sys_color_on_primary']};
}}

QPushButton#intelChip {{
    padding: 4px 12px;
    min-height: 22px;
    font-size: 11px;
    font-weight: 500;
    color: {t['sys_color_text_secondary']};
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_pill']};
}}

QPushButton#intelChip:hover {{
    background-color: {t['sys_color_surface_hover']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_border_hairline']};
}}

QPushButton#intelChip:checked {{
    background-color: {t['sys_color_primary_soft']};
    color: {t['sys_color_text_highlight']};
    border: 1px solid {t['sys_color_primary']};
}}

QPushButton#intelAction {{
    padding: 4px 8px;
    font-size: 11px;
    font-weight: normal;
}}

QPushButton#intelAction:checked {{
    background-color: {t['sys_color_primary_pressed']};
    color: {t['sys_color_text_highlight']};
    border: 1px solid {t['sys_color_primary']};
}}

QProgressBar#intelProgress {{
    border: 1px solid {t['sys_color_border']};
    background-color: {t['sys_color_surface_raised']};
    height: 4px;
    text-align: center;
}}

QProgressBar#intelProgress::chunk {{
    background-color: {t['sys_color_primary']};
}}

/* --- Tooltips --- */
QToolTip {{
    background-color: {t['sys_color_surface_raised']};
    color: {t['sys_color_text_main']};
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: {t['radius_sm']};
    padding: 5px 8px;
}}
""" + get_sidebar_stylesheet(t) + get_chip_stylesheet(t) + get_dialog_stylesheet(t) + get_composer_stylesheet(t)


# --- Shared QSS builders for widget-specific surfaces -------------------------
# Pages call these from refresh_theme(tokens) instead of embedding hardcoded
# stylesheets, so live theme switching stays consistent across all 4 modes.


def get_chip_stylesheet(t=None) -> str:
    """Token-driven QSS for quote/attachment chips and status pills."""
    t = derive_tokens(t)
    return f"""
QFrame#quoteChip, QFrame#attachmentChip, QPushButton#statusChip {{
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_pill']};
    color: {t['sys_color_text_secondary']};
    padding: 2px 8px;
    font-size: 11px;
}}
QFrame#quoteChip {{
    border-left: 3px solid {t['sys_color_primary']};
}}
QFrame#quoteChip:hover, QFrame#attachmentChip:hover, QPushButton#statusChip:hover {{
    background-color: {t['sys_color_surface_hover']};
    border: 1px solid {t['sys_color_border_hairline']};
    color: {t['sys_color_text_main']};
}}
QLabel#chipText {{
    color: {t['sys_color_text_main']};
    background: transparent;
    border: none;
    font-size: 11px;
}}
QPushButton#chipRemove {{
    background: transparent;
    border: none;
    border-radius: 9px;
}}
QPushButton#chipRemove:hover {{
    background: {t['sys_color_alert']};
}}
QPushButton#statusChip:checked {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_primary']};
    color: {t['sys_color_text_highlight']};
}}
QFrame#goalStateChip {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: {t['radius_pill']};
    padding: 2px 8px;
}}
QLabel#goalStateText {{
    color: {t['sys_color_text_highlight']};
    font-weight: 600;
    font-size: 11px;
}}
QLabel#quadrantTitle {{
    color: {t['sys_color_text_secondary']};
    font-weight: 600;
    font-size: 11px;
    letter-spacing: 1px;
}}
QListWidget#quadrantList {{
    background: transparent;
    border: none;
    outline: none;
}}
QListWidget#quadrantList::item {{
    background: transparent;
    border: none;
    padding: 2px 4px;
}}
QListWidget#quadrantList::item:selected {{
    background-color: {t['sys_color_primary_soft']};
    color: {t['sys_color_text_highlight']};
}}
QWidget#matrixRoot {{
    background-color: {t['sys_color_background']};
}}
QPushButton#lowEnergyChip {{
    background: transparent;
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: {t['radius_pill']};
    color: {t['sys_color_text_secondary']};
    padding: 2px 8px;
    font-size: 11px;
}}
QPushButton#lowEnergyChip:checked {{
    background-color: {t['sys_color_primary_soft']};
    border-color: {t['sys_color_primary']};
    color: {t['sys_color_text_highlight']};
}}
QLabel#goalsHeader {{
    color: {t['sys_color_text_main']};
    font-size: 16px;
    font-weight: 600;
}}
QLabel#goalsSubtitle {{
    color: {t['sys_color_text_secondary']};
    font-size: 12px;
}}
QLabel#goalsEmpty {{
    color: {t['sys_color_text_muted']};
    font-size: 12px;
    padding: 24px;
}}
QFrame#quadrantPanelQ4 {{
    background-color: {t['sys_color_warning_soft']};
    border-radius: {t['radius_sm']};
}}
QTableWidget::item {{
    padding: 5px 8px;
    border-bottom: 1px solid {t['sys_color_border_subtle']};
}}
QFrame#dialogCard {{
    background-color: {t['sys_color_interactive']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_md']};
}}
QLabel#batchHeader {{
    color: {t['sys_color_text_main']};
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#themeModeCard {{
    background-color: {t['sys_color_surface']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_md']};
    text-align: left;
    padding: 0px;
}}
QPushButton#themeModeCard:hover {{
    background-color: {t['sys_color_surface_hover']};
    border: 1px solid {t['sys_color_border_hairline']};
}}
QPushButton#themeModeCard:checked {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_primary']};
}}
QLabel#themeModeCardTitle {{
    color: {t['sys_color_text_main']};
    font-size: 12px;
    font-weight: 600;
}}
QLabel#themeModeCardSubtitle {{
    color: {t['sys_color_text_muted']};
    font-size: 10px;
}}
"""


def get_composer_stylesheet(t=None) -> str:
    """Token-driven QSS for the unified command header and elevated composer."""
    t = derive_tokens(t)
    return f"""
QFrame#chatCommandBar {{
    background-color: {t['sys_color_glass']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_sm']};
    margin-bottom: 6px;
}}
QComboBox#modelSelector {{
    background-color: transparent;
    color: {t['sys_color_text_main']};
    border: 1px solid transparent;
    border-radius: {t['radius_pill']};
    padding: 0px 26px 0px 10px;
    font-size: 13px;
    font-weight: 600;
}}
QComboBox#modelSelector:hover {{
    background-color: {t['sys_color_surface_hover']};
    border: 1px solid {t['sys_color_edge_light']};
}}
QComboBox#modelSelector:focus {{
    border: 1px solid {t['sys_color_accent_data']};
}}
QComboBox#modelSelector:disabled {{
    background-color: transparent;
    border: 1px solid transparent;
    color: {t['sys_color_text_muted']};
}}
QComboBox#modelSelector::drop-down {{
    border: none;
    width: 24px;
    background-color: transparent;
}}
QComboBox#modelSelector::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
    margin-right: 0px;
}}
QPushButton#chatHeaderButton {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 9px;
    padding: 0px;
    color: {t['sys_color_text_secondary']};
}}
QPushButton#chatHeaderButton:hover {{
    background-color: {t['sys_color_surface_hover']};
    border: 1px solid {t['sys_color_edge_light']};
    color: {t['sys_color_text_main']};
}}
QPushButton#chatHeaderButton:pressed {{
    background-color: {t['sys_color_primary_pressed']};
}}
QPushButton#chatHeaderButton:focus {{
    border: 1px solid {t['sys_color_accent_data']};
}}
QPushButton#chatHeaderButton:disabled {{
    background-color: transparent;
    border: 1px solid transparent;
}}
QFrame#chatEmptyState {{
    background-color: {t['sys_color_interactive']};
    border: 1px solid {t['sys_color_edge_light']};
    border-top: 1px solid {t['sys_color_top_highlight']};
    border-radius: {t['radius_md']};
}}
QLabel#emptyStateHint {{
    color: {t['sys_color_text_secondary']};
    background-color: transparent;
    border: none;
    font-size: 14px;
    font-weight: 400;
}}
QPushButton#starterPill {{
    background-color: {t['sys_color_data_soft']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_pill']};
    color: {t['sys_color_text_highlight']};
    padding: 7px 16px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#starterPill:hover {{
    background-color: {t['sys_color_surface_hover']};
    border: 1px solid {t['sys_color_accent_data']};
    color: {t['sys_color_text_main']};
}}
QPushButton#starterPill:pressed {{
    background-color: {t['sys_color_primary_pressed']};
}}
QFrame#composerCard, QFrame#taskComposer, QFrame#searchBar {{
    background-color: {t['sys_color_interactive']};
    border: 1px solid {t['sys_color_edge_light']};
    border-top: 1px solid {t['sys_color_top_highlight']};
    border-radius: {t['radius_md']};
}}
QFrame#composerCard[focused="true"] {{
    border: 1px solid {t['sys_color_accent_data']};
}}
QTextEdit#composerInput {{
    background-color: transparent;
    border: none;
    color: {t['sys_color_text_main']};
    padding: 2px 4px;
    font-size: 13px;
}}
QTextEdit#composerInput::placeholder {{
    color: {t['sys_color_text_secondary']};
}}
QPushButton#composerToggle {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: {t['radius_pill']};
    color: {t['sys_color_text_secondary']};
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#composerToggle:hover {{
    background-color: {t['sys_color_surface_hover']};
    color: {t['sys_color_text_main']};
}}
QPushButton#composerToggle:checked {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_edge_light']};
    color: {t['sys_color_text_highlight']};
}}
QPushButton#composerSend, QPushButton#composerStop {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: 16px;
    color: {t['sys_color_text_main']};
    padding: 0px;
    font-weight: 600;
}}
QPushButton#composerSend:hover {{
    background-color: {t['sys_color_primary_hover']};
    border: 1px solid {t['sys_color_accent_data']};
}}
QPushButton#composerSend:pressed {{
    background-color: {t['sys_color_primary_pressed']};
}}
QPushButton#composerSend:disabled {{
    background-color: transparent;
    border: 1px solid transparent;
}}
QPushButton#composerStop {{
    background-color: {t['sys_color_alert']};
    border: 1px solid transparent;
    color: {t['sys_color_on_alert']};
}}
QPushButton#composerStop:hover {{
    background-color: {t['sys_color_alert']};
}}
"""


def get_reasoning_stylesheet(t=None) -> str:
    """Token-driven QSS for the collapsible Thinking disclosure."""
    t = derive_tokens(t)
    return f"""
QTextEdit#reasoningView {{
    background-color: {t['sys_color_data_soft']};
    border: 1px solid {t['sys_color_edge_light']};
    border-left: 2px solid {t['sys_color_accent_data']};
    border-radius: {t['radius_sm']};
    color: {t['sys_color_text_secondary']};
    font-style: italic;
    font-size: 11px;
    padding: 6px 10px;
}}
"""


def get_usage_label_stylesheet(t=None) -> str:
    """Token-driven QSS for the chat usage/status caption."""
    t = derive_tokens(t)
    return f"""
QLabel#usageLabel {{
    color: {t['sys_color_text_muted']};
    background-color: transparent;
    font-size: 11px;
}}
"""


def get_sidebar_stylesheet(t=None) -> str:
    """Token-driven QSS for the collapsible sidebar rail and active nav pill."""
    t = derive_tokens(t)
    return f"""
QWidget#sidebarRail {{
    background-color: {t['sys_color_glass']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: 14px;
}}
QFrame#agentDock {{
    background-color: {t['sys_color_surface']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: 12px;
}}
QPushButton#sidebarNav {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: {t['radius_sm']};
    color: {t['sys_color_text_secondary']};
    font-weight: 500;
    padding: 6px 10px 6px 8px;
    /* Left-align icon+text so the icon column lines up with the 36px toggle. */
    text-align: left;
}}
QPushButton#sidebarNav:hover {{
    background-color: {t['sys_color_surface_hover']};
    color: {t['sys_color_text_main']};
}}
/* Active nav pill: uniform radius and a transparent 1px border so the
   translucent fill reads as a clean pill with no outline (and no geometry
   shift). A squared-off 3px border-left combined with an asymmetric
   "0px 8px 8px 0px" radius previously made the left corners collide with
   the border arc. */
QPushButton#sidebarNav:checked {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid transparent;
    border-radius: {t['radius_sm']};
    color: {t['sys_color_text_main']};
}}
QPushButton#sidebarNav:focus:unchecked {{
    border: 1px solid {t['sys_color_accent_data']};
}}
QPushButton#sidebarNav[railCollapsed="true"],
QPushButton#themeQuick[railCollapsed="true"] {{
    padding: 0px 10px;
    text-align: center;
}}
QPushButton#themeQuick {{
    background-color: transparent;
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_sm']};
    color: {t['sys_color_text_secondary']};
    padding: 6px 10px 6px 8px;
    text-align: left;
}}
QPushButton#themeQuick:hover {{
    background-color: {t['sys_color_surface_hover']};
    color: {t['sys_color_text_main']};
}}
"""


def get_theme_swatch_stylesheet(t=None) -> str:
    """Token-driven QSS for the ThemePreview colour swatches."""
    t = derive_tokens(t)
    return f"""
QFrame#themeSwatch {{
    border: 1px solid {t['sys_color_border_hairline']};
    border-radius: 4px;
}}
"""


def get_dialog_stylesheet(t=None) -> str:
    """Token-driven QSS for popup dialogs, status chips and elevated headers."""
    t = derive_tokens(t)
    return f"""
QDialog {{
    background-color: {t['sys_color_background']};
}}
QLabel#statusChip {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_pill']};
    color: {t['sys_color_text_highlight']};
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#statusChipWarning {{
    background-color: {t['sys_color_warning_soft']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_pill']};
    color: {t['sys_color_warning']};
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}
"""


def get_activity_stylesheet(t=None) -> str:
    """Token-driven QSS for the Activity dashboard hierarchy and selection."""
    t = derive_tokens(t)
    return f"""
QWidget#activityRoot {{
    background-color: {t['sys_color_background']};
}}
QLabel#activityHeading {{
    color: {t['sys_color_text_main']};
    font-size: 16px;
    font-weight: 600;
    letter-spacing: 0.5px;
}}
QLabel#activitySub, QLabel#activityFooter {{
    color: {t['sys_color_text_muted']};
    font-size: 11px;
}}
QLabel#activityPrivacy {{
    color: {t['sys_color_success']};
    font-size: 11px;
}}
QLabel#activityDate {{
    color: {t['sys_color_text_main']};
    font-size: 13px;
    font-weight: 600;
    padding: 0 4px;
}}
QLabel#activityKpi, QLabel#activityKpiFocus {{
    color: {t['sys_color_text_secondary']};
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_pill']};
    padding: 4px 12px;
    font-size: 12px;
}}
QLabel#activityKpiFocus {{
    color: {t['sys_color_accent_data']};
    background-color: {t['sys_color_data_soft']};
    border: 1px solid {t['sys_color_edge_light']};
    font-weight: 600;
}}
QLabel#activityMeta {{
    color: {t['sys_color_text_muted']};
    font-size: 11px;
}}
QLabel#activitySection {{
    color: {t['sys_color_text_secondary']};
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 1px;
}}
QFrame#activityPanel {{
    background-color: {t['sys_color_surface']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_md']};
}}
QFrame#activityBanner {{
    background-color: {t['sys_color_primary_soft']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_sm']};
}}
QLabel#activityBannerText {{
    color: {t['sys_color_text_main']};
    font-size: 12px;
}}
QLabel#activityEmpty {{
    color: {t['sys_color_text_secondary']};
    font-size: 12px;
    font-weight: 600;
    padding: 6px;
}}
QFrame#activityEmptyCard {{
    background-color: {t['sys_color_interactive']};
    border: 1px solid {t['sys_color_edge_light']};
    border-radius: {t['radius_md']};
}}
QLabel#activityTitleName {{
    color: {t['sys_color_text_main']};
    font-size: 12px;
}}
QLabel#activityTitleTime {{
    color: {t['sys_color_text_secondary']};
    font-size: 12px;
    font-weight: 600;
}}
QLabel#activityTitleMeta {{
    color: {t['sys_color_text_muted']};
    font-size: 10px;
}}
QLabel#activityShort {{
    color: {t['sys_color_text_muted']};
    font-size: 11px;
}}
QToolButton#activityExpander {{
    color: {t['sys_color_text_secondary']};
    background: transparent;
    border: none;
    padding: 1px 0;
    font-size: 11px;
}}
QToolButton#activityExpander:hover {{
    color: {t['sys_color_text_highlight']};
}}
QToolButton#activityExpander:checked,
QToolButton#activityExpander:pressed {{
    background: transparent;
    border: none;
}}
QLabel#activitySpan {{
    color: {t['sys_color_text_secondary']};
    font-size: 11px;
    padding: 1px 0;
}}
QFrame#activityCard {{
    background-color: {t['sys_color_surface_raised']};
    border: 1px solid {t['sys_color_border_subtle']};
    border-radius: {t['radius_sm']};
}}
QFrame#activityCardActive {{
    background-color: {t['sys_color_data_soft']};
    border: 1px solid {t['sys_color_edge_light']};
    border-left: 3px solid {t['sys_color_accent_data']};
    border-radius: {t['radius_sm']};
}}
QTableWidget {{
    background: transparent;
    color: {t['sys_color_text_main']};
    border: none;
    gridline-color: transparent;
}}
QHeaderView {{
    background-color: {t['sys_color_surface']};
    border: none;
}}
QHeaderView::section {{
    background-color: {t['sys_color_surface']};
    color: {t['sys_color_text_muted']};
    border: none;
    padding: 2px 4px;
    font-size: 10px;
    letter-spacing: 1px;
}}
QTableCornerButton::section {{
    background-color: {t['sys_color_surface']};
    border: none;
}}
QTableWidget::item:selected {{
    background-color: {t['sys_color_selection_bg']};
    color: {t['sys_color_selection_text']};
}}
QProgressBar#activityBar {{
    background-color: {t['sys_color_disabled_surface']};
    border: none;
    border-radius: {t['radius_pill']};
    max-height: 5px;
}}
QProgressBar#activityBar::chunk {{
    background-color: {t['sys_color_primary']};
    border-radius: {t['radius_pill']};
}}
"""

