"""Derived/processed data layer (prototype).

Reads the existing source stores (tasks/goals JSON, Daily Intel JSON)
without modifying them and materializes queryable derived tables into a
SQLite database: rankings, goal matches, embeddings, resources (+FTS5),
briefing items and cross-layer resource/goal links.
"""

from typing import Any

__all__ = ["build_processed_db", "search_resources", "top_rankings", "expand_title", "record_user_alias", "pending_clarifications", "load_user_aliases"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from system_sl.processing import builder

        return getattr(builder, name)
    raise AttributeError(name)
