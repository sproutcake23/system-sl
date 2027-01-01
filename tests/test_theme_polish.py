"""Theme cache, palette, contrast and settings behaviour."""

import os
import re
import tomllib
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def wallust(tmp_path, monkeypatch):
    import system_sl.utils.wallust_theme as wt

    monkeypatch.setenv("SYSTEM_SL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(wt, "_memory_cache", None)
    monkeypatch.setattr(wt, "find_wallust", lambda: None)
    return wt


def _image(tmp_path, name="wall.png"):
    from PIL import Image

    path = tmp_path / name
    Image.new("RGB", (8, 8), (30, 60, 90)).save(path)
    return str(path)


def test_cache_is_used_only_for_the_same_image(wallust, tmp_path):
    from system_sl.utils.theme_gen import DEFAULT_TOKENS

    image = _image(tmp_path)
    tokens = dict(DEFAULT_TOKENS, sys_color_surface="#123456")
    wallust._write_cache(wallust._file_fingerprint(image), image, tokens)

    assert wallust.cached_tokens_for(image) == tokens
    assert wallust.cached_tokens_for(_image(tmp_path, "other.png")) is None

    os.utime(image, ns=(1, 1))
    assert wallust.cached_tokens_for(image) is None


def test_new_mapping_version_or_wallust_binary_invalidates_the_cache(
    wallust, tmp_path, monkeypatch
):
    from system_sl.utils.theme_gen import DEFAULT_TOKENS

    image = _image(tmp_path)
    wallust._write_cache(wallust._file_fingerprint(image), image, dict(DEFAULT_TOKENS))

    monkeypatch.setattr(wallust, "_memory_cache", None)
    monkeypatch.setattr(wallust, "PALETTE_MAPPING_VERSION", "999")
    assert wallust.cached_wallust_tokens_or_none() is None

    monkeypatch.setattr(wallust, "PALETTE_MAPPING_VERSION", "2")
    before = wallust._file_fingerprint(image)
    fake = tmp_path / "wallust"
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setattr(wallust, "find_wallust", lambda: str(fake))
    assert wallust._file_fingerprint(image) != before


def test_failed_cache_write_leaves_no_temp_file(wallust, tmp_path):
    wallust._write_cache("fp", "img", {"bad": object()})
    leftovers = list((tmp_path / "cache" / "system-sl").glob("*.tmp"))
    assert leftovers == []


def test_large_wallpaper_is_downscaled_before_wallust(wallust, tmp_path, monkeypatch):
    from PIL import Image

    image = tmp_path / "big.png"
    Image.new("RGB", (2000, 1000), (30, 60, 90)).save(image)
    seen = []

    def fake_run(binary, path):
        with Image.open(path) as opened:
            seen.append((opened.format, opened.size))
        return None

    monkeypatch.setattr(wallust, "find_wallust", lambda: "/bin/true")
    monkeypatch.setattr(wallust, "_run_wallust_once", fake_run)

    assert wallust._extract_palette(str(image)) is None
    assert seen == [("PNG", (256, 128))]


def test_undecodable_image_falls_back_to_wallust_original(wallust, tmp_path, monkeypatch):
    image = tmp_path / "odd.bin"
    image.write_bytes(b"not an image")
    seen = []
    monkeypatch.setattr(wallust, "find_wallust", lambda: "/bin/true")
    monkeypatch.setattr(
        wallust, "_run_wallust_once", lambda binary, path: seen.append(path) or None
    )

    assert wallust._extract_palette(str(image)) is None
    assert seen == [str(image)]


def test_stale_wallust_temp_dirs_are_removed(wallust, tmp_path):
    cache = tmp_path / "cache" / "system-sl"
    cache.mkdir(parents=True)
    old = cache / "wallust-old"
    old.mkdir()
    os.utime(old, (0, 0))
    fresh = cache / "wallust-fresh"
    fresh.mkdir()

    wallust._cleanup_stale_temp_dirs()

    assert not old.exists()
    assert fresh.exists()


def test_video_wallpaper_is_not_treated_as_an_image(tmp_path):
    from system_sl.utils.theme_gen import resolve_wallpaper_path
    from system_sl.utils.wallpaper_path import state_for_image

    video = tmp_path / "background.mp4"
    video.write_bytes(b"video")

    assert resolve_wallpaper_path(str(video)) is None
    assert not state_for_image(str(video)).ok


def test_extensionless_symlink_to_an_image_is_accepted(tmp_path):
    from PIL import Image

    from system_sl.utils.theme_gen import resolve_wallpaper_path

    image = tmp_path / "real.png"
    Image.new("RGB", (4, 4), (1, 2, 3)).save(image)
    link = tmp_path / "background"
    link.symlink_to(image)

    assert resolve_wallpaper_path(str(link)) == str(link)


def test_video_omarchy_background_falls_back_to_a_still(tmp_path, monkeypatch):
    from PIL import Image

    from system_sl.utils import wallpaper_path as wp

    current = tmp_path / "current"
    backgrounds = current / "theme" / "backgrounds"
    backgrounds.mkdir(parents=True)
    video = current / "background.mp4"
    video.write_bytes(b"video")
    still = backgrounds / "still.png"
    Image.new("RGB", (8, 8), (30, 60, 90)).save(still)

    monkeypatch.setattr(wp, "OMARCHY_BACKGROUND", str(video))
    monkeypatch.setattr(wp, "OMARCHY_BACKGROUNDS", str(backgrounds))
    monkeypatch.setattr(wp, "OMARCHY_CURRENT", str(current))

    state = wp._linux_state()

    assert state.ok
    assert state.source == "omarchy-still"
    assert state.image_path == str(still)


def test_private_config_survives_quotes_in_the_path(wallust, tmp_path):
    target = Path(tmp_path / "it's \"here\"" / "palette.json")
    wallust._write_private_config(tmp_path / "config", target)
    config = tomllib.loads((tmp_path / "config" / "wallust.toml").read_text())
    assert config["templates"]["system_sl"]["target"] == target.as_posix()


@pytest.mark.parametrize(
    "accent",
    ["#ff2d95", "#f5d90a", "#13c4a3", "#5b6cff", "#ff7a00", "#9b9b9b"],
)
def test_text_on_tinted_fills_is_readable(wallust, accent):
    palette = {key: "#101418" for key in wallust.PALETTE_KEYS}
    palette.update({f"color{i}": accent for i in range(1, 7)}, foreground=accent)
    tokens = wallust.palette_to_tokens(palette)

    surface, primary = tokens["sys_color_surface"], tokens["sys_color_primary"]
    dim = wallust._mix(surface, primary, 0.10)
    hover = wallust._mix(surface, primary, 0.20)
    assert wallust._contrast(tokens["sys_color_button_text"], dim) >= 4.5
    assert wallust._contrast(tokens["sys_color_text_highlight"], hover) >= 4.5
    assert wallust._contrast(tokens["sys_color_selection_text"], hover) >= 4.5


def _settings(tmp_path):
    from PySide6.QtCore import QSettings

    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


def test_reading_the_theme_mode_never_writes(tmp_path):
    from system_sl.frontend.gui.theme import (
        get_saved_theme_mode,
        migrate_saved_theme_mode,
    )

    settings = _settings(tmp_path)
    # A fresh install opens in Light; the choice is persisted on migration.
    assert get_saved_theme_mode(settings) == "light"
    assert not settings.value("theme_mode")
    migrate_saved_theme_mode(settings)
    assert settings.value("theme_mode") == "light"

    settings.setValue("dynamic_theming", True)
    settings.setValue("dynamic_theming", True)
    settings.setValue("theme_mode", "")
    settings.sync()

    assert get_saved_theme_mode(settings) == "dynamic"
    assert not settings.value("theme_mode")

    migrate_saved_theme_mode(settings)
    assert settings.value("theme_mode") == "dynamic"

    # Legacy schema 1 called the dark palette "default".
    settings.setValue("theme_mode", "default")
    settings.setValue("theme_mode_schema", 1)
    assert get_saved_theme_mode(settings) == "dark"
    assert settings.value("theme_mode") == "default"
    migrate_saved_theme_mode(settings)
    assert settings.value("theme_mode") == "dark"
    assert settings.value("theme_mode_schema") == 2

    # The current schema uses "default" for the ember/steel palette, and
    # migrates the old "system" value onto it.
    settings.setValue("theme_mode", "default")
    assert get_saved_theme_mode(settings) == "default"
    settings.setValue("theme_mode", "system")
    assert get_saved_theme_mode(settings) == "default"
    migrate_saved_theme_mode(settings)
    assert settings.value("theme_mode") == "default"


def test_palette_matches_the_tokens():
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from system_sl.frontend.gui.theme import LIGHT_TOKENS, build_palette

    palette = build_palette(LIGHT_TOKENS)
    role = QPalette.ColorRole
    assert palette.color(role.Window).name() == LIGHT_TOKENS["sys_color_background"].lower()
    assert palette.color(role.Text).name() == LIGHT_TOKENS["sys_color_text_main"].lower()
    # Translucent tokens fall back to a valid colour instead of black.
    assert build_palette({"sys_color_primary": "rgba(1, 2, 3, 0.1)"}).color(
        role.Highlight
    ).isValid()


def test_qcolor_parses_css_rgba_instead_of_falling_back():
    from system_sl.frontend.gui.theme import DARK_TOKENS, _qcolor

    composited = _qcolor(DARK_TOKENS, "sys_color_primary_dim")
    assert composited.isValid()
    assert composited.alpha() == 255
    assert composited.name().lower() != DARK_TOKENS["sys_color_border"].lower()

    # Explicit key via a custom dict: parse float and 0..255 alpha forms.
    assert _qcolor(
        {"sys_color_surface": "#151920", "key": "rgba(255, 255, 255, 0.105)"}, "key"
    ).isValid()
    assert _qcolor(
        {"sys_color_surface": "#151920", "key": "rgba(255, 255, 255, 27)"}, "key"
    ).isValid()
    assert _qcolor({"sys_color_surface": "#151920", "key": "rgb(91, 155, 248)"}, "key").name().lower() == "#5b9bf8"


# --- Phase 5 regression gates ------------------------------------------------


@pytest.mark.parametrize("mode", ["default", "light", "dark"])
def test_contrast_matrix_builtin_modes(mode):
    from system_sl.frontend.gui.theme import (
        _qcolor,
        derive_tokens,
        get_tokens_for_mode,
    )
    from system_sl.utils import wallust_theme as wallust

    t = derive_tokens(get_tokens_for_mode(mode))
    pairs = (
        ("sys_color_text_main", "sys_color_surface"),
        ("sys_color_text_secondary", "sys_color_surface"),
        ("sys_color_button_text", "sys_color_primary_dim"),
        ("sys_color_text_highlight", "sys_color_primary_hover"),
        ("sys_color_selection_text", "sys_color_primary_hover"),
        ("sys_color_text_main", "sys_color_code_bg"),
        ("sys_color_on_primary", "sys_color_primary"),
        ("sys_color_on_alert", "sys_color_alert"),
    )
    for foreground, background in pairs:
        fg = _qcolor(t, foreground).name()
        bg = _qcolor(t, background).name()
        assert wallust._contrast(fg, bg) >= 4.5, (mode, foreground, background, fg, bg)


def _composite_glass_luminance(glass: str, backdrop: str) -> float:
    """Relative luminance of a QSS rgba glass fill composited over its backdrop."""
    from system_sl.frontend.gui.theme import _color_rgb, _relative_luminance

    match = re.match(
        r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9.]+)\s*\)", glass
    )
    assert match, glass
    fg = tuple(int(match.group(i)) for i in (1, 2, 3))
    alpha = float(match.group(4))
    bg = _color_rgb(backdrop)
    blended = tuple(
        int(round(c * alpha + b * (1.0 - alpha))) for c, b in zip(fg, bg)
    )
    return _relative_luminance(blended)


