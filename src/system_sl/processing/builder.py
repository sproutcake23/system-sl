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
from system_sl.processing.expander import ExpansionResult, expand_title

SCHEMA_VERSION = 2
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
CREATE TABLE IF NOT EXISTS expansions (
    entity_type TEXT, entity_id TEXT, original_text TEXT, expanded_text TEXT,
    status TEXT, source TEXT, abbreviation TEXT, question TEXT,
    options_json TEXT, keywords_json TEXT,
    PRIMARY KEY(entity_type, entity_id)
);
CREATE TABLE IF NOT EXISTS user_aliases (
    abbrev TEXT, context_hint TEXT DEFAULT '', expanded TEXT,
    source TEXT DEFAULT 'user_answer',
    PRIMARY KEY(abbrev, context_hint)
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


def _load_user_aliases(db_path: Path) -> dict[str, str]:
    if not db_path.is_file():
        return {}
    try:
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT abbrev, expanded FROM user_aliases WHERE context_hint = ''"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return {str(a).lower(): str(e) for a, e in rows}


def load_user_aliases(db_path: Path) -> dict[str, str]:
    """Public read of user-confirmed aliases stored in a processed DB."""
    return _load_user_aliases(Path(db_path))


def record_user_alias(db_path: str | Path, abbrev: str, expanded: str, context_hint: str = "") -> None:
    """Persist a user-confirmed expansion so future builds reuse it."""
    conn = _connect(Path(db_path))
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS user_aliases ("
                "abbrev TEXT, context_hint TEXT DEFAULT '', expanded TEXT, "
                "source TEXT DEFAULT 'user_answer', "
                "PRIMARY KEY(abbrev, context_hint))"
            )
            conn.execute(
                "INSERT OR REPLACE INTO user_aliases VALUES (?,?,?,'user_answer')",
                (abbrev.lower(), context_hint, expanded),
            )
    finally:
        conn.close()


def pending_clarifications(db_path: str | Path) -> list[dict]:
    """Expansions awaiting a user answer (ambiguous/unknown short forms)."""
    conn = sqlite3.connect(Path(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT entity_type, entity_id, original_text, abbreviation, question, options_json "
            "FROM expansions WHERE status IN ('ambiguous', 'unknown') "
            "ORDER BY entity_type, entity_id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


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
    aliases: dict[str, str] | None = None,
) -> dict:
    """Rebuild the derived DB from sources. Returns build stats."""
    cfg = Path(config_dir) if config_dir else default_config_dir()
    out = Path(db_path) if db_path else default_db_path()
    source_hash = _source_hash(cfg)
    embed_fn = _embedder_or_none(embed, embedder)
    effective_aliases = {
        **_load_user_aliases(out),
        **{str(k).lower(): str(v) for k, v in (aliases or {}).items()},
    }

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
                        "resources_fts", "briefing_items", "resource_goal_links", "expansions"):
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

            expansions: dict[tuple[str, str], ExpansionResult] = {}
            for g in goals:
                expansions[("goal", str(g["id"]))] = expand_title(str(g.get("text", "")), effective_aliases)
            for t in tasks:
                if t.get("id"):
                    expansions[("task", str(t["id"]))] = expand_title(str(t.get("title", "")), effective_aliases)
            for (ekind, eid), exp in expansions.items():
                conn.execute(
                    "INSERT OR REPLACE INTO expansions VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        ekind, eid, exp.original, exp.expanded, exp.status,
                        exp.source, exp.abbreviation, exp.question,
                        json.dumps(exp.options), json.dumps(exp.keywords),
                    ),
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
                gexp = expansions.get(("goal", str(g["id"])))
                gtext = gexp.expanded if gexp and gexp.status == "expanded" else str(g.get("text", ""))
                gstored = None if (gexp is not None and gexp.expanded != gexp.original and embed_fn is not None) else g.get("vector")
                add_embedding("goal", str(g["id"]), gtext, gstored)
            for t in tasks:
                if t.get("id"):
                    texp = expansions.get(("task", str(t["id"])))
                    ttext = texp.expanded if texp and texp.status == "expanded" else str(t.get("title", ""))
                    tstored = None if (texp is not None and texp.expanded != texp.original and embed_fn is not None) else t.get("vector")
                    add_embedding("task", str(t["id"]), ttext, tstored)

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
        "expansions": len(expansions),
        "pending_clarifications": sum(1 for e in expansions.values() if e.needs_clarification),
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