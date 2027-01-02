"""Turn raw ActivityWatch events into app-level sessions with real times.

The managed ``aw-server-rust`` database stays the source of truth: it is what
the ActivityWatch web UI and ``--check-activitywatch`` read.  This module builds
a small read-optimised index beside it:

    day -> app -> session -> window-title spans

A session is one continuous stretch of the same application. Switching windows
inside that application does not split it; the titles are kept as child spans.
That is the shape the Activity window needs: a calm set of meaningful blocks
rather than hundreds of title flickers.

Privacy: this module must never be imported by ``system_sl.chatbot``,
``system_sl.intel`` or the vectorizer.  ``tests/test_activity_privacy.py``
enforces that, together with the chat attachment guard.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

from system_sl.utils.private_paths import activitywatch_dir, harden_permissions

# A session shorter than this is focus churn, not something the user did.
MIN_SESSION_SECONDS = 3.0

# Used only when the settings file cannot be read. The real threshold lives in
# aw_settings.json and is exposed in Settings → ActivityWatch.
FALLBACK_BREAK_MINUTES = 10

# Today and yesterday are rebuilt on every sync: today is still growing and
# yesterday may have received late events at the midnight boundary.
SYNC_LOOKBACK_DAYS = 2

# A session that started before local midnight still contributes its first
# minutes to the new day. The API filters by event start, so fetch a margin
# before the requested day and let ``build_sessions`` clip it.
FETCH_LOOKBACK_SECONDS = 24 * 3600

SCHEMA_VERSION = 3

_ISO_FRACTION = re.compile(r"\.(\d+)")

# Browser window titles end with the browser name. It is noise in a per-page
# breakdown, so it is removed once the app name already says the browser.
_BROWSER_SUFFIX = re.compile(
    r"\s*[-\u2013\u2014]\s*"
    r"(?:google chrome|chromium|mozilla firefox|librewolf|microsoft edge|"
    r"brave|vivaldi|opera|safari)\s*$",
    re.IGNORECASE,
)

_CHROME_WEB_APP = re.compile(r"^chrome-(.+?)(?:__.*)?$", re.IGNORECASE)

_APP_NAMES = {
    "google-chrome": "Google Chrome",
    "google-chrome-stable": "Google Chrome",
    "chrome": "Google Chrome",
    "com.google.chrome": "Google Chrome",
    "chromium": "Chromium",
    "chromium-browser": "Chromium",
    "org.chromium.chromium": "Chromium",
    "firefox": "Firefox",
    "firefox-esr": "Firefox",
    "org.mozilla.firefox": "Firefox",
    "librewolf": "LibreWolf",
    "microsoft-edge": "Microsoft Edge",
    "microsoft-edge-stable": "Microsoft Edge",
    "msedge": "Microsoft Edge",
    "brave": "Brave",
    "brave-browser": "Brave",
    "vivaldi": "Vivaldi",
    "opera": "Opera",
    "kitty": "Kitty",
    "alacritty": "Alacritty",
    "foot": "Foot",
    "wezterm": "WezTerm",
    "konsole": "Konsole",
    "gnome-terminal": "Terminal",
    "gnome-terminal-server": "Terminal",
    "org.gnome.terminal": "Terminal",
    "org.gnome.gnome-terminal": "Terminal",
    "code": "Visual Studio Code",
    "code-oss": "Visual Studio Code",
    "code - insiders": "Visual Studio Code - Insiders",
    "code-insiders": "Visual Studio Code - Insiders",
    "com.visualstudio.code": "Visual Studio Code",
    "devenv": "Visual Studio",
    "codium": "VSCodium",
    "obsidian": "Obsidian",
    "md.obsidian.obsidian": "Obsidian",
    "slack": "Slack",
    "com.slack.slack": "Slack",
    "discord": "Discord",
    "com.discordapp.discord": "Discord",
    "telegram-desktop": "Telegram",
    "telegram": "Telegram",
    "org.telegram.desktop": "Telegram",
    "spotify": "Spotify",
    "com.spotify.client": "Spotify",
    "teams": "Microsoft Teams",
    "ms-teams": "Microsoft Teams",
    "zoom": "Zoom",
    "steam": "Steam",
    "mpv": "mpv",
    "io.mpv.mpv": "mpv",
    "zathura": "Zathura",
    "evince": "Document Viewer",
    "org.gnome.evince": "Document Viewer",
    "nautilus": "Files",
    "org.gnome.nautilus": "Files",
    "explorer": "File Explorer",
    "thunar": "Thunar",
    "dolphin": "Dolphin",
    "org.kde.dolphin": "Dolphin",
    "org.kde.filelight": "Filelight",
    "org.gnome.papers": "Papers",
    "windowsterminal": "Windows Terminal",
    "wt": "Windows Terminal",
    "cmd": "Command Prompt",
    "powershell": "PowerShell",
    "pwsh": "PowerShell",
    "notepad": "Notepad",
    "word": "Microsoft Word",
    "excel": "Microsoft Excel",
    "powerpnt": "Microsoft PowerPoint",
    "outlook": "Microsoft Outlook",
    "python3": "Python",
    "python": "Python",
    "pythonw": "Python",
    "system-sl": "Arise",
    "the system": "Arise",
    "arise": "Arise",
}

# Reverse-DNS ids repeat the vendor name and end in a generic word. When no
# explicit mapping exists, the interesting part is the last meaningful label.
_REVERSE_DNS_ROOTS = {
    "org",
    "com",
    "net",
    "io",
    "dev",
    "app",
    "md",
    "me",
    "co",
    "edu",
    "info",
    "xyz",
    "gg",
    "fr",
    "de",
    "uk",
    "us",
    "ca",
    "au",
    "nl",
}

_REVERSE_DNS_GENERIC = {
    "client",
    "app",
    "application",
    "desktop",
    "launcher",
    "bin",
    "main",
    "host",
    "package",
    "gtk",
    "qt",
    "linux",
    "electron",
    "stable",
    "appimage",
}



class ActivityUnavailable(RuntimeError):
    """The local ActivityWatch server cannot be reached right now."""


@dataclass(frozen=True)
class TitleSpan:
    """One window title inside an app-level session."""

    title: str
    start: float
    end: float
    active: float

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass(frozen=True)
class Session:
    """One continuous stretch of the same app.

    ``seconds`` is focus time: the window was open, including short pauses
    below the break threshold. ``active`` excludes every AFK minute, even the
    short ones that were stitched into the session. Window titles are kept as
    ordered child spans instead of splitting the session.
    """

    day: str
    app: str
    raw_app: str
    start: float
    end: float
    active: float
    spans: tuple[TitleSpan, ...] = ()

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def title(self) -> str:
        """The title that occupied the most of this session."""
        if not self.spans:
            return "(untitled)"
        return max(self.spans, key=lambda span: span.seconds).title

    @property
    def titles(self) -> tuple[str, ...]:
        return tuple(span.title for span in self.spans)

    @property
    def title_changes(self) -> int:
        return max(0, len(self.spans) - 1)


# ---------------------------------------------------------------------------
# Paths and schema
# ---------------------------------------------------------------------------


def derived_dir() -> Path:
    """Private directory for the aggregation index (never the raw database)."""
    return activitywatch_dir() / "derived"


def database_path() -> Path:
    return derived_dir() / "activity.db"


def _chmod_private(path: Path, mode: int) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def break_gap_seconds() -> float:
    """The configured pause that still counts as one focus session."""
    try:
        from system_sl.services import aw_daemon

        return max(60.0, float(aw_daemon.configured_break_minutes()) * 60.0)
    except Exception:  # pragma: no cover - settings are best effort
        return float(FALLBACK_BREAK_MINUTES * 60)


def _connect() -> sqlite3.Connection:
    directory = derived_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _chmod_private(directory, 0o700)
    connection = sqlite3.connect(database_path(), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    _ensure_schema(connection)
    _ensure_break_threshold(connection)
    harden_permissions()
    return connection


def _ensure_schema(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    connection.executescript(
        """
        DROP TABLE IF EXISTS title_spans;
        DROP TABLE IF EXISTS sessions;
        DROP TABLE IF EXISTS synced_days;
        DROP TABLE IF EXISTS meta;
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY,
            day TEXT NOT NULL,
            app TEXT NOT NULL,
            raw_app TEXT NOT NULL,
            title TEXT NOT NULL,
            start_utc REAL NOT NULL,
            end_utc REAL NOT NULL,
            seconds INTEGER NOT NULL,
            active_seconds INTEGER NOT NULL
        );
        CREATE INDEX sessions_day_app ON sessions(day, app, start_utc);
        CREATE TABLE title_spans (
            id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            start_utc REAL NOT NULL,
            end_utc REAL NOT NULL,
            seconds INTEGER NOT NULL,
            active_seconds INTEGER NOT NULL
        );
        CREATE INDEX title_spans_session ON title_spans(session_id, start_utc);
        CREATE TABLE synced_days (
            day TEXT PRIMARY KEY,
            synced_at TEXT NOT NULL
        );
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    connection.commit()


