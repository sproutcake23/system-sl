"""Built-in theme token palettes shared by the GUI, icons and previews.

This is the single source of truth for the three static palettes:

* ``DEFAULT_TOKENS`` – "Ember & Steel", the dark ember/steel palette inspired
  by the app's Solo Leveling artwork (fixed, does not follow the OS).
* ``LIGHT_TOKENS``   – "Light", crisp daylight porcelain.
* ``DARK_TOKENS``    – "Dark", a softened charcoal rather than pure black.
"""

# --- Default theme: Ember / Steel (artwork-inspired, dark) ---
DEFAULT_TOKENS = {
    "sys_color_background": "#0f0e0d",
    "sys_color_surface": "#171611",
    "sys_color_surface_raised": "#22201c",
    "sys_color_border": "#3c342c",
    "sys_color_border_muted": "#292520",
    "sys_color_primary": "#f08a35",
    "sys_color_primary_light": "#f7a45c",
    "sys_color_primary_dim": "rgba(240, 138, 53, 0.12)",
    "sys_color_primary_hover": "rgba(240, 138, 53, 0.18)",
    "sys_color_primary_pressed": "rgba(240, 138, 53, 0.28)",
    "sys_color_text_main": "#f5efe6",
    "sys_color_text_secondary": "#d2c4b4",
    "sys_color_text_highlight": "#f7a45c",
    "sys_color_text_muted": "#a49380",
    "sys_color_on_primary": "#1a0e06",
    "sys_color_button_text": "#f7a45c",
    "sys_color_success": "#5cc8a3",
    "sys_color_alert": "#ff6b5b",
    "sys_color_on_alert": "#1a0e06",
    "sys_color_disabled_surface": "rgba(245, 239, 230, 0.05)",
    "sys_color_selection_text": "#f5efe6",
}

# --- Light theme: Porcelain (crisp daylight, warm white) ---
LIGHT_TOKENS = {
    "sys_color_background": "#f7f7f9",
    "sys_color_surface": "#ffffff",
    "sys_color_surface_raised": "#f7fbfd",
    "sys_color_border": "#dbe1ea",
    "sys_color_border_muted": "#e9edf3",
    "sys_color_primary": "#0369eb",
    "sys_color_primary_light": "#1d4ed8",
    "sys_color_primary_dim": "rgba(3, 105, 235, 0.09)",
    "sys_color_primary_hover": "rgba(3, 105, 235, 0.15)",
    "sys_color_primary_pressed": "rgba(3, 105, 235, 0.24)",
    "sys_color_text_main": "#0b1320",
    "sys_color_text_secondary": "#3a5561",
    "sys_color_text_highlight": "#1d4ed8",
    "sys_color_text_muted": "#5c7c87",
    "sys_color_on_primary": "#ffffff",
    "sys_color_button_text": "#1d4ed8",
    "sys_color_success": "#059669",
    "sys_color_alert": "#dc2626",
    "sys_color_on_alert": "#ffffff",
    "sys_color_disabled_surface": "rgba(11, 34, 38, 0.04)",
    "sys_color_selection_text": "#0b1320",
}

# --- Dark theme: Soft Charcoal (readable without being pitch black) ---
DARK_TOKENS = {
    "sys_color_background": "#121418",
    "sys_color_surface": "#191c22",
    "sys_color_surface_raised": "#22262e",
    "sys_color_border": "#343a45",
    "sys_color_border_muted": "#262b33",
    "sys_color_primary": "#f2f3f5",
    "sys_color_primary_light": "#ffffff",
    "sys_color_primary_dim": "rgba(242, 243, 245, 0.12)",
    "sys_color_primary_hover": "rgba(242, 243, 245, 0.18)",
    "sys_color_primary_pressed": "rgba(242, 243, 245, 0.28)",
    "sys_color_text_main": "#f2f3f5",
    "sys_color_text_secondary": "#b6bac4",
    "sys_color_text_highlight": "#f2f3f5",
    "sys_color_text_muted": "#8b909c",
    "sys_color_on_primary": "#121418",
    "sys_color_button_text": "#f2f3f5",
    "sys_color_success": "#34d16a",
    "sys_color_alert": "#ff6257",
    "sys_color_on_alert": "#121418",
    "sys_color_disabled_surface": "rgba(150, 230, 255, 0.05)",
    "sys_color_selection_text": "#f2f3f5",
}
