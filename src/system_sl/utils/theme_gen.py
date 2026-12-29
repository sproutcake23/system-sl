"""Built-in palettes and wallpaper path helpers.

Colour extraction from the wallpaper now lives in
:mod:`system_sl.utils.wallust_theme`. This module keeps the built-in dark
palette, the image-extension list, and the path/decoding helpers shared by the
wallust provider.
"""

import os
import re

from PIL import Image

try:
    # HEIC/HEIF is not a format Pillow reads on its own. pillow-heif ships
    # the decoder; registering its opener is what makes .heic wallpapers
    # readable at all. The import is optional so a Pillow-only install still
    # works for every other format.
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover - optional dependency
    pillow_heif = None

# The default (System dark) palette: navy-shifted Petrol with a steel-blue data accent.
DEFAULT_TOKENS = {
    "sys_color_background": "#08151c",
    "sys_color_surface": "#10232c",
    "sys_color_surface_raised": "#162e38",
    "sys_color_border": "#2a4b57",
    "sys_color_border_muted": "#1d3a44",
    "sys_color_primary": "#6ea8e5",
    "sys_color_primary_light": "#8cc3f2",
    "sys_color_primary_dim": "rgba(110, 168, 229, 0.13)",
    "sys_color_primary_hover": "rgba(110, 168, 229, 0.19)",
    "sys_color_primary_pressed": "rgba(110, 168, 229, 0.28)",
    "sys_color_text_main": "#eef7fa",
    "sys_color_text_secondary": "#a1c1cc",
    "sys_color_text_highlight": "#8cc3f2",
    "sys_color_text_muted": "#71949f",
    "sys_color_on_primary": "#071820",
    "sys_color_button_text": "#8cc3f2",
    "sys_color_success": "#4ade80",
    "sys_color_alert": "#ff6b8a",
    "sys_color_on_alert": "#1a080f",
    "sys_color_disabled_surface": "rgba(150, 210, 230, 0.03)",
    "sys_color_selection_text": "#eef7fa",
}

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif",
              ".tif", ".tiff", ".avif", ".jxl", ".heic", ".heif")


def rgb_to_hex(rgb_tuple):
    r, g, b = [int(x * 255) for x in rgb_tuple]
    return f"#{r:02x}{g:02x}{b:02x}"


def _pick_largest(files):
    """Return the highest-resolution file based on the WxH in its name."""
    best, best_area = None, -1
    for f in files:
        area = 0
        m = re.search(r"(\d+)[xX](\d+)", os.path.splitext(os.path.basename(f))[0])
        if m:
            area = int(m.group(1)) * int(m.group(2))
        if area > best_area:
            best, best_area = f, area
    return best if best is not None else (files[0] if files else None)


def resolve_wallpaper_path(path):
    """Turn a wallpaper path (file or KDE collection directory) into an image file."""
    if not path:
        return None
    path = os.path.expanduser(str(path))
    if os.path.isfile(path):
        # Check the target too: Omarchy's `current/background` is a symlink
        # with no extension. Video backgrounds (.mp4/.webm etc.) are not
        # images wallust can read, so they must not be treated as one.
        return path if os.path.realpath(path).lower().endswith(IMAGE_EXTS) else None
    if not os.path.isdir(path):
        return None
    # KDE wallpaper package layout: contents/images or contents/images_dark
    for sub in ("contents/images_dark", "contents/images"):
        d = os.path.join(path, sub)
        if os.path.isdir(d):
            candidates = [os.path.join(d, n) for n in sorted(os.listdir(d))
                          if n.lower().endswith(IMAGE_EXTS)]
            if candidates:
                return _pick_largest(candidates)
    candidates = []
    for root, _, files in os.walk(path):
        for n in sorted(files):
            if n.lower().endswith(IMAGE_EXTS):
                candidates.append(os.path.join(root, n))
    return _pick_largest(candidates) if candidates else None


def open_image(path):
    """Open an image, decoding JPEG XL (Fedora stock wallpapers) via imagecodecs."""
    try:
        return Image.open(path)
    except Exception:
        if path.lower().endswith(".jxl"):
            from imagecodecs import jpegxl_decode
            with open(path, "rb") as f:
                arr = jpegxl_decode(f.read())
            if arr.ndim == 3 and arr.shape[2] == 4:
                return Image.fromarray(arr, "RGBA")
            if arr.ndim == 3 and arr.shape[2] == 3:
                return Image.fromarray(arr, "RGB")
            return Image.fromarray(arr)
        raise


# Kept for callers that still import the old private name.
_open_image = open_image