def _ensure_break_threshold(connection: sqlite3.Connection) -> None:
    """Rebuild the index when the break threshold changed.

    The threshold is part of sessionisation, not just presentation: a different
    value produces different sessions. Recording it beside the data means even
    a manual edit of aw_settings.json invalidates the index.
    """
    current = int(round(break_gap_seconds()))
    row = connection.execute(
        "SELECT value FROM meta WHERE key='break_seconds'"
    ).fetchone()
    stored = None
    if row is not None:
        try:
            stored = int(row["value"])
        except (TypeError, ValueError):
            stored = None
    if stored == current:
        return
    connection.execute("DELETE FROM title_spans")
    connection.execute("DELETE FROM sessions")
    connection.execute("DELETE FROM synced_days")
    connection.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('break_seconds', ?)",
        (str(current),),
    )
    connection.commit()


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def as_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def day_bounds(day: date | datetime | str) -> tuple[float, float]:
    """Epoch seconds for local midnight to the next local midnight."""
    value = as_date(day)
    start = datetime.combine(value, time.min).astimezone()
    end = datetime.combine(value + timedelta(days=1), time.min).astimezone()
    return start.timestamp(), end.timestamp()


def _trim_fraction(text: str) -> str:
    """Keep at most six fractional digits, which every supported Python parses."""
    return _ISO_FRACTION.sub(lambda match: "." + (match.group(1) + "000000")[:6], text, 1)


