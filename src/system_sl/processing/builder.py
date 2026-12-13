"""Build the derived processed database from existing source stores.

Prototype contract:

* Sources are read-only. Nothing here writes tasks/goals/intel JSON.
* The output is a cache: delete processed.db and rebuild from sources.
* No new dependencies: stdlib sqlite3 (incl. FTS5), plus the existing
  MiniLM embedder (core.vector_converter) only when embed=True
  and a resource/task/goal has no stored vector.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from system_sl.utils.paths import get_tasks_file_path

SCHEMA_VERSION = 1
LINK_THRESHOLD = 0.35
SOURCE_FILES = (
    "tasks.json",
    "goals.json",
    "prioritize.json",
    "intel_articles.json",
    "intel_content.json",
    "intel_briefings.json",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rankings (
    task_id TEXT PRIMARY KEY,
    title TEXT, quadrant TEXT, rank INTEGER,
    score REAL, importance REAL, urgency REAL,
    goal_id TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS goal_matches (
    task_id TEXT, goal_id TEXT, score REAL, source TEXT,
    PRIMARY KEY (task_id, goal_id)
);
CREATE TABLE IF NOT EXISTS embeddings (
    entity_type TEXT, entity_id TEXT, model_revision TEXT,
    dim INTEGER, vector BLOB,
    PRIMARY KEY (entity_type, entity_id, model_revision)
);
CREATE TABLE IF NOT EXISTS resources (
    article_id TEXT PRIMARY KEY,
    title TEXT, category TEXT, source_id TEXT, source_name TEXT,
    reliability INTEGER, url TEXT, published_at TEXT, description TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS resources_fts
    USING fts5(article_id UNINDEXED, title, category, body);
CREATE TABLE IF NOT EXISTS briefing_items (
    briefing_date TEXT, article_id TEXT, section TEXT,
    r_score REAL, components_json TEXT, reasons_json TEXT,
    PRIMARY KEY (briefing_date, article_id, section)
);
CREATE TABLE IF NOT EXISTS resource_goal_links (
    article_id TEXT, goal_id TEXT, score REAL,
    PRIMARY KEY (article_id, goal_id)
);
CREATE TABLE IF NOT EXISTS build_meta (
    key TEXT PRIMARY KEY, value TEXT
);
"""


def default_config_dir() -> Path:
    return Path(get_tasks_file_path("tasks.json")).parent


def default_db_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "system-sl" / "processed.db"


