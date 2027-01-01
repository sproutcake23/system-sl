"""Locations and guards for data that must never reach an AI model.

ActivityWatch records the title of every focused window. That is among the
most sensitive data the app owns, so it lives in one clearly named place and
two rules apply to it:

* the chatbot may never read it (no tool, no context, no attachment), and
* the files themselves are private to the user.

This module is deliberately dependency-free. Both the activity store and the
chat attachment extractor import it, which is why the guard cannot live in
the store (importing the store from the chatbot would defeat the boundary the
tests enforce).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def activitywatch_dir() -> Path:
    """The per-user directory holding the raw and derived activity data."""
    if sys.platform.startswith("win") or os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "system-sl" / "activitywatch"


def _resolved(path: str | os.PathLike[str]) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def _custom_database_paths() -> list[Path]:
    """The configured ActivityWatch database and SQLite sidecar files.

    ``aw_daemon`` stores a custom ``db_path`` in its settings file. It is read
    lazily and defensively so this module stays dependency-free (it is imported
    by the chat attachment guard before the services stack exists).
    """
    try:
        from system_sl.services import aw_daemon

        settings = aw_daemon.load_aw_settings()
        if not isinstance(settings, dict):
            return []
        raw = settings.get("db_path")
        if not raw:
            return []
        database = Path(str(raw)).expanduser()
    except Exception:
        return []
    return [
        database,
        database.with_name(database.name + "-wal"),
        database.with_name(database.name + "-shm"),
        database.with_name(database.name + "-journal"),
    ]


def is_activity_path(path: str | os.PathLike[str]) -> bool:
    """True when *path* points into the ActivityWatch data directory.

    Resolves symlinks and ``..`` segments first, so a link from elsewhere
    cannot be used to attach the database to a chat message. A custom
    ``db_path`` (and its SQLite WAL/SHM sidecars) is protected as well.
    """
    try:
        candidate = _resolved(path)
        base = _resolved(activitywatch_dir())
    except (OSError, RuntimeError):
        return False
    if candidate == base or base in candidate.parents:
        return True
    for custom in _custom_database_paths():
        try:
            if candidate == _resolved(custom):
                return True
        except (OSError, RuntimeError):
            continue
    return False


def harden_permissions() -> None:
    """Restrict the activity directory and database files to the owner.

    New installs already create these with a strict umask; this repairs
    installs made by older versions, where ``sqlite.db`` was world-readable.
    Failures are ignored: a read-only home or an exotic filesystem must not
    stop tracking.
    """
    base = activitywatch_dir()
    if os.name == "nt":
        return
    for directory in (base, base / "derived", base / "bin"):
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    for pattern in ("*.db", "*.db-wal", "*.db-shm", "derived/*.db", "derived/*.db-*"):
        for path in base.glob(pattern):
            try:
                if path.is_file():
                    os.chmod(path, 0o600)
            except OSError:
                pass
    for path in _custom_database_paths():
        try:
            if path.is_file():
                os.chmod(path, 0o600)
        except OSError:
            pass