def parse_timestamp(value: object) -> float | None:
    """Parse an ActivityWatch ISO timestamp into epoch seconds (UTC)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _trim_fraction(text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def _iso_utc(epoch: float) -> str:
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def format_duration(seconds: float) -> str:
    """Human duration: ``2h 7m``, ``48m``, ``<1m``."""
    total = int(round(max(0.0, seconds)))
    if total <= 0:
        return "0m"
    if total < 60:
        return "<1m"
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


def format_clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%H:%M")


# ---------------------------------------------------------------------------
# Event normalisation
# ---------------------------------------------------------------------------


def _event_span(event: dict) -> tuple[float, float] | None:
    start = parse_timestamp(event.get("timestamp") or event.get("starttime"))
    if start is None:
        return None
    end = parse_timestamp(event.get("endtime"))
    if end is None:
        try:
            duration = float(event.get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        if duration <= 0:
            return None
        end = start + duration
    if end <= start:
        return None
    return start, end


def _merge_intervals(
    intervals: Iterable[tuple[float, float]],
) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _clip_intervals(
    intervals: Iterable[tuple[float, float]], low: float, high: float
) -> list[tuple[float, float]]:
    result = []
    for start, end in intervals:
        start, end = max(start, low), min(end, high)
        if end > start:
            result.append((start, end))
    return result


def _subtract_intervals(
    whole: Iterable[tuple[float, float]], cuts: Sequence[tuple[float, float]]
) -> list[tuple[float, float]]:
    """Return the parts of *whole* not covered by *cuts* (both merged)."""
    result: list[tuple[float, float]] = []
    cuts = _merge_intervals(cuts)
    for start, end in whole:
        cursor = start
        for cut_start, cut_end in cuts:
            if cut_end <= cursor:
                continue
            if cut_start >= end:
                break
            if cut_start > cursor:
                result.append((cursor, min(cut_start, end)))
            cursor = max(cursor, cut_end)
            if cursor >= end:
                break
        if cursor < end:
            result.append((cursor, end))
    return result


def _humanize_name(name: str) -> str:
    """Turn ``filelight``/``Filelight``/``some-app`` into a display label."""
    value = (name or "").strip()
    if not value:
        return "Unknown"
    if value.islower():
        value = re.sub(r"[-_]+", " ", value).title()
    elif "-" in value or "_" in value:
        value = re.sub(r"[-_]+", " ", value)
    return value.strip() or "Unknown"


def _looks_like_reverse_dns(raw: str) -> bool:
    if " " in raw or not re.fullmatch(r"[A-Za-z0-9_.-]+", raw):
        return False
    segments = [segment for segment in raw.split(".") if segment]
    if len(segments) < 3:
        return False
    return segments[0].lower() in _REVERSE_DNS_ROOTS


def _friendly_reverse_dns(raw: str) -> str:
    """Best-effort readable name for ``org.kde.filelight`` and friends."""
    segments = [segment for segment in raw.split(".") if segment]
    while segments and segments[-1].lower() == "desktop":
        segments.pop()
    for segment in reversed(segments[1:]):
        lowered = segment.lower()
        if lowered in _REVERSE_DNS_GENERIC:
            continue
        if lowered in _REVERSE_DNS_ROOTS:
            continue
        return _humanize_name(segment)
    return _humanize_name(segments[-1]) if segments else "Unknown"


def normalize_app(raw_app: str) -> str:
    """Map a watcher app id to the label a person recognizes."""
    raw = (raw_app or "").strip()
    if not raw:
        return "Unknown"
    lowered = raw.lower()
    if lowered in _APP_NAMES:
        return _APP_NAMES[lowered]
    if lowered.endswith(".desktop"):
        lowered = lowered[: -len(".desktop")]
        if lowered in _APP_NAMES:
            return _APP_NAMES[lowered]
    if lowered.startswith("chrome-"):
        # Chrome installs each web app (WhatsApp, Gmail, ...) as its own
        # app id. They are still Chrome to the user.
        return "Google Chrome"
    if lowered.startswith("org.gnome.") and lowered.endswith("terminal"):
        return "Terminal"

    # Windows' aw-watcher-window reports the process image name (``Code.exe``)
    # and may include a full path. Match the basename without ``.exe`` so the
    # same friendly labels apply, then humanise unknown executables without
    # leaving the extension in the label.
    base = re.split(r"[\\/]", lowered)[-1]
    stripped = base[:-4] if base.endswith(".exe") else base
    if stripped != lowered and stripped in _APP_NAMES:
        return _APP_NAMES[stripped]
    if base.endswith(".exe") and re.fullmatch(r"[a-z0-9._ -]+", stripped):
        return stripped.replace("_", " ").replace("-", " ").replace(".", " ").title()

    if _looks_like_reverse_dns(raw):
        # Flatpak reverse-DNS ids such as ``org.gnome.Papers`` or
        # ``com.spotify.Client`` are readable only after stripping the vendor
        # prefix and the generic trailing word.
        return _friendly_reverse_dns(raw)
    if re.fullmatch(r"[a-z0-9._-]+", raw):
        return raw.replace("_", " ").replace("-", " ").replace(".", " ").title()
    return raw


def normalize_title(raw_app: str, raw_title: str) -> str:
    title = (raw_title or "").strip()
    if not title:
        match = _CHROME_WEB_APP.match(raw_app or "")
        if match:
            return match.group(1)
        return "(untitled)"
    return _BROWSER_SUFFIX.sub("", title).strip() or title


def _window_parts(event: dict) -> tuple[float, float, str, str, str] | None:
    span = _event_span(event)
    if span is None:
        return None
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    raw_app = str(data.get("app") or "")
    title = normalize_title(raw_app, str(data.get("title") or ""))
    return span[0], span[1], normalize_app(raw_app), raw_app, title


def _away_spans(afk_events: Iterable[dict]) -> list[tuple[float, float]]:
    spans = []
    for event in afk_events:
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if str(data.get("status") or "").lower() == "not-afk":
            continue
        span = _event_span(event)
        if span is not None:
            spans.append(span)
    return spans


# ---------------------------------------------------------------------------
# Session building
# ---------------------------------------------------------------------------


def _overlap_seconds(
    start: float, end: float, intervals: Sequence[tuple[float, float]]
) -> float:
    total = 0.0
    for low, high in intervals:
        overlap_start = max(start, low)
        overlap_end = min(end, high)
        if overlap_end > overlap_start:
            total += overlap_end - overlap_start
    return total


def _focus_blocks(
    intervals: Iterable[tuple[float, float]], gap: float
) -> list[tuple[float, float]]:
    """Work periods separated only by breaks at or above *gap*."""
    blocks: list[list[float]] = []
    for start, end in _merge_intervals(intervals):
        if blocks and start - blocks[-1][1] < gap:
            blocks[-1][1] = max(blocks[-1][1], end)
        else:
            blocks.append([start, end])
    return [(start, end) for start, end in blocks]


def _gaps_between(
    blocks: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    return [
        (previous[1], following[0])
        for previous, following in zip(blocks, blocks[1:])
        if following[0] > previous[1]
    ]


def build_sessions(
    window_events: Iterable[dict],
    afk_events: Iterable[dict],
    day: date | datetime | str,
    *,
    break_gap: float | None = None,
) -> list[Session]:
    """Clip window events to the day and stitch short pauses into sessions.

    A session is one app from the first heartbeat to the last. Window-title
    changes inside it stay as child spans; only away spans at or above
    ``break_gap`` split it, and short AFK blips remain part of the session (and
    are reflected in ``active`` instead). Consecutive title spans are merged
    across gaps below the threshold, sub-3-second churn is dropped, and a
    session that crosses local midnight is clipped by the day bounds supplied
    here.
    """
    value = as_date(day)
    low, high = day_bounds(value)
    gap = float(break_gap) if break_gap is not None else break_gap_seconds()
    gap = max(MIN_SESSION_SECONDS, gap)

    away = _clip_intervals(_merge_intervals(_away_spans(afk_events)), low, high)
    # Only long away spans break a session. Short AFK blips stay inside it.
    long_away = [(start, end) for start, end in away if end - start >= gap]
    tracked = _subtract_intervals([(low, high)], long_away)
    active_intervals = _subtract_intervals([(low, high)], away)

    parts: list[tuple[float, float, str, str, str]] = []
    for event in window_events:
        part = _window_parts(event)
        if part is None:
            continue
        start, end, app, raw_app, title = part
        start, end = max(start, low), min(end, high)
        if end <= start:
            continue
        for tracked_start, tracked_end in tracked:
            overlap_start = max(start, tracked_start)
            overlap_end = min(end, tracked_end)
            if overlap_end > overlap_start:
                parts.append((overlap_start, overlap_end, app, raw_app, title))

    parts.sort()
    # First merge repeated heartbeats for the same app + title. These are the
    # title spans the detail panel shows inside a session.
    merged_titles: list[list] = []
    for start, end, app, raw_app, title in parts:
        last = merged_titles[-1] if merged_titles else None
        if (
            last is not None
            and last[2] == app
            and last[4] == title
            and start - last[1] < gap
        ):
            last[1] = max(last[1], end)
        else:
            merged_titles.append([start, end, app, raw_app, title])

    # Then group consecutive title spans into app-level sessions. A different
    # app in between still splits the session, so returning to an app after a
    # real switch creates a new block.
    grouped: list[dict] = []
    for start, end, app, raw_app, title in merged_titles:
        if end - start < MIN_SESSION_SECONDS:
            continue
        group = grouped[-1] if grouped else None
        if group is not None and group["app"] == app and start - group["end"] < gap:
            group["end"] = max(group["end"], end)
            group["spans"].append((start, end, title))
        else:
            grouped.append(
                {
                    "app": app,
                    "raw_app": raw_app,
                    "start": start,
                    "end": end,
                    "spans": [(start, end, title)],
                }
            )

    day_key = value.isoformat()
    sessions = []
    for group in grouped:
        spans = tuple(
            TitleSpan(
                title=title,
                start=start,
                end=end,
                active=min(end - start, _overlap_seconds(start, end, active_intervals)),
            )
            for start, end, title in group["spans"]
        )
        sessions.append(
            Session(
                day=day_key,
                app=group["app"],
                raw_app=group["raw_app"],
                start=group["start"],
                end=group["end"],
                active=min(
                    group["end"] - group["start"],
                    _overlap_seconds(
                        group["start"], group["end"], active_intervals
                    ),
                ),
                spans=spans,
            )
        )
    return sessions


# ---------------------------------------------------------------------------
# HTTP access to the local server
# ---------------------------------------------------------------------------


def _aw_settings() -> dict:
    try:
        from system_sl.services import aw_daemon

        settings = aw_daemon.load_aw_settings()
        return settings if isinstance(settings, dict) else {}
    except Exception:
        return {}


def _external_base_url(settings: dict | None = None) -> str:
    """Return the configured external server's base URL, or ``""``.

    Only an http(s) URL is accepted: the settings file is user-editable and
    this value is fed straight to ``urllib``.
    """
    settings = _aw_settings() if settings is None else settings
    try:
        from system_sl.services import aw_provider

        mode = aw_provider.resolve_mode(settings)
    except Exception:
        mode = settings.get("mode")
    if mode != "external":
        return ""
    raw = str(settings.get("external_url") or "http://127.0.0.1:5600").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    if parsed.query or parsed.fragment or "?" in raw or "#" in raw:
        return ""
    try:
        parsed.port  # raises ValueError for malformed port
    except ValueError:
        return ""
    return raw.rstrip("/")


def server_port() -> int:
    """The port the configured ActivityWatch server listens on."""
    external = _external_base_url()
    if external:
        try:
            parsed = urllib.parse.urlsplit(external)
            port = parsed.port
        except ValueError:
            parsed = None
            port = None
        if port:
            return int(port)
        if parsed is not None:
            return 443 if parsed.scheme.lower() == "https" else 80
    from system_sl.services import aw_daemon

    return aw_daemon.configured_port() or aw_daemon.default_port()


def _server_base_url(port: int | None = None) -> str:
    if port is not None:
        return f"http://127.0.0.1:{int(port)}"
    external = _external_base_url()
    if external:
        return external
    return f"http://127.0.0.1:{server_port()}"


def _http_json(port: int | None, path: str, timeout: float = 1.5):
    url = f"{_server_base_url(port)}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def server_available(port: int | None = None) -> bool:
    try:
        _http_json(port, "/api/0/info", timeout=1.5)
    except (OSError, ValueError, urllib.error.URLError):
        return False
    return True


def is_tracking_enabled() -> bool:
    from system_sl.services import aw_daemon

    return aw_daemon.is_aw_user_enabled()


def fetch_events(
    low: float,
    high: float,
    port: int | None = None,
) -> tuple[list[dict], list[dict]]:
    """Fetch window and AFK events from the local server for ``[low, high]``.

    Raises :class:`ActivityUnavailable` when the server cannot be reached, so
    callers keep the last good index instead of wiping it.
    """
    active_port = port
    try:
        buckets = _http_json(active_port, "/api/0/buckets")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise ActivityUnavailable("ActivityWatch is not running right now.") from exc
    if not isinstance(buckets, dict):
        raise ActivityUnavailable("ActivityWatch returned an unexpected response.")

    window_events: list[dict] = []
    afk_events: list[dict] = []
    params = urllib.parse.urlencode(
        {"start": _iso_utc(low), "end": _iso_utc(high), "limit": -1}
    )
    for bucket_id, meta in buckets.items():
        bucket_type = str((meta or {}).get("type") or "")
        if bucket_type not in {"currentwindow", "afkstatus"}:
            continue
        path = (
            f"/api/0/buckets/{urllib.parse.quote(str(bucket_id), safe='')}"
            f"/events?{params}"
        )
        try:
            events = _http_json(active_port, path)
        except (OSError, ValueError, urllib.error.URLError):
            # One broken bucket must not hide the others (a watcher may be
            # restarting while another host's bucket is still healthy).
            continue
        if isinstance(events, dict):
            events = events.get("events")
        if not isinstance(events, list):
            continue
        target = window_events if bucket_type == "currentwindow" else afk_events
        target.extend(event for event in events if isinstance(event, dict))
    return window_events, afk_events


# ---------------------------------------------------------------------------
# Writing and syncing
# ---------------------------------------------------------------------------


def _replace_day(connection: sqlite3.Connection, day: str, sessions: Sequence[Session]) -> None:
    connection.execute(
        "DELETE FROM title_spans WHERE session_id IN "
        "(SELECT id FROM sessions WHERE day=?)",
        (day,),
    )
    connection.execute("DELETE FROM sessions WHERE day=?", (day,))
    for session in sessions:
        cursor = connection.execute(
            """
            INSERT INTO sessions(
                day, app, raw_app, title, start_utc, end_utc, seconds,
                active_seconds
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session.day,
                session.app,
                session.raw_app,
                session.title,
                session.start,
                session.end,
                int(round(session.seconds)),
                int(round(session.active)),
            ),
        )
        session_id = cursor.lastrowid
        connection.executemany(
            """
            INSERT INTO title_spans(
                session_id, title, start_utc, end_utc, seconds, active_seconds
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    session_id,
                    span.title,
                    span.start,
                    span.end,
                    int(round(span.seconds)),
                    int(round(span.active)),
                )
                for span in session.spans
            ],
        )
    connection.commit()


def rebuild_day(
    day: date | datetime | str,
    window_events: Iterable[dict],
    afk_events: Iterable[dict],
) -> int:
    """Replace one day in the index from already-fetched events."""
    value = as_date(day)
    sessions = build_sessions(window_events, afk_events, value)
    connection = _connect()
    try:
        _replace_day(connection, value.isoformat(), sessions)
    finally:
        connection.close()
    return len(sessions)


def is_synced(day: date | datetime | str) -> bool:
    value = as_date(day)
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT 1 FROM synced_days WHERE day=?", (value.isoformat(),)
        ).fetchone()
    finally:
        connection.close()
    return row is not None


def needs_sync(day: date | datetime | str) -> bool:
    """Today always changes; older days only need one successful sync."""
    value = as_date(day)
    return value >= date.today() or not is_synced(value)


def sync_days(
    days: Iterable[date | datetime | str],
    *,
    force: bool = False,
    port: int | None = None,
) -> dict:
    """Fetch and rebuild the requested days. Raises when the server is down."""
    values = sorted({as_date(day) for day in days})
    pending = [day for day in values if force or needs_sync(day)]
    if not pending:
        return {"synced_days": 0, "sessions": 0}

    low, _ = day_bounds(pending[0])
    _, high = day_bounds(pending[-1])
    window_events, afk_events = fetch_events(
        low - FETCH_LOOKBACK_SECONDS, high, port=port
    )

    written = 0
    connection = _connect()
    now = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
    try:
        for day in pending:
            sessions = build_sessions(window_events, afk_events, day)
            _replace_day(connection, day.isoformat(), sessions)
            connection.execute(
                "INSERT OR REPLACE INTO synced_days(day, synced_at) VALUES (?, ?)",
                (day.isoformat(), now),
            )
            written += len(sessions)
        connection.commit()
    finally:
        connection.close()
    return {"synced_days": len(pending), "sessions": written}


def sync_recent(days: int = SYNC_LOOKBACK_DAYS, *, port: int | None = None) -> dict:
    today = date.today()
    return sync_days(
        [today - timedelta(days=offset) for offset in range(max(1, days))],
        port=port,
    )


# ---------------------------------------------------------------------------
# Queries used by the Activity window
# ---------------------------------------------------------------------------


def _session_rows(connection: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT id, app, raw_app, title, start_utc, end_utc, seconds,
               active_seconds
        FROM sessions
        WHERE day=?
        ORDER BY start_utc
        """,
        (day,),
    ).fetchall()