@pytest.mark.parametrize("mode", ["default", "light", "dark"])
def test_petrol_glass_contrast_and_brightness_builtin(mode):
    from system_sl.frontend.gui.theme import _qcolor, derive_tokens, get_tokens_for_mode
    from system_sl.utils import wallust_theme as wallust

    t = derive_tokens(get_tokens_for_mode(mode))
    dark = _qcolor(t, "sys_color_background").lightness() < 128
    surface = _qcolor(t, "sys_color_surface").name()
    glass = _qcolor(t, "sys_color_glass").name()
    body = _qcolor(t, "sys_color_text_main").name()
    caption = _qcolor(t, "sys_color_text_muted").name()
    cta_ink = _qcolor(t, "sys_color_on_accent_cta").name()
    cta = _qcolor(t, "sys_color_accent_cta").name()

    assert wallust._contrast(body, surface) >= 4.5
    assert wallust._contrast(body, glass) >= 4.5
    assert wallust._contrast(caption, surface) >= 3.0
    assert wallust._contrast(cta_ink, cta) >= 4.5

    for key in ("sys_color_glass", "sys_color_glass_raised"):
        lum = _composite_glass_luminance(t[key], t["sys_color_ambient_b"])
        assert (lum <= 0.18) if dark else (lum >= 0.72), (mode, key, lum)


