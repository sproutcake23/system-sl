"""User-controlled window transparency for the main window.

The setting is a transparency percentage (0 = fully opaque, 70 = mostly
see-through) applied through Qt's top-level window opacity, which uses layered
window alpha on Windows and ``_NET_WM_WINDOW_OPACITY`` on X11/Linux desktops
with a compositor. Keeping the logic here makes the platform handling and
clamping reusable by the settings UI and tests.
"""

from __future__ import annotations

WINDOW_TRANSPARENCY_KEY = "window_transparency"
DEFAULT_TRANSPARENCY = 0
MIN_TRANSPARENCY = 0
MAX_TRANSPARENCY = 70
TRANSPARENCY_STEP = 5


def clamp_transparency(value) -> int:
    """Return *value* as an integer transparency percentage in range."""
    try:
        percent = int(round(float(value)))
    except (TypeError, ValueError):
        return DEFAULT_TRANSPARENCY
    return max(MIN_TRANSPARENCY, min(MAX_TRANSPARENCY, percent))


def opacity_for_transparency(percent) -> float:
    """Convert a transparency percentage into a ``0.0..1.0`` window opacity."""
    return 1.0 - (clamp_transparency(percent) / 100.0)


def load_transparency(settings) -> int:
    """Read the saved transparency percentage from *settings*."""
    try:
        raw = settings.value(WINDOW_TRANSPARENCY_KEY, DEFAULT_TRANSPARENCY)
    except Exception:
        return DEFAULT_TRANSPARENCY
    return clamp_transparency(raw)


def apply_window_transparency(window, percent) -> int:
    """Apply *percent* transparency to *window* and return the clamped value."""
    value = clamp_transparency(percent)
    try:
        window.setWindowOpacity(opacity_for_transparency(value))
    except Exception:
        pass
    try:
        window.setProperty("systemSlTransparency", value)
    except Exception:
        pass
    return value


def transparency_tooltip() -> str:
    """Tooltip explaining the control and its OS support."""
    return (
        "Make the app window see-through. 0% is fully opaque; higher values\n"
        "let the desktop show through.\n"
        "Works on Windows and on Linux desktops with a compositor\n"
        "(X11 and Wayland where the compositor supports window opacity)."
    )