def _spans_for_day(
    connection: sqlite3.Connection, day: str
) -> dict[int, list[sqlite3.Row]]:
    rows = connection.execute(
        """
        SELECT t.session_id, t.title, t.start_utc, t.end_utc, t.seconds,
               t.active_seconds
        FROM title_spans t
        JOIN sessions s ON s.id = t.session_id
        WHERE s.day=?
        ORDER BY t.start_utc
        """,
        (day,),
    ).fetchall()
    grouped: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(int(row["session_id"]), []).append(row)
    return grouped


def _span_payload(row: sqlite3.Row) -> dict:
    return {
        "title": row["title"],
        "start": format_clock(row["start_utc"]),
        "end": format_clock(row["end_utc"]),
        "start_utc": row["start_utc"],
        "end_utc": row["end_utc"],
        "seconds": int(row["seconds"] or 0),
        "active_seconds": int(row["active_seconds"] or 0),
    }


def _session_payload(
    row: sqlite3.Row, spans: Sequence[sqlite3.Row]
) -> dict:
    title_spans = [_span_payload(span) for span in spans]
    dominant = max(title_spans, key=lambda item: item["seconds"], default=None)
    return {
        "app": row["app"],
        "title": dominant["title"] if dominant else row["title"],
        "start": format_clock(row["start_utc"]),
        "end": format_clock(row["end_utc"]),
        "start_utc": row["start_utc"],
        "end_utc": row["end_utc"],
        "seconds": int(row["seconds"] or 0),
        "active_seconds": int(row["active_seconds"] or 0),
        "titles": title_spans,
        "title_count": len(title_spans),
        "title_changes": max(0, len(title_spans) - 1),
    }