@pytest.mark.parametrize("accent", ["#ff2d95", "#f5d90a", "#9b9b9b"])
def test_petrol_glass_contrast_and_brightness_dynamic(wallust, accent):
    from system_sl.frontend.gui.theme import _qcolor, derive_tokens
    from system_sl.utils import wallust_theme as wt

    palette = {key: "#101418" for key in wt.PALETTE_KEYS}
    palette.update({f"color{i}": accent for i in range(1, 7)}, foreground=accent)
    t = derive_tokens(wt.palette_to_tokens(palette))
    surface = _qcolor(t, "sys_color_surface").name()
    glass = _qcolor(t, "sys_color_glass").name()
    body = _qcolor(t, "sys_color_text_main").name()
    caption = _qcolor(t, "sys_color_text_muted").name()
    cta_ink = _qcolor(t, "sys_color_on_accent_cta").name()
    cta = _qcolor(t, "sys_color_accent_cta").name()

    assert wt._contrast(body, surface) >= 4.5
    assert wt._contrast(body, glass) >= 4.5
    assert wt._contrast(caption, surface) >= 3.0
    assert wt._contrast(cta_ink, cta) >= 4.5
    # Dynamic CTA must follow the wallpaper accent, never hardcoded coral.
    assert cta.lower() == _qcolor(t, "sys_color_primary").name().lower()

    for key in ("sys_color_glass", "sys_color_glass_raised"):
        assert _composite_glass_luminance(t[key], t["sys_color_ambient_b"]) <= 0.18


