"""Persistence for the browser-style tab workspace.

Only the *layout* is stored here: which feature tabs were open, the thread id
behind each Agent tab, its display title, and which tab was active. The
conversations themselves live in the shared checkpointer (``chatbot/memory``)
and the task/goal data in its own files, so closing or restoring a tab never
loses the work inside it.
"""

from __future__ import annotations

import logging
from typing import Any

from system_sl.utils.atomic_json import atomic_write_json, load_json_or_default
from system_sl.utils.paths import get_tasks_file_path

logger = logging.getLogger(__name__)

TAB_SESSION_FILENAME = "tab_session.json"
SESSION_VERSION = 1

# QSettings key and default for the "Restore open tabs at startup" preference.
RESTORE_TABS_KEY = "restore_tabs"
RESTORE_TABS_DEFAULT = True

VALID_KINDS = ("agent", "tasks", "intel", "activity", "goals", "settings")


def tab_session_path() -> str:
    return get_tasks_file_path(TAB_SESSION_FILENAME)


def load_tab_session() -> dict[str, Any]:
    """Return the saved tab layout, tolerating a missing or corrupt file."""
    try:
        data = load_json_or_default(tab_session_path(), {})
    except OSError:
        logger.warning("could not read the tab session", exc_info=True)
        data = {}
    if not isinstance(data, dict) or data.get("version") != SESSION_VERSION:
        return {"version": SESSION_VERSION, "tabs": [], "active": 0}

    raw_tabs = data.get("tabs")
    if not isinstance(raw_tabs, list):
        return {"version": SESSION_VERSION, "tabs": [], "active": 0}
    tabs = [
        entry
        for entry in raw_tabs
        if isinstance(entry, dict) and entry.get("kind") in VALID_KINDS
    ]
    active = data.get("active")
    if (
        isinstance(active, bool)
        or not isinstance(active, int)
        or not 0 <= active < len(tabs)
    ):
        active = 0
    return {"version": SESSION_VERSION, "tabs": tabs, "active": active}


def save_tab_session(tabs: list[dict[str, Any]], active: int = 0) -> None:
    """Atomically persist the tab layout."""
    try:
        atomic_write_json(
            tab_session_path(),
            {
                "version": SESSION_VERSION,
                "tabs": list(tabs),
                "active": max(0, int(active)),
            },
        )
    except OSError:
        logger.warning("could not save the tab session", exc_info=True)