def _day_metrics(rows: Sequence[sqlite3.Row], gap: float) -> dict:
    """Focus blocks and breaks shared by the summary and the timeline."""
    intervals = [(row["start_utc"], row["end_utc"]) for row in rows]
    blocks = _focus_blocks(intervals, gap)
    breaks = [
        {
            "start": format_clock(start),
            "end": format_clock(end),
            "start_utc": start,
            "end_utc": end,
            "seconds": int(round(end - start)),
        }
        for start, end in _gaps_between(blocks)
    ]
    longest = max((end - start for start, end in blocks), default=0.0)
    return {
        "break_seconds": sum(item["seconds"] for item in breaks),
        "breaks": breaks,
        "focus_blocks": len(blocks),
        "longest_focus_seconds": int(round(longest)),
        "first_activity_utc": min((row["start_utc"] for row in rows), default=None),
        "last_activity_utc": max((row["end_utc"] for row in rows), default=None),
    }


def day_summary(day: date | datetime | str) -> dict:
    """Focus and active totals, breaks and app shares for one day."""
    value = as_date(day)
    gap = break_gap_seconds()
    connection = _connect()
    try:
        rows = _session_rows(connection, value.isoformat())
    finally:
        connection.close()

    apps: dict[str, dict] = {}
    for row in rows:
        entry = apps.setdefault(
            row["app"],
            {
                "app": row["app"],
                "seconds": 0,
                "active_seconds": 0,
                "sessions": 0,
            },
        )
        entry["seconds"] += int(row["seconds"] or 0)
        entry["active_seconds"] += int(row["active_seconds"] or 0)
        entry["sessions"] += 1

    total = sum(entry["seconds"] for entry in apps.values())
    total_active = sum(entry["active_seconds"] for entry in apps.values())
    ordered = sorted(
        apps.values(), key=lambda item: (-item["seconds"], item["app"].lower())
    )
    for entry in ordered:
        entry["share"] = (entry["seconds"] / total) if total else 0.0

    return {
        "day": value.isoformat(),
        "total_seconds": total,
        "active_seconds": total_active,
        "apps": ordered,
        **_day_metrics(rows, gap),
    }