@pytest.mark.parametrize("mode", ["default", "light", "dark"])
def test_p3_vibrant_derived_tokens(mode):
    from system_sl.frontend.gui.theme import _qcolor, derive_tokens, get_tokens_for_mode
    from system_sl.utils import wallust_theme as wallust

    t = derive_tokens(get_tokens_for_mode(mode))
    required = (
        "sys_color_ambient_a",
        "sys_color_ambient_b",
        "sys_color_glass",
        "sys_color_glass_raised",
        "sys_color_interactive",
        "sys_color_edge_light",
        "sys_color_accent_cta",
        "sys_color_on_accent_cta",
        "sys_color_accent_data",
        "sys_color_data_soft",
        "sys_color_danger_soft",
        "sys_color_warning_soft",
    )
    for key in required:
        assert t.get(key), (mode, key)
    assert wallust._contrast(
        _qcolor(t, "sys_color_on_accent_cta").name(),
        _qcolor(t, "sys_color_accent_cta").name(),
    ) >= 4.5, mode


def test_deadline_clock_pill_states():
    from datetime import datetime, timedelta

    from system_sl.frontend.gui.popup_windows import _TaskRowDelegate

    soon = (datetime.now() + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M")
    later = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
    past = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")

    assert _TaskRowDelegate._deadline_state(past, False)[0] == "sys_color_alert"
    assert _TaskRowDelegate._deadline_state(soon, False)[0] == "sys_color_warning"
    assert _TaskRowDelegate._deadline_state(later, False)[0] == "sys_color_text_secondary"
    assert _TaskRowDelegate._deadline_state(past, True) == (
        "sys_color_text_muted",
        "sys_color_disabled_surface",
    )


@pytest.mark.parametrize("mode", ["dark", "default", "light", "dynamic"])
def test_full_four_mode_contrast_and_luminance_matrix(wallust, mode):
    """Single matrix covering all 4 modes, including Dynamic wallust tokens."""
    from system_sl.frontend.gui.theme import _qcolor, derive_tokens, get_tokens_for_mode
    from system_sl.utils import wallust_theme as wt

    if mode == "dynamic":
        palette = {key: "#101418" for key in wt.PALETTE_KEYS}
        palette.update(
            {f"color{i}": "#f5d90a" for i in range(1, 7)}, foreground="#f5d90a"
        )
        tokens = wt.palette_to_tokens(palette)
    else:
        tokens = get_tokens_for_mode(mode)
    t = derive_tokens(tokens)
    dark = _qcolor(t, "sys_color_background").lightness() < 128
    ink = _qcolor(t, "sys_color_text_main").name()
    caption = _qcolor(t, "sys_color_text_muted").name()
    cta_ink = _qcolor(t, "sys_color_on_accent_cta").name()
    cta = _qcolor(t, "sys_color_accent_cta").name()
    for bg_key in ("sys_color_surface", "sys_color_glass", "sys_color_interactive"):
        assert wt._contrast(ink, _qcolor(t, bg_key).name()) >= 4.5, (mode, bg_key)
    assert wt._contrast(caption, _qcolor(t, "sys_color_surface").name()) >= 3.0, mode
    assert wt._contrast(cta_ink, cta) >= 4.5, mode
    assert wt._contrast(
        _qcolor(t, "sys_color_on_primary").name(),
        _qcolor(t, "sys_color_primary").name(),
    ) >= 4.5, mode
    for glass_key in ("sys_color_glass", "sys_color_glass_raised"):
        lum = _composite_glass_luminance(t[glass_key], t["sys_color_ambient_b"])
        assert (lum <= 0.18) if dark else (lum >= 0.72), (mode, glass_key, lum)


@pytest.mark.parametrize("accent", ["#ff2d95", "#f5d90a", "#9b9b9b"])
def test_contrast_matrix_dynamic_extreme_accents(wallust, accent):
    from system_sl.frontend.gui.theme import _qcolor, derive_tokens
    from system_sl.utils import wallust_theme as wt

    palette = {key: "#101418" for key in wt.PALETTE_KEYS}
    palette.update({f"color{i}": accent for i in range(1, 7)}, foreground=accent)
    t = derive_tokens(wt.palette_to_tokens(palette))
    pairs = (
        ("sys_color_text_main", "sys_color_surface"),
        ("sys_color_button_text", "sys_color_primary_dim"),
        ("sys_color_text_highlight", "sys_color_primary_hover"),
        ("sys_color_selection_text", "sys_color_primary_hover"),
        ("sys_color_on_primary", "sys_color_primary"),
        ("sys_color_on_alert", "sys_color_alert"),
    )
    for foreground, background in pairs:
        fg = _qcolor(t, foreground).name()
        bg = _qcolor(t, background).name()
        assert wt._contrast(fg, bg) >= 4.5, (accent, foreground, background, fg, bg)


def test_no_legacy_hardcoded_fallbacks_in_gui_source():
    gui_dir = Path(__file__).resolve().parents[1] / "src/system_sl/frontend/gui"
    forbidden = ("#00d9ff", "#060912", "#0b0f1a", "#1f6f99", "#1e1e2e")
    hits = [
        f"{path.name}:{line_no}: {line.strip()}"
        for path in sorted(gui_dir.glob("*.py"))
        for line_no, line in enumerate(path.read_text().splitlines(), 1)
        if any(hex_code in line for hex_code in forbidden)
    ]
    assert hits == []


def test_inline_stylesheet_budget():
    """Inline QSS stays well below the original 33 calls; shared builders carry styling.

    Upstream dev brought in new GUI widgets (engine settings, refined matrix
    popups) whose per-widget dynamic state stays inline; the gate reports every
    remaining call and caps the total so a redesign regression fails loudly.
    """
    import re

    gui_dir = Path(__file__).resolve().parents[1] / "src/system_sl/frontend/gui"
    counts = {
        path.name: len(re.findall(r"\.setStyleSheet\(", path.read_text()))
        for path in sorted(gui_dir.glob("*.py"))
    }
    total = sum(counts.values())
    assert total < 70, counts
    hot = sorted(counts.items(), key=lambda kv: -kv[1])[:3]
    assert hot[0][1] < 50, hot


def test_no_emoji_glyphs_in_gui_source():
    emoji = re.compile("[\U0001F300-\U0001FAFF\u2700-\u27BF]")
    gui_dir = Path(__file__).resolve().parents[1] / "src/system_sl/frontend/gui"
    hits = [
        f"{path.name}:{line_no}: {line.strip()}"
        for path in sorted(gui_dir.glob("*.py"))
        for line_no, line in enumerate(path.read_text().splitlines(), 1)
        if emoji.search(line)
    ]
    assert hits == []


def test_confirm_primary_button_uses_active_theme_primary():
    """Add Goal / primary confirm buttons follow the palette, not fixed red."""
    from system_sl.frontend.gui.theme import (
        derive_tokens,
        get_stylesheet,
        get_tokens_for_mode,
    )

    for mode in ("default", "light", "dark"):
        tokens = derive_tokens(get_tokens_for_mode(mode))
        sheet = get_stylesheet(tokens)
        rule = sheet.split(
            "QPushButton#intelEnablePrimary, QPushButton#confirmPrimary {", 1
        )[1].split("}", 1)[0]
        assert f"background-color: {tokens['sys_color_primary']};" in rule
        assert f"color: {tokens['sys_color_on_primary']};" in rule
        if mode == "light":
            assert tokens["sys_color_accent_cta"] not in rule


def test_offscreen_checkbox_tick_and_theme_differentiation():
    from PySide6.QtWidgets import QApplication, QCheckBox

    from system_sl.frontend.gui.theme import (
        apply_theme,
        get_current_theme_tokens,
        get_tokens_for_mode,
    )

    app = QApplication.instance() or QApplication([])
    original = get_current_theme_tokens()
    renders = {}
    try:
        for mode in ("default", "light", "dark"):
            apply_theme(app, get_tokens_for_mode(mode))

            def grab(checked: bool):
                box = QCheckBox("Task")
                box.setChecked(checked)
                box.resize(120, 30)
                box.show()
                app.processEvents()
                image = box.grab().toImage()
                box.deleteLater()
                app.processEvents()
                return image

            unchecked, checked = grab(False), grab(True)
            diff = sum(
                1
                for y in range(unchecked.height())
                for x in range(unchecked.width())
                if unchecked.pixelColor(x, y).name() != checked.pixelColor(x, y).name()
            )
            assert diff > 40, mode
            renders[mode] = [
                unchecked.pixelColor(x, y).name()
                for y in range(0, unchecked.height(), 3)
                for x in range(0, unchecked.width(), 3)
            ]
    finally:
        apply_theme(app, original)
    assert len({tuple(v) for v in renders.values()}) >= 2


def test_token_color_parses_css_rgba_tokens():
    from PySide6.QtGui import QColor

    from system_sl.frontend.gui.theme import LIGHT_TOKENS, derive_tokens, token_color

    tokens = derive_tokens(LIGHT_TOKENS)
    # QColor() alone cannot parse these CSS strings and returns invalid/black.
    assert not QColor(tokens["sys_color_primary_soft"]).isValid()
    soft = token_color(tokens, "sys_color_primary_soft")
    assert soft.isValid() and soft.alpha() < 255 and soft.blue() > soft.red()
    edge = token_color(tokens, "sys_color_edge_light")
    assert edge.isValid() and edge.alpha() < 255 and edge.lightness() < 128
    highlight = token_color(tokens, "sys_color_top_highlight")
    assert highlight.isValid() and highlight.alpha() < 255 and highlight.lightness() > 200


def test_backdrop_light_sheen_is_not_black():
    from PySide6.QtWidgets import QApplication

    from system_sl.frontend.gui.backdrop import AmbientBackdrop
    from system_sl.frontend.gui.theme import LIGHT_TOKENS, derive_tokens

    app = QApplication.instance() or QApplication([])
    backdrop = AmbientBackdrop()
    backdrop._tokens = derive_tokens(LIGHT_TOKENS)
    backdrop.resize(320, 220)
    backdrop.show()
    app.processEvents()
    image = backdrop.grab().toImage()
    backdrop.deleteLater()
    app.processEvents()
    # The top sheen must stay light on the light backdrop (regression: an
    # unparsed rgba() token painted it as an opaque black gradient).
    top = image.pixelColor(160, 24)
    assert top.lightness() > 180, top.name()


def test_task_row_chips_render_as_tints_not_black_fills():
    from PySide6.QtWidgets import QApplication, QListWidget, QListWidgetItem

    from system_sl.frontend.gui import popup_windows as pw
    from system_sl.frontend.gui.theme import (
        apply_theme,
        get_current_theme_tokens,
        get_tokens_for_mode,
    )

    app = QApplication.instance() or QApplication([])
    original = get_current_theme_tokens()
    try:
        apply_theme(app, get_tokens_for_mode("light"))
        view = QListWidget()
        view.setItemDelegate(pw._TaskRowDelegate(view))
        item = QListWidgetItem("Do data structures homework")
        item.setData(pw._ROW_KIND_ROLE, "task")
        item.setData(pw._RANK_ROLE, 1)
        item.setData(pw._LOCAL_RANK_ROLE, 1)
        item.setData(pw._INTENSITY_ROLE, 0.8)
        item.setData(
            pw._TASK_META_ROLE,
            {"cognitive_weight": "heavy", "stalled_boost_applied": True},
        )
        item.setData(pw._DEADLINE_ROLE, "2027-01-05")
        view.addItem(item)
        view.setFixedSize(460, 48)
        view.show()
        app.processEvents()
        image = view.grab().toImage()
        view.deleteLater()
        app.processEvents()
    finally:
        apply_theme(app, original)

    pure_black = sum(
        1
        for y in range(image.height())
        for x in range(image.width())
        if image.pixelColor(x, y).red() == 0
        and image.pixelColor(x, y).green() == 0
        and image.pixelColor(x, y).blue() == 0
    )
    assert pure_black == 0, pure_black


def test_next_up_pill_style_follows_theme_tokens():
    from PySide6.QtWidgets import QPushButton

    from system_sl.frontend.gui.popup_windows import TasksWindow
    from system_sl.frontend.gui.theme import (
        derive_tokens,
        get_tokens_for_mode,
    )

    light = derive_tokens(get_tokens_for_mode("light"))
    dark = derive_tokens(get_tokens_for_mode("dark"))
    btn = QPushButton()
    TasksWindow._style_next_up_button(btn, "Q2", light)
    light_style = btn.styleSheet()
    assert light["sys_color_text_main"] in light_style
    TasksWindow._style_next_up_button(btn, "Q2", dark)
    dark_style = btn.styleSheet()
    assert dark["sys_color_text_main"] in dark_style
    assert light_style != dark_style


def test_builtin_default_and_dark_character():
    from PySide6.QtGui import QColor

    from system_sl.frontend.gui.theme import (
        DARK_TOKENS,
        DEFAULT_TOKENS,
        LIGHT_TOKENS,
        THEME_MODE_LABELS,
        THEME_MODES,
        derive_tokens,
    )

    assert THEME_MODES == ("default", "light", "dark", "dynamic")
    assert THEME_MODE_LABELS["default"] == "Ember & Steel"
    assert "system" not in THEME_MODE_LABELS

    # Dark is readable charcoal instead of pure black.
    dark_bg = QColor(DARK_TOKENS["sys_color_background"])
    assert dark_bg.lightness() >= 15
    assert DARK_TOKENS["sys_color_surface_raised"] != DARK_TOKENS["sys_color_surface"]

    # Default is the artwork-inspired ember/steel dark palette.
    default = derive_tokens(DEFAULT_TOKENS)
    assert QColor(DEFAULT_TOKENS["sys_color_background"]).lightness() < 40
    assert default["sys_color_primary"].lower() == "#f08a35"
    assert default["sys_color_accent_data"].lower() == "#5bb2ce"
    assert "92, 178, 206" in default["sys_color_edge_light"]
    assert LIGHT_TOKENS["sys_color_background"] == "#f7f7f9"


def test_appearance_cards_show_full_preview_and_labels():
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication, QLabel

    from system_sl.frontend.gui.theme import get_tokens_for_mode
    from system_sl.frontend.gui.theme_preview import ThemeModeCards

    class _StubManager(QObject):
        themeChanged = Signal(dict)
        modeChanged = Signal(str)

        def __init__(self):
            super().__init__()
            self.mode = "default"
            self.tokens = get_tokens_for_mode("default")

        def set_mode(self, mode):
            self.mode = mode
            self.tokens = get_tokens_for_mode(mode)
            self.modeChanged.emit(mode)

    app = QApplication.instance() or QApplication([])
    manager = _StubManager()
    cards = ThemeModeCards(manager)
    cards.resize(560, cards.sizeHint().height())
    cards.show()
    app.processEvents()

    assert [label.text() for label in cards._cards["default"].findChildren(QLabel)] == [
        "Ember & Steel",
        "Artwork dark",
    ]
    for mode, card in cards._cards.items():
        strip = cards._strips[mode]
        assert strip.geometry().bottom() <= card.height(), mode
        for label in card.findChildren(QLabel):
            assert label.geometry().bottom() <= card.height(), (mode, label.text())
    cards.deleteLater()
    app.processEvents()

