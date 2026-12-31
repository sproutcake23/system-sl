"""Persisted settings + scheduling state for automatic link processing."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from system_sl.utils.paths import get_tasks_file_path

MAX_LOOKBACK_SECONDS = 7 * 24 * 3600


@dataclass
class KnowledgeConfig:
    enabled: bool = False
    interval_hours: float = 6.0
    max_links: int = 50
    include_exploring: bool = False
    allow_remote: bool = False
    first_run_lookback_hours: float = 24.0
    summarize_chats: bool = True
    last_chat_summary_day: str | None = None
    last_run_at: float | None = None
    last_status: dict = field(default_factory=dict)

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not (0 < float(self.interval_hours) <= 168):
            errors.append("Run interval must be between 1 and 168 hours")
        if int(self.max_links) < 0:
            errors.append("Max links cannot be negative")
        return errors

    def is_due(self, now_ts: float | None = None) -> bool:
        if not self.enabled:
            return False
        if self.last_run_at is None:
            return True
        now_ts = time.time() if now_ts is None else now_ts
        return (now_ts - self.last_run_at) >= float(self.interval_hours) * 3600

    def chat_summary_due(self, now_ts: float | None = None) -> str | None:
        """Return the ISO day to summarize when a daily chat summary is due.

        Yesterday (local) is due until ``last_chat_summary_day`` stamps it,
        so an app that was closed all day catches up on the next launch.
        """
        if not self.enabled or not self.summarize_chats:
            return None
        moment = datetime.fromtimestamp(
            time.time() if now_ts is None else now_ts, tz=timezone.utc
        ).astimezone()
        target = (moment.date() - timedelta(days=1)).isoformat()
        return None if self.last_chat_summary_day == target else target

    def run_window(self, now_ts: float | None = None) -> tuple[float, float]:
        """(start, end) timestamps for the next automatic run."""
        end = time.time() if now_ts is None else now_ts
        if self.last_run_at is None:
            start = end - float(self.first_run_lookback_hours) * 3600
        else:
            # Small overlap so links visited during the previous run are not missed;
            # dedupe in pipeline state makes re-checking cheap.
            start = self.last_run_at - 60
        start = max(start, end - MAX_LOOKBACK_SECONDS)
        return start, end

    def record_run(self, finished_ts: float, status: dict) -> None:
        self.last_run_at = finished_ts
        self.last_status = dict(status)


def knowledge_config_path() -> Path:
    return Path(get_tasks_file_path("knowledge_config.json"))


def load_knowledge_config() -> KnowledgeConfig:
    try:
        data = json.loads(knowledge_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return KnowledgeConfig()
    if not isinstance(data, dict):
        return KnowledgeConfig()

    def _float(key: str, default: float) -> float:
        try:
            return float(data.get(key, default))
        except (TypeError, ValueError):
            return default

    def _int(key: str, default: int) -> int:
        try:
            return int(data.get(key, default))
        except (TypeError, ValueError):
            return default

    last_run = data.get("last_run_at")
    try:
        last_run_f = float(last_run) if last_run is not None else None
    except (TypeError, ValueError):
        last_run_f = None
    status = data.get("last_status") if isinstance(data.get("last_status"), dict) else {}
    return KnowledgeConfig(
        enabled=data.get("enabled") is True,
        interval_hours=_float("interval_hours", 6.0),
        max_links=_int("max_links", 50),
        include_exploring=data.get("include_exploring") is True,
        allow_remote=data.get("allow_remote") is True,
        summarize_chats=data.get("summarize_chats") is not False,
        last_chat_summary_day=(
            data.get("last_chat_summary_day")
            if isinstance(data.get("last_chat_summary_day"), str)
            else None
        ),
        first_run_lookback_hours=_float("first_run_lookback_hours", 24.0),
        last_run_at=last_run_f,
        last_status=status,
    )


def save_knowledge_config(config: KnowledgeConfig) -> None:
    errors = config.validate()
    if errors:
        raise ValueError("; ".join(errors))
    path = knowledge_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "enabled": bool(config.enabled),
        "interval_hours": float(config.interval_hours),
        "max_links": int(config.max_links),
        "include_exploring": bool(config.include_exploring),
        "allow_remote": bool(config.allow_remote),
        "summarize_chats": bool(config.summarize_chats),
        "last_chat_summary_day": config.last_chat_summary_day,
        "first_run_lookback_hours": float(config.first_run_lookback_hours),
        "last_run_at": config.last_run_at,
        "last_status": dict(config.last_status or {}),
    }
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".knowledge.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def format_timestamp(ts: float | None) -> str:
    if not ts:
        return "never"
    try:
        return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "never"