def day_timeline(day: date | datetime | str) -> dict:
    """Every app-level session grouped into lanes, plus the day's breaks."""
    value = as_date(day)
    gap = break_gap_seconds()
    connection = _connect()
    try:
        rows = _session_rows(connection, value.isoformat())
        spans = _spans_for_day(connection, value.isoformat())
    finally:
        connection.close()

    lanes: dict[str, dict] = {}
    for row in rows:
        lane = lanes.setdefault(
            row["app"],
            {
                "app": row["app"],
                "seconds": 0,
                "active_seconds": 0,
                "sessions": [],
            },
        )
        payload = _session_payload(row, spans.get(int(row["id"]), []))
        lane["seconds"] += payload["seconds"]
        lane["active_seconds"] += payload["active_seconds"]
        lane["sessions"].append(payload)

    ordered = sorted(
        lanes.values(), key=lambda item: (-item["seconds"], item["app"].lower())
    )
    metrics = _day_metrics(rows, gap)
    day_start, day_end = day_bounds(value)
    return {
        "day": value.isoformat(),
        "start_utc": metrics["first_activity_utc"],
        "end_utc": metrics["last_activity_utc"],
        "day_start_utc": day_start,
        "day_end_utc": day_end,
        "lanes": ordered,
        "breaks": metrics["breaks"],
    }


