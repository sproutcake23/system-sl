"""Local persistence for Daily Intel.

Everything lives in the same ``~/.config/system-sl`` directory as the rest of
the application and uses the project's JSON conventions. Writes are atomic:
a crash mid-save leaves the previous file intact instead of a truncated one.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from system_sl.utils.paths import get_tasks_file_path

CONFIG_FILENAME = "intel_config.json"
ARTICLES_FILENAME = "intel_articles.json"
BRIEFINGS_FILENAME = "intel_briefings.json"
FEEDBACK_FILENAME = "intel_feedback.json"
SUMMARIES_FILENAME = "intel_summaries.json"
SOURCES_FILENAME = "intel_sources.json"
SOURCE_STATE_FILENAME = "intel_source_state.json"
CONTENT_FILENAME = "intel_content.json"

DEFAULT_CONFIG: dict = {
    "version": 1,
    "enabled": False,
    "ai_summaries": False,
    "preferred_topics": [],
    "disabled_sources": [],
    "max_articles": 9,
    "fetch_interval_hours": 6,
    "extract_full_articles": True,
    "max_extractions_per_run": 6,
    "story_clustering": True,
    "exploration_percent": 12,
    "goal_sources_enabled": True,
    "goal_source_remote_consent": False,
    "last_fetch": None,
    "last_updated": None,
}

MAX_CONTENT_ENTRIES = 300

DEFAULT_FEEDBACK: dict = {
    "version": 1,
    "articles": {},
    "topics": {},
    "blocks": {},
    "events": [],
    "updated_at": None,
}

VALID_ACTIONS = {"like", "dislike", "save", "known", "topic_not_interested", "topic_interest"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _topic_value(feedback: dict, topic: str) -> int:
    """Read a topic preference without trusting corrupt JSON."""
    try:
        return int(feedback.get("topics", {}).get(topic, 0))
    except (TypeError, ValueError):
        return 0


# Article actions can move a topic preference between -2 and +3. The value -3
# is reserved for the explicit "not interested" action so three incidental
# dislikes can never hide an entire category.
_TOPIC_FLOOR = -2
_TOPIC_CEILING = 3
_TOPIC_MUTED = -3


def _bump_topic(feedback: dict, topic: str, delta: int) -> None:
    current = _topic_value(feedback, topic)
    if current <= _TOPIC_MUTED:
        # An explicit mute stays until the player resets preferences or
        # explicitly shows interest again.
        return
    feedback.setdefault("topics", {})[topic] = max(
        _TOPIC_FLOOR, min(_TOPIC_CEILING, current + delta)
    )


class IntelStore:
    """Reads and writes Daily Intel JSON files."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        if data_dir is None:
            data_dir = Path(get_tasks_file_path(CONFIG_FILENAME)).parent
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # Serialises read-modify-write cycles (config, caches, feedback). The
        # GUI setters and background refreshes share this lock, so a refresh
        # can never save an older config snapshot over a newer user change.
        self._lock = threading.RLock()

        self.config_path = self.data_dir / CONFIG_FILENAME
        self.articles_path = self.data_dir / ARTICLES_FILENAME
        self.briefings_path = self.data_dir / BRIEFINGS_FILENAME
        self.feedback_path = self.data_dir / FEEDBACK_FILENAME
        self.summaries_path = self.data_dir / SUMMARIES_FILENAME
        self.sources_path = self.data_dir / SOURCES_FILENAME
        self.source_state_path = self.data_dir / SOURCE_STATE_FILENAME
        self.content_path = self.data_dir / CONTENT_FILENAME
        self.source_plan_path = self.data_dir / "intel_source_plan.json"

    # ------------------------------------------------------------------
    # Low-level JSON helpers
    # ------------------------------------------------------------------

    def _load(self, path: Path, default):
        if not path.is_file():
            return json.loads(json.dumps(default))
        try:
            with path.open("r", encoding="utf-8") as handle:
                text = handle.read().strip()
            if not text:
                return json.loads(json.dumps(default))
            data = json.loads(text)
        except (OSError, ValueError, TypeError):
            return json.loads(json.dumps(default))
        return data

    def _save(self, path: Path, data) -> bool:
        tmp_name: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.data_dir,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_name = handle.name
                json.dump(data, handle, indent=2, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
            return True
        except (OSError, TypeError, ValueError):
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            return False

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def load_config(self) -> dict:
        with self._lock:
            raw = self._load(self.config_path, DEFAULT_CONFIG)
            if not isinstance(raw, dict):
                raw = {}
            config = dict(DEFAULT_CONFIG)
            config.update({key: value for key, value in raw.items() if key in DEFAULT_CONFIG})

            config["enabled"] = bool(config.get("enabled", False))
            config["ai_summaries"] = config.get("ai_summaries") is True

            topics = config.get("preferred_topics")
            config["preferred_topics"] = [str(item) for item in topics] if isinstance(topics, list) else []

            disabled = config.get("disabled_sources")
            config["disabled_sources"] = [str(item) for item in disabled] if isinstance(disabled, list) else []

            try:
                config["max_articles"] = max(3, min(20, int(config.get("max_articles", 9))))
            except (TypeError, ValueError):
                config["max_articles"] = 9
            try:
                config["fetch_interval_hours"] = max(1, min(72, int(config.get("fetch_interval_hours", 6))))
            except (TypeError, ValueError):
                config["fetch_interval_hours"] = 6
            try:
                config["max_extractions_per_run"] = max(
                    0, min(12, int(config.get("max_extractions_per_run", 6)))
                )
            except (TypeError, ValueError):
                config["max_extractions_per_run"] = 6
            config["extract_full_articles"] = config.get("extract_full_articles") is not False
            config["story_clustering"] = config.get("story_clustering") is not False
            try:
                percent = int(round(float(config.get("exploration_percent", 12))))
            except (TypeError, ValueError):
                percent = 12
            config["exploration_percent"] = max(10, min(15, percent))
            config["goal_sources_enabled"] = config.get("goal_sources_enabled") is not False
            config["goal_source_remote_consent"] = (
                config.get("goal_source_remote_consent") is True
            )

            for key in ("last_fetch", "last_updated"):
                if config.get(key) is not None and not isinstance(config.get(key), str):
                    config[key] = None
            return config

    def save_config(self, config: dict) -> bool:
        with self._lock:
            merged = dict(DEFAULT_CONFIG)
            if isinstance(config, dict):
                merged.update({key: value for key, value in config.items() if key in DEFAULT_CONFIG})
            return self._save(self.config_path, merged)

    def mutate_config(self, mutate) -> dict:
        """Apply ``mutate(config)`` to a fresh snapshot under the store lock."""
        with self._lock:
            config = self.load_config()
            mutate(config)
            self.save_config(config)
            return config

    def update_config(self, **fields) -> dict:
        """Change only the given config fields, preserving concurrent edits."""
        def apply(config: dict) -> None:
            for key, value in fields.items():
                if key in DEFAULT_CONFIG:
                    config[key] = value

        return self.mutate_config(apply)

    # ------------------------------------------------------------------
    # Source registry and per-source state
    # ------------------------------------------------------------------

    def load_source_definitions(self) -> dict:
        raw = self._load(
            self.sources_path,
            {"version": 2, "removed_defaults": [], "sources": []},
        )
        if not isinstance(raw, dict):
            return {"version": 2, "removed_defaults": [], "sources": []}
        sources = raw.get("sources")
        removed = raw.get("removed_defaults")
        return {
            "version": 2,
            "removed_defaults": [str(item) for item in removed] if isinstance(removed, list) else [],
            "sources": [item for item in sources if isinstance(item, dict)] if isinstance(sources, list) else [],
        }

    def save_source_definitions(self, definitions: dict) -> bool:
        payload = definitions if isinstance(definitions, dict) else {}
        sources = payload.get("sources")
        removed = payload.get("removed_defaults")
        return self._save(
            self.sources_path,
            {
                "version": 2,
                "updated_at": _utc_now(),
                "removed_defaults": sorted({str(item) for item in removed}) if isinstance(removed, list) else [],
                "sources": [item for item in sources if isinstance(item, dict)] if isinstance(sources, list) else [],
            },
        )

    def load_source_state(self) -> dict:
        raw = self._load(self.source_state_path, {"version": 1, "sources": {}})
        if isinstance(raw, dict) and isinstance(raw.get("sources"), dict):
            return raw["sources"]
        return {}

    def save_source_state(self, state: dict) -> bool:
        return self._save(
            self.source_state_path,
            {
                "version": 1,
                "updated_at": _utc_now(),
                "sources": state if isinstance(state, dict) else {},
            },
        )

    # ------------------------------------------------------------------
    # Extracted article content cache
    # ------------------------------------------------------------------

    def load_content_cache(self) -> dict:
        raw = self._load(self.content_path, {"version": 1, "articles": {}})
        if isinstance(raw, dict) and isinstance(raw.get("articles"), dict):
            return raw["articles"]
        return {}

    def get_content(self, article_id: str) -> Optional[dict]:
        entry = self.load_content_cache().get(article_id)
        return entry if isinstance(entry, dict) else None

    def save_content(self, article_id: str, entry: dict) -> bool:
        if not article_id or not isinstance(entry, dict):
            return False
        with self._lock:
            content = self.load_content_cache()
            content[article_id] = entry
            if len(content) > MAX_CONTENT_ENTRIES:
                ordered = sorted(
                    content.items(),
                    key=lambda item: str(item[1].get("fetched_at") or ""),
                )
                for old_id, _ in ordered[: len(content) - MAX_CONTENT_ENTRIES]:
                    content.pop(old_id, None)
            return self._save(
                self.content_path,
                {"version": 1, "updated_at": _utc_now(), "articles": content},
            )

    def clear_content(self) -> bool:
        return self._save(self.content_path, {"version": 1, "articles": {}})

    # ------------------------------------------------------------------
    # Articles
    # ------------------------------------------------------------------

    def load_articles(self) -> list[dict]:
        raw = self._load(self.articles_path, {"version": 1, "articles": []})
        if isinstance(raw, dict):
            raw = raw.get("articles", [])
        if not isinstance(raw, list):
            return []
        return [article for article in raw if isinstance(article, dict) and article.get("id")]

    def save_articles(self, articles: list[dict]) -> bool:
        return self._save(
            self.articles_path,
            {
                "version": 1,
                "updated_at": _utc_now(),
                "articles": [article for article in articles if isinstance(article, dict)],
            },
        )

    # ------------------------------------------------------------------
    # Briefings
    # ------------------------------------------------------------------

    def load_briefings(self) -> dict:
        raw = self._load(self.briefings_path, {"version": 1, "briefings": {}})
        if isinstance(raw, dict) and isinstance(raw.get("briefings"), dict):
            return raw["briefings"]
        return {}

    def get_briefing(self, date: str) -> Optional[dict]:
        briefing = self.load_briefings().get(date)
        return briefing if isinstance(briefing, dict) else None

    def latest_briefing(self) -> Optional[dict]:
        briefings = self.load_briefings()
        if not briefings:
            return None
        latest_date = max(briefings)
        briefing = briefings.get(latest_date)
        return briefing if isinstance(briefing, dict) else None

    def save_briefing(self, briefing: dict) -> bool:
        if not isinstance(briefing, dict) or not briefing.get("date"):
            return False
        with self._lock:
            briefings = self.load_briefings()
            briefings[briefing["date"]] = briefing

            # Keep the archive small; the UI only needs recent briefings for
            # novelty scoring and offline fallback.
            keep = sorted(briefings)[-21:]
            briefings = {date: briefings[date] for date in keep}
            return self._save(
                self.briefings_path,
                {"version": 1, "updated_at": _utc_now(), "briefings": briefings},
            )

    # ------------------------------------------------------------------
    # Feedback
    # ------------------------------------------------------------------

    def load_feedback(self) -> dict:
        raw = self._load(self.feedback_path, DEFAULT_FEEDBACK)
        if not isinstance(raw, dict):
            raw = {}
        feedback = {
            "version": 1,
            "articles": raw.get("articles") if isinstance(raw.get("articles"), dict) else {},
            "topics": raw.get("topics") if isinstance(raw.get("topics"), dict) else {},
            "blocks": raw.get("blocks") if isinstance(raw.get("blocks"), dict) else {},
            "events": raw.get("events") if isinstance(raw.get("events"), list) else [],
            "updated_at": raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None,
        }
        return feedback

    def save_feedback(self, feedback: dict) -> bool:
        return self._save(self.feedback_path, feedback)

    def article_feedback(self, article_id: str) -> dict:
        feedback = self.load_feedback()
        state = feedback.get("articles", {}).get(article_id)
        if not isinstance(state, dict):
            return {}
        return {
            key: bool(state.get(key))
            for key in ("liked", "disliked", "saved", "known")
            if state.get(key)
        }

    def record_feedback(
        self,
        article_id: str,
        action: str,
        *,
        topic: str | None = None,
        block: str | None = None,
    ) -> dict:
        """Record one player action and return the updated feedback payload."""
        if not article_id or action not in VALID_ACTIONS:
            return self.load_feedback()

        from system_sl.intel.semantics import OPPOSITE_BLOCK, bump_block

        with self._lock:
            feedback = self.load_feedback()
            articles = feedback["articles"]
            state = articles.get(article_id)
            if not isinstance(state, dict):
                state = {"liked": False, "disliked": False, "saved": False, "known": False}

            if action == "like":
                state["liked"] = not bool(state.get("liked"))
                if topic:
                    _bump_topic(feedback, topic, 1 if state["liked"] else -1)
                if state["liked"]:
                    state["disliked"] = False
                    if block:
                        bump_block(feedback, block, 1.0)
                elif block:
                    bump_block(feedback, block, -1.0)
            elif action == "dislike":
                state["disliked"] = not bool(state.get("disliked"))
                if topic:
                    _bump_topic(feedback, topic, -1 if state["disliked"] else 1)
                if state["disliked"]:
                    state["liked"] = False
                    if block:
                        bump_block(feedback, block, -1.0)
                        opposite = OPPOSITE_BLOCK.get(block)
                        if opposite:
                            bump_block(feedback, opposite, 1.0)
                elif block:
                    opposite = OPPOSITE_BLOCK.get(block)
                    bump_block(feedback, block, 1.0)
                    if opposite:
                        bump_block(feedback, opposite, -1.0)
            if block:
                state["block"] = block
            elif action == "save":
                state["saved"] = not bool(state.get("saved"))
            elif action == "known":
                state["known"] = not bool(state.get("known"))
            elif action == "topic_not_interested":
                if topic:
                    feedback["topics"][topic] = _TOPIC_MUTED
            elif action == "topic_interest":
                if topic:
                    feedback["topics"][topic] = min(
                        _TOPIC_CEILING, _topic_value(feedback, topic) + 1
                    )

            state["updated_at"] = _utc_now()
            articles[article_id] = state

            events = feedback["events"]
            events.append(
                {
                    "article_id": article_id,
                    "action": action,
                    "topic": topic,
                    "at": _utc_now(),
                }
            )
            feedback["events"] = events[-500:]
            feedback["updated_at"] = _utc_now()
            self.save_feedback(feedback)
            return feedback

    def reset_feedback(self) -> dict:
        with self._lock:
            feedback = json.loads(json.dumps(DEFAULT_FEEDBACK))
            feedback["updated_at"] = _utc_now()
            self.save_feedback(feedback)
            return feedback

    # ------------------------------------------------------------------
    # Goal-driven source plan
    # ------------------------------------------------------------------

    def load_source_plan(self) -> dict:
        raw = self._load(
            self.source_plan_path,
            {"version": 1, "generated_at": None, "domains": []},
        )
        if isinstance(raw, dict):
            raw.setdefault("domains", [])
            return raw
        return {"version": 1, "generated_at": None, "domains": []}

    def save_source_plan(self, plan: dict) -> bool:
        return self._save(
            self.source_plan_path,
            {
                "version": 1,
                "updated_at": _utc_now(),
                **(plan if isinstance(plan, dict) else {}),
            },
        )

    # ------------------------------------------------------------------
    # Summary cache
    # ------------------------------------------------------------------

    def load_summaries(self) -> dict:
        raw = self._load(self.summaries_path, {"version": 1, "summaries": {}})
        if isinstance(raw, dict) and isinstance(raw.get("summaries"), dict):
            return raw["summaries"]
        return {}

    def get_summary(self, key: str) -> Optional[dict]:
        summary = self.load_summaries().get(key)
        return summary if isinstance(summary, dict) else None

    def save_summary(self, key: str, summary: dict) -> bool:
        with self._lock:
            summaries = self.load_summaries()
            summaries[key] = summary
            # A generous cap keeps the cache useful without unbounded growth.
            if len(summaries) > 400:
                for old_key in list(summaries)[: len(summaries) - 400]:
                    summaries.pop(old_key, None)
            return self._save(
                self.summaries_path,
                {"version": 1, "updated_at": _utc_now(), "summaries": summaries},
            )

    def clear_summaries(self) -> None:
        self._save(self.summaries_path, {"version": 1, "summaries": {}})
