"""One rotating log file for each long-lived process, plus opt-in console logs.

The GUI, the ``--bg`` notifier and the ``--aw-bg`` ActivityWatch supervisor
each get their own file (``system-sl.log``, ``system-sl-bg.log`` and
``system-sl-aw.log``): RotatingFileHandler is not safe across processes, and
two processes rotating one file lose records (and fail outright on Windows,
where the open file can't be renamed). Configuring logging at import time (as
``vector_converter`` and the priority engine used to) also touched the disk
and the root logger during test collection; this is called explicitly from the
entry points instead.

Developers can pass ``--verbose`` (or set ``SYSTEM_SL_VERBOSE=1``) to mirror
DEBUG logs from the ``system_sl`` namespace to stderr as well as the file.
Third-party libraries stay at INFO so HTTP debug output cannot leak headers,
and a redaction filter scrubs obvious credentials from both handlers.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler

from system_sl.utils.paths import get_tasks_file_path

LOG_FILENAME = "system-sl.log"
BG_LOG_FILENAME = "system-sl-bg.log"
AW_BG_LOG_FILENAME = "system-sl-aw.log"
_MAX_BYTES = 2 * 1024 * 1024
_BACKUP_COUNT = 3
VERBOSE_FLAG = "--verbose"
VERBOSE_ENV = "SYSTEM_SL_VERBOSE"
LOG_MAX_CHARS_ENV = "SYSTEM_SL_LOG_MAX_CHARS"
DEFAULT_LOG_MAX_CHARS = 32_768
_CONSOLE_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_FILE_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Obvious credential patterns; the real protection is never passing secrets to
# the logger in the first place.
_REDACTIONS = (
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password|authorization|client_secret)"
            r"(\s*[:=]\s*[\"']?)[^\s\"',;)\]}]+"
        ),
        r"\1\2<redacted>",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer <redacted>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "<redacted-key>"),
)

_configured = False


class _RedactingFilter(logging.Filter):
    """Scrub credential-like values from log messages and their arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    key: _redact(value) if isinstance(value, str) else value
                    for key, value in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    _redact(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
        return True


def _redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def verbose_enabled(argv: list[str] | None = None) -> bool:
    """True when ``--verbose`` or ``SYSTEM_SL_VERBOSE`` opts into console logs."""
    args = sys.argv[1:] if argv is None else argv
    if VERBOSE_FLAG in args:
        return True
    return os.environ.get(VERBOSE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def max_log_chars() -> int:
    """Per-payload character budget for verbose logging (0 means unlimited)."""
    raw = os.environ.get(LOG_MAX_CHARS_ENV, "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_LOG_MAX_CHARS


def bound_payload(value: object, limit: int | None = None) -> str:
    """Render a payload for logging, bounded to ``limit`` characters."""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    cap = max_log_chars() if limit is None else limit
    if cap > 0 and len(text) > cap:
        return f"{text[:cap]}... [truncated {len(text) - cap} chars]"
    return text


def log_filename_for(argv: list[str] | None = None) -> str:
    """Choose a per-process log file from the command line."""
    args = sys.argv[1:] if argv is None else argv
    if "--aw-bg" in args:
        return AW_BG_LOG_FILENAME
    if "--bg" in args:
        return BG_LOG_FILENAME
    return LOG_FILENAME


def configure_logging(
    level: int = logging.INFO,
    path: str | os.PathLike[str] | None = None,
    *,
    verbose: bool | None = None,
) -> None:
    """Attach the rotating file handler (and optional console handler) once.

    ``path`` overrides the default per-process file; the ActivityWatch
    supervisor uses it so its settings and log live in the same directory.
    ``verbose`` defaults to :func:`verbose_enabled`.
    """
    global _configured
    if _configured:
        return

    verbose = verbose_enabled() if verbose is None else verbose
    app_level = logging.DEBUG if verbose else logging.INFO
    redactor = _RedactingFilter()

    console_handler: logging.StreamHandler | None = None
    if verbose:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler._system_sl_console = True
        console_handler.setLevel(logging.DEBUG)
        console_handler.setFormatter(logging.Formatter(_CONSOLE_FORMAT, datefmt=_DATE_FORMAT))
        console_handler.addFilter(redactor)
        # The root stays at INFO so third-party HTTP clients do not emit their
        # own DEBUG output; only the app namespace is raised to DEBUG. Records
        # from system_sl.* propagate straight to the root handlers.
        logging.getLogger("system_sl").setLevel(logging.DEBUG)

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
        if console_handler is not None:
            root = logging.getLogger()
            root.setLevel(level)
            root.addHandler(console_handler)
        else:
            logging.basicConfig(level=level)
        _configured = True
        return

    handler.setLevel(app_level)
    handler.setFormatter(logging.Formatter(_FILE_FORMAT, datefmt=_DATE_FORMAT))
    handler.addFilter(redactor)
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(handler)
    if console_handler is not None:
        root.addHandler(console_handler)
    _configured = True