def app_detail(day: date | datetime | str, app: str) -> dict:
    """One app's sessions (with title spans) and per-title totals."""
    value = as_date(day)
    connection = _connect()
    try:
        rows = connection.execute(
            """
            SELECT id, app, raw_app, title, start_utc, end_utc, seconds,
                   active_seconds
            FROM sessions
            WHERE day=? AND app=?
            ORDER BY start_utc
            """,
            (value.isoformat(), app),
        ).fetchall()
        spans = _spans_for_day(connection, value.isoformat())
    finally:
        connection.close()

    sessions = [
        _session_payload(row, spans.get(int(row["id"]), [])) for row in rows
    ]

    titles: dict[str, dict] = {}
    for session in sessions:
        for span in session["titles"]:
            entry = titles.setdefault(
                span["title"],
                {
                    "title": span["title"],
                    "seconds": 0,
                    "active_seconds": 0,
                    "sessions": [],
                },
            )
            entry["seconds"] += span["seconds"]
            entry["active_seconds"] += span["active_seconds"]
            entry["sessions"].append(
                {
                    "start": span["start"],
                    "end": span["end"],
                    "start_utc": span["start_utc"],
                    "end_utc": span["end_utc"],
                    "seconds": span["seconds"],
                    "active_seconds": span["active_seconds"],
                }
            )

    total = sum(session["seconds"] for session in sessions)
    ordered = sorted(
        titles.values(), key=lambda item: (-item["seconds"], item["title"])
    )
    for entry in ordered:
        entry["share"] = (entry["seconds"] / total) if total else 0.0
    return {
        "day": value.isoformat(),
        "app": app,
        "seconds": total,
        "active_seconds": sum(session["active_seconds"] for session in sessions),
        "sessions": sessions,
        "titles": ordered,
    }