def _read_json(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _source_hash(config_dir: Path) -> str:
    h = hashlib.sha256()
    for name in SOURCE_FILES:
        p = config_dir / name
        h.update(name.encode())
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _vec_bytes(vec: Sequence[float]) -> bytes:
    import array

    return array.array("f", (float(v) for v in vec)).tobytes()


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    try:
        from goal_engine.matching import cosine

        return float(cosine(a, b))
    except Exception:
        return 0.0


def _embedder_or_none(embed: bool, embedder):
    if embedder is not None:
        return embedder
    if not embed:
        return None
    try:
        from system_sl.core.vector_converter import make_embedder

        return make_embedder()
    except Exception:
        return None


def build_processed_db(
    config_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    *,
    embed: bool = False,
    embedder: Callable[[str], Sequence[float]] | None = None,
) -> dict:
    """Rebuild the derived DB from sources. Returns build stats."""
    cfg = Path(config_dir) if config_dir else default_config_dir()
    out = Path(db_path) if db_path else default_db_path()
    source_hash = _source_hash(cfg)
    embed_fn = _embedder_or_none(embed, embedder)

    tasks_raw = _read_json(cfg / "tasks.json", [])
    tasks = [t for t in tasks_raw if isinstance(t, dict)] if isinstance(tasks_raw, list) else []
    goals_raw = _read_json(cfg / "goals.json", {})
    goal_dicts = goals_raw.get("goals", []) if isinstance(goals_raw, dict) else []
    goals = [g for g in goal_dicts if isinstance(g, dict) and g.get("id")]
    prioritize = _read_json(cfg / "prioritize.json", {})
    ranked = prioritize.get("all_tasks_ranked", []) if isinstance(prioritize, dict) else []

    from system_sl.intel.storage import IntelStore

    store = IntelStore(cfg)
    articles = store.load_articles()
    content = store.load_content_cache()
    briefings = store.load_briefings()
    latest_date = max(briefings) if briefings else None
    latest = briefings.get(latest_date, {}) if latest_date else {}

    vectors: dict[tuple[str, str], list[float]] = {}
    links = 0
    conn = _connect(out)
    try:
        with conn:
            conn.executescript(_SCHEMA)
            for tbl in ("rankings", "goal_matches", "embeddings", "resources",
                        "resources_fts", "briefing_items", "resource_goal_links"):
                conn.execute(f"DELETE FROM {tbl}")

            for e in ranked if isinstance(ranked, list) else []:
                if not isinstance(e, dict):
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO rankings VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        str(e.get("id") or e.get("title") or ""),
                        e.get("title"), e.get("quadrant"), e.get("rank"),
                        e.get("score"), e.get("importance"), e.get("urgency"),
                        e.get("goal_id"), e.get("reason"),
                    ),
                )

            for t in tasks:
                if t.get("goal_id"):
                    conn.execute(
                        "INSERT OR REPLACE INTO goal_matches VALUES (?,?,?,?)",
                        (str(t.get("id", "")), str(t["goal_id"]),
                         t.get("goal_match_score"), t.get("goal_source")),
                    )

            model_revision = "stored"

            def add_embedding(kind: str, eid: str, text: str, stored=None):
                vec = stored
                if not vec and embed_fn is not None and text:
                    try:
                        vec = list(embed_fn(text))
                    except Exception:
                        vec = None
                if not vec:
                    return
                vectors[(kind, eid)] = [float(v) for v in vec]
                conn.execute(
                    "INSERT OR REPLACE INTO embeddings VALUES (?,?,?,?,?)",
                    (kind, eid, model_revision, len(vec), _vec_bytes(vec)),
                )

            for g in goals:
                add_embedding("goal", str(g["id"]), str(g.get("text", "")), g.get("vector"))
            for t in tasks:
                if t.get("id"):
                    add_embedding("task", str(t["id"]), str(t.get("title", "")), t.get("vector"))

            for a in articles:
                aid = str(a.get("id", ""))
                entry = content.get(aid) if isinstance(content, dict) else None
                body = ""
                if isinstance(entry, dict):
                    body = str(entry.get("text") or "")
                if not body:
                    body = str(a.get("description") or "")
                conn.execute(
                    "INSERT OR REPLACE INTO resources VALUES (?,?,?,?,?,?,?,?,?)",
                    (aid, a.get("title"), a.get("category"), a.get("source_id"),
                     a.get("source_name"), a.get("reliability"), a.get("url"),
                     a.get("published_at"), a.get("description")),
                )
                conn.execute(
                    "INSERT INTO resources_fts VALUES (?,?,?,?)",
                    (aid, a.get("title") or "", a.get("category") or "", body),
                )
                add_embedding("resource", aid, str(a.get("title", "")))

            sections = latest.get("sections", {}) if isinstance(latest, dict) else {}
            if isinstance(sections, dict):
                for section, entries in sections.items():
                    if not isinstance(entries, list):
                        continue
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        art = entry.get("article") or {}
                        score = entry.get("score") or {}
                        conn.execute(
                            "INSERT OR REPLACE INTO briefing_items VALUES (?,?,?,?,?,?)",
                            (
                                latest_date, str(art.get("id", "")), str(section),
                                score.get("R") if isinstance(score, dict) else None,
                                json.dumps(score, sort_keys=True),
                                json.dumps((score.get("reasons") or []) if isinstance(score, dict) else []),
                            ),
                        )

            for (kind, aid), avec in list(vectors.items()):
                if kind != "resource":
                    continue
                for (gkind, gid), gvec in vectors.items():
                    if gkind != "goal":
                        continue
                    s = _cosine(avec, gvec)
                    if s >= LINK_THRESHOLD:
                        conn.execute(
                            "INSERT OR REPLACE INTO resource_goal_links VALUES (?,?,?)",
                            (aid, gid, round(s, 4)),
                        )
                        links += 1

            meta = {
                "schema_version": str(SCHEMA_VERSION),
                "source_hash": source_hash,
                "computed_at": datetime.now(timezone.utc).isoformat(),
                "latest_briefing_date": latest_date or "",
                "embed": "true" if embed_fn is not None else "false",
            }
            conn.execute("DELETE FROM build_meta")
            conn.executemany(
                "INSERT INTO build_meta VALUES (?,?)", list(meta.items())
            )
    finally:
        conn.close()

    return {
        "db_path": str(out),
        "source_hash": source_hash[:12],
        "rankings": len(ranked) if isinstance(ranked, list) else 0,
        "goal_matches": sum(1 for t in tasks if t.get("goal_id")),
        "embeddings": len(vectors),
        "resources": len(articles),
        "briefing_items": sum(
            len(v) for v in (latest.get("sections") or {}).values() if isinstance(v, list)
        ) if isinstance(latest, dict) else 0,
        "resource_goal_links": links,
        "latest_briefing_date": latest_date,
    }


def search_resources(db_path: str | Path, query: str, limit: int = 5) -> list[dict]:
    """FTS5 search over processed resources."""
    conn = sqlite3.connect(Path(db_path))
    conn.row_factory = sqlite3.Row
    try:
        safe = '"' + query.replace('"', '""') + '"'
        rows = conn.execute(
            "SELECT r.article_id, r.title, r.category, r.url FROM resources r "
            "JOIN (SELECT article_id, rank FROM resources_fts "
            "WHERE resources_fts MATCH ?) f ON f.article_id = r.article_id "
            "ORDER BY f.rank LIMIT ?",
            (safe, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def top_rankings(db_path: str | Path, limit: int = 5) -> list[dict]:
    conn = sqlite3.connect(Path(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT title, quadrant, score FROM rankings ORDER BY rank LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def main(argv: Iterable[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Build the derived processed SQLite DB from JSON sources.")
    p.add_argument("--config-dir", default=None)
    p.add_argument("--db", default=None)
    p.add_argument("--embed", action="store_true", help="embed resource titles (MiniLM)")
    args = p.parse_args(list(argv) if argv is not None else None)
    stats = build_processed_db(args.config_dir, args.db, embed=args.embed)
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())