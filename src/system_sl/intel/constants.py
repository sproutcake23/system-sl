"""Shared limits and defaults for Daily Intel.

Keeping these in one module stops the registry, health tracker and briefing
service from drifting apart on interval bounds.
"""

from __future__ import annotations

MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 7 * 24 * 60
DEFAULT_INTERVAL_MINUTES = 6 * 60

MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_ROBOTS_BYTES = 64 * 1024
ROBOTS_TTL_SECONDS = 24 * 60 * 60
ROBOTS_ERROR_TTL_SECONDS = 15 * 60