def invalidate_index() -> None:
    """Drop the derived sessions so the next refresh rebuilds them.

    Used when a setting that changes sessionisation (the break threshold)
    changes. The raw ActivityWatch database is never touched.
    """
    connection = _connect()
    try:
        connection.execute("DELETE FROM title_spans")
        connection.execute("DELETE FROM sessions")
        connection.execute("DELETE FROM synced_days")
        connection.commit()
    finally:
        connection.close()


def last_sync_day() -> str | None:
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT day FROM synced_days ORDER BY synced_at DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()
    return row["day"] if row else None


# ---------------------------------------------------------------------------
# Deletion
# ---------------------------------------------------------------------------


def delete_all_data() -> None:
    """Stop tracking and delete the raw and derived activity databases.

    The on/off preference is turned off as well: deleting a history should
    not quietly start a new one at the next login. The binaries and settings
    are kept, so the user can turn tracking back on from Settings. This is
    the "forget everything it saw" action.
    """
    from system_sl.services import aw_daemon

    try:
        aw_daemon.disable_activitywatch()
    except Exception:  # pragma: no cover - stopping is best effort
        try:
            aw_daemon.stop_background_process()
        except Exception:
            pass
    base = activitywatch_dir()
    for name in ("sqlite.db", "sqlite.db-wal", "sqlite.db-shm", "sqlite.db-journal"):
        try:
            (base / name).unlink()
        except OSError:
            pass
    # A custom ``db_path`` points at the same raw ActivityWatch database
    # somewhere else; deleting history must not leave it behind.
    custom_db = _aw_settings().get("db_path")
    if custom_db:
        try:
            custom_path = Path(str(custom_db)).expanduser()
        except (OSError, ValueError):
            custom_path = None
        if custom_path is not None:
            for path in (
                custom_path,
                custom_path.with_name(custom_path.name + "-wal"),
                custom_path.with_name(custom_path.name + "-shm"),
                custom_path.with_name(custom_path.name + "-journal"),
            ):
                try:
                    path.unlink()
                except OSError:
                    pass
    derived = derived_dir()
    try:
        for path in derived.iterdir():
            try:
                path.unlink()
            except OSError:
                pass
        derived.rmdir()
    except OSError:
        pass
