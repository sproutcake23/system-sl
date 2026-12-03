"""One rotating log file for each long-lived process.

The GUI, the ``--bg`` notifier and the ``--aw-bg`` ActivityWatch supervisor
each get their own file (``system-sl.log``, ``system-sl-bg.log`` and
``system-sl-aw.log``): RotatingFileHandler is not safe across processes, and
two processes rotating one file lose records (and fail outright on Windows,
where the open file can't be renamed). Configuring logging at import time (as
``vector_converter`` and the priority engine used to) also touched the disk
and the root logger during test collection; this is called explicitly from the
entry points instead.
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from system_sl.utils.paths import get_tasks_file_path

LOG_FILENAME = "system-sl.log"
BG_LOG_FILENAME = "system-sl-bg.log"
AW_BG_LOG_FILENAME = "system-sl-aw.log"
_MAX_BYTES = 2 * 1024 * 1024
_BACKUP_COUNT = 3

_configured = False


def log_filename_for(argv: list[str] | None = None) -> str:
    """Choose a per-process log file from the command line."""
    args = sys.argv[1:] if argv is None else argv
    if "--aw-bg" in args:
        return AW_BG_LOG_FILENAME
    if "--bg" in args:
        return BG_LOG_FILENAME
    return LOG_FILENAME


def configure_logging(
    level: int = logging.INFO, path: str | os.PathLike[str] | None = None
) -> None:
    """Attach the rotating file handler once.

    ``path`` overrides the default per-process file; the ActivityWatch
    supervisor uses it so its settings and log live in the same directory.
    """
    global _configured
    if _configured:
        return

    filename = log_filename_for()
    path = os.fspath(path) if path is not None else get_tasks_file_path(filename)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handler = RotatingFileHandler(
            path,
            maxBytes=_MAX_BYTES,
            backupCount=_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError:
        # A read-only config directory must not stop the app from running.
        logging.basicConfig(level=level)
        _configured = True
        return

    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(handler)
    _configured = True