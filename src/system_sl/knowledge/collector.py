"""Collect visited links from ActivityWatch or local browser history.

The managed ActivityWatch setup records window titles and AFK state only, so
links usually have to come from the browser's own history database. When an
ActivityWatch browser-watcher bucket (``web.tab.current``) exists it is read
first and merged with history. Both are read locally; nothing is uploaded.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from system_sl.intel.sources import canonicalize_url

CHROMIUM_MICROSECOND_OFFSET = 11_644_473_600  # seconds between 1601 and 1970
_LOCAL_HOSTS = ("localhost", "127.", "0.0.0.0", "::1")


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))


def chromium_history_files() -> list[Path]:
    roots = (
        _config_home() / "google-chrome",
        _config_home() / "chromium",
        _config_home() / "BraveSoftware" / "Brave-Browser",
        _config_home() / "microsoft-edge",
        _config_home() / "vivaldi",
        _config_home() / "opera",
    )
    files: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in ("*/History", "*/User Data/*/History"):
            for path in root.glob(pattern):
                if path.is_file():
                    files.append(path)
    return sorted(set(files))


def firefox_history_files() -> list[Path]:
    roots = (
        _config_home() / "firefox",
        Path.home() / ".mozilla" / "firefox",
        Path.home() / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
    )
    files: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.glob("*/places.sqlite"):
            if path.is_file():
                files.append(path)
    return sorted(set(files))


def _copy_db(source: Path, target_dir: Path) -> Path:
    target = target_dir / source.name
    shutil.copy2(source, target)
    for suffix in ("-wal", "-shm"):
        sidecar = source.with_name(source.name + suffix)
        if sidecar.is_file():
            shutil.copy2(sidecar, target_dir / (source.name + suffix))
    return target


def _in_range(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    host = (parts.hostname or "").lower()
    if not host or host in _LOCAL_HOSTS or host.startswith("127."):
        return False
    return True


def _merge(target: dict[str, dict], visits: Iterable[dict]) -> None:
    for visit in visits:
        url = visit.get("url")
        if not isinstance(url, str) or not _in_range(url):
            continue
        canonical = canonicalize_url(url)
        if not canonical:
            continue
        record = target.get(canonical)
        if record is None:
            target[canonical] = {
                "url": url,
                "canonical_url": canonical,
                "title": str(visit.get("title") or ""),
                "first_seen": float(visit.get("first_seen") or visit.get("seen") or 0),
                "last_seen": float(visit.get("last_seen") or visit.get("seen") or 0),
                "duration": float(visit.get("duration") or 0),
                "sources": [str(visit.get("source") or "history")],
            }
            continue
        if not record["title"] and visit.get("title"):
            record["title"] = str(visit["title"])
        record["first_seen"] = min(record["first_seen"] or 1e18, float(visit.get("first_seen") or 1e18))
        record["last_seen"] = max(record["last_seen"], float(visit.get("last_seen") or 0))
        record["duration"] += float(visit.get("duration") or 0)
        source = str(visit.get("source") or "history")
        if source not in record["sources"]:
            record["sources"].append(source)


def _read_chromium(path: Path, start_ts: float, end_ts: float, temp_dir: Path) -> list[dict]:
    copied = _copy_db(path, temp_dir)
    start = int((start_ts + CHROMIUM_MICROSECOND_OFFSET) * 1_000_000)
    end = int((end_ts + CHROMIUM_MICROSECOND_OFFSET) * 1_000_000)
    connection = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
    try:
        try:
            rows = connection.execute(
                "SELECT urls.url, COALESCE(urls.title, ''), visits.visit_time, "
                "COALESCE(visits.visit_duration, 0) FROM visits JOIN urls "
                "ON visits.url = urls.id WHERE visits.visit_time >= ? AND visits.visit_time <= ?",
                (start, end),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = connection.execute(
                "SELECT urls.url, COALESCE(urls.title, ''), visits.visit_time, 0 "
                "FROM visits JOIN urls ON visits.url = urls.id "
                "WHERE visits.visit_time >= ? AND visits.visit_time <= ?",
                (start, end),
            ).fetchall()
    finally:
        connection.close()
    visits = []
    for url, title, visit_time, duration in rows:
        seen = float(visit_time) / 1_000_000 - CHROMIUM_MICROSECOND_OFFSET
        visits.append(
            {
                "url": url,
                "title": title,
                "first_seen": seen,
                "last_seen": seen,
                "duration": max(0.0, float(duration) / 1_000_000),
                "source": "chromium",
            }
        )
    return visits


def _read_firefox(path: Path, start_ts: float, end_ts: float, temp_dir: Path) -> list[dict]:
    copied = _copy_db(path, temp_dir)
    start = int(start_ts * 1_000_000)
    end = int(end_ts * 1_000_000)
    connection = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT p.url, COALESCE(p.title, ''), h.visit_date FROM moz_historyvisits h "
            "JOIN moz_places p ON h.place_id = p.id "
            "WHERE h.visit_date >= ? AND h.visit_date <= ?",
            (start, end),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        connection.close()
    visits = []
    for url, title, visit_date in rows:
        seen = float(visit_date) / 1_000_000
        visits.append(
            {
                "url": url,
                "title": title,
                "first_seen": seen,
                "last_seen": seen,
                "duration": 0.0,
                "source": "firefox",
            }
        )
    return visits


def collect_activitywatch_links(start_ts: float | None = None, end_ts: float | None = None) -> list[dict]:
    """Read URL events from ActivityWatch browser buckets when present."""
    try:
        from system_sl.services.activity_store import server_port, _server_base_url

        port = server_port()
        base = _server_base_url(port)
        with urllib.request.urlopen(f"{base}/api/0/buckets", timeout=1.5) as response:
            import json

            buckets = json.loads(response.read().decode("utf-8", errors="ignore"))
    except Exception:
        return []
    visits: list[dict] = []
    if not isinstance(buckets, dict):
        return visits
    for bucket_id, meta in buckets.items():
        bucket_type = str((meta or {}).get("type") or "")
        if bucket_type not in ("web.tab.current", "currenturl") and "web" not in str(bucket_id).lower():
            continue
        try:
            query = ""
            if start_ts is not None and end_ts is not None:
                start = datetime.fromtimestamp(start_ts, timezone.utc).isoformat()
                end = datetime.fromtimestamp(end_ts, timezone.utc).isoformat()
                query = "?" + urllib.parse.urlencode({"start": start, "end": end})
            url = f"{base}/api/0/buckets/{urllib.parse.quote(str(bucket_id), safe='')}/events{query}"
            with urllib.request.urlopen(url, timeout=2.0) as response:
                import json

                events = json.loads(response.read().decode("utf-8", errors="ignore"))
        except Exception:
            continue
        for event in events if isinstance(events, list) else []:
            data = event.get("data") if isinstance(event, dict) else None
            if not isinstance(data, dict):
                continue
            page_url = data.get("url")
            if not isinstance(page_url, str):
                continue
            try:
                seen = datetime.fromisoformat(str(event.get("timestamp")).replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            duration = float(event.get("duration") or 0)
            visits.append(
                {
                    "url": page_url,
                    "title": str(data.get("title") or ""),
                    "first_seen": seen,
                    "last_seen": seen + (duration if duration > 0 else 0),
                    "duration": duration,
                    "source": "activitywatch",
                }
            )
    return visits


def collect_links(
    start_ts: float,
    end_ts: float,
    *,
    chromium_files: Iterable[Path] | None = None,
    firefox_files: Iterable[Path] | None = None,
    include_history: bool = True,
    include_activitywatch: bool = True,
) -> list[dict]:
    """Collect and deduplicate visited links in ``[start_ts, end_ts]``."""
    merged: dict[str, dict] = {}
    if include_activitywatch:
        try:
            _merge(merged, collect_activitywatch_links(start_ts, end_ts))
        except Exception:
            pass
    if include_history:
        chromiums = list(chromium_files) if chromium_files is not None else chromium_history_files()
        firefoxes = list(firefox_files) if firefox_files is not None else firefox_history_files()
        if chromiums or firefoxes:
            with tempfile.TemporaryDirectory(prefix="sl-history-") as temp:
                temp_dir = Path(temp)
                for path in chromiums:
                    try:
                        _merge(merged, _read_chromium(path, start_ts, end_ts, temp_dir))
                    except Exception:
                        continue
                for path in firefoxes:
                    try:
                        _merge(merged, _read_firefox(path, start_ts, end_ts, temp_dir))
                    except Exception:
                        continue
    links = list(merged.values())
    links.sort(key=lambda item: item.get("last_seen") or 0, reverse=True)
    return links
