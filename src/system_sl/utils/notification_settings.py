"""Single source of truth for whether task reminders may be shown.

"Notification AutoStart" only controls whether the notifier is launched at
login; it says nothing about whether reminders are wanted while the app runs.
This preference does, and both the GUI and the ``--bg`` process consult it
before notifying.
"""

from PySide6.QtCore import QSettings

from system_sl.utils.autostart import CrossPlatformAutostart

_SETTINGS_ORG = "system-sl"
_SETTINGS_APP = "AppConfig"
_KEY = "notifications_enabled"


def load_notifications_enabled() -> bool:
    """Return the reminder preference.

    Users upgrading from a version without this key fall back to the autostart
    state, which is what used to decide whether a popup appeared. Without the
    fallback, an upgrade would silently turn reminders on for everyone who had
    deliberately switched autostart off.
    """
    settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
    if settings.contains(_KEY):
        return settings.value(_KEY, False, type=bool)
    return CrossPlatformAutostart().is_enabled()


def save_notifications_enabled(enabled: bool) -> None:
    """Persist the reminder preference, including to other running processes."""
    settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
    settings.setValue(_KEY, bool(enabled))
    settings.sync()


_INTERVAL_KEY = "notifications_interval_minutes"

DEFAULT_INTERVAL_MINUTES = 60
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 1440


def load_notification_interval_minutes() -> int:
    """Minutes between reminder popups when a task sets no earlier remind time."""
    settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
    try:
        value = int(settings.value(_INTERVAL_KEY, DEFAULT_INTERVAL_MINUTES, type=int))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MINUTES
    return max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, value))


def save_notification_interval_minutes(minutes: int) -> int:
    """Persist the reminder interval (clamped); returns the stored value."""
    clamped = max(
        MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, int(minutes))
    )
    settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
    settings.setValue(_INTERVAL_KEY, clamped)
    settings.sync()
    return clamped
