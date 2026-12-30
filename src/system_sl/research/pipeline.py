"""End-to-end Goal Research pipeline.

    tasks.json + goals.json
      -> local LLM (prompt #1): search queries
      -> DDGS / SearXNG: candidate URLs
      -> Spider research worker: guarded page text
      -> local LLM (prompt #2): grounded Markdown brief
      -> ~/.config/system-sl/research_briefs/<timestamp>.md

Everything runs locally: the LLM endpoint is checked with the project's
``_is_local_endpoint`` helper, and the crawl goes through the existing
``GuardProxy`` SSRF defenses. Long-running stages accept ``cancel_event`` and
``progress_cb`` and clean up both the research worker and any managed local
LLM server on cancellation.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from system_sl.chatbot import deep_research
from system_sl.chatbot.context_window import _message_text
from system_sl.chatbot.research_prompts import (
    MAX_QUERIES,
    build_combine_prompt,
    build_query_plan_prompt,
    build_summary_prompt,
    parse_query_plan,
)
from system_sl.chatbot.web_search import run_web_search
from system_sl.core import goals as goal_store
from system_sl.core import tasks as task_store
from system_sl.services import local_llm
from system_sl.utils.atomic_json import atomic_write_json
from system_sl.utils.paths import get_tasks_file_path

logger = logging.getLogger(__name__)

DEFAULT_MAX_URLS = 15
DEFAULT_MAX_PAGES = 15
DEFAULT_MAX_CHUNKS = 6
DEFAULT_CRAWL_TIMEOUT_S = 150.0
_CHUNK_CHARS = 7000
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid")


class GoalResearchError(RuntimeError):
    """Raised when the pipeline cannot complete."""


@dataclass
class GoalResearchResult:
    markdown: str
    markdown_path: str
    metadata_path: str
    queries: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    pages: int = 0
    model: str = ""
    base_url: str = ""
    errors: list[str] = field(default_factory=list)


def _cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise GoalResearchError("Goal Research was cancelled")


def _progress(progress_cb, message: str) -> None:
    if progress_cb is not None:
        try:
            progress_cb(message)
        except Exception:
            logger.debug("goal research progress callback failed", exc_info=True)


def _canonical_url(raw: str) -> str:
    url = html.unescape(str(raw or "")).rstrip(").,;")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PREFIXES)
    ]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, urlencode(query), ""))


def _snapshot() -> tuple[list[dict], list[dict]]:
    goals = [
        {"id": str(g.id), "text": str(g.text), "impact": getattr(g, "impact", None)}
        for g in goal_store.load_goals()
        if str(getattr(g, "text", "") or "").strip()
    ]
    tasks = [
        {k: t.get(k) for k in ("id", "title", "deadline", "category", "description") if t.get(k)}
        for t in task_store.load_tasks()
        if isinstance(t, dict) and str(t.get("title") or "").strip()
    ]
    return goals, tasks


def _invoke(llm, prompt: str) -> str:
    response = llm.invoke(prompt)
    if isinstance(response, str):
        return response.strip()
    return _message_text(response).strip()


def _collect_urls(
    queries: list[dict[str, str]],
    *,
    max_urls: int,
    search_fn: Callable[..., str],
    config=None,
    cancel_event: threading.Event | None,
    progress_cb,
) -> tuple[list[str], dict[str, list[str]]]:
    urls: list[str] = []
    refs: dict[str, list[str]] = {}
    seen: set[str] = set()
    for entry in queries:
        _cancel(cancel_event)
        query, ref = entry["query"], entry.get("ref", "")
        _progress(progress_cb, f"Searching: {query[:80]}")
        try:
            if search_fn is run_web_search:
                # Honour the passed config rather than only the on-disk one:
                # while SearXNG is selected, DDGS must never be contacted.
                results_text = search_fn(
                    query,
                    backend=getattr(config, "web_search_backend", None),
                    searxng_url=getattr(config, "searxng_url", None),
                )
            else:
                results_text = search_fn(query)
        except Exception as exc:
            logger.warning("goal research search failed for %r: %s", query, exc)
            continue
        for match in _URL_RE.findall(str(results_text or "")):
            url = _canonical_url(match)
            if not url or url in seen:
                continue
            seen.add(url)
            urls.append(url)
            refs.setdefault(url, [])
            if ref and ref not in refs[url]:
                refs[url].append(ref)
            if len(urls) >= max_urls:
                return urls, refs
    return urls, refs


def _crawl_urls(
    seeds: list[str],
    *,
    config,
    timeout_s: float,
    max_pages: int,
    cancel_event: threading.Event | None,
    progress_cb,
) -> dict[str, Any]:
    """Run the existing Spider worker once with all deduplicated seeds."""
    argv = deep_research.worker_argv()
    if argv is None:
        raise GoalResearchError(
            "The research worker is not installed. Enable Deep Research first "
            "so the app can download it, or install it from Settings."
        )
    browser = deep_research._browser_for_job(config)
    job = {
        "seeds": seeds,
        "max_depth": 0,  # only the searched pages, no recursive same-domain BFS
        "max_pages": max_pages,
        "timeout_s": timeout_s,
        "browser": browser.to_dict(),
        "engine": "auto",
        "max_chars_per_page": 4000,
    }
    with tempfile.TemporaryDirectory(prefix="system-sl-goal-research-") as tmp:
        tmp_path = Path(tmp)
        job_path, out_path, log_path = (
            tmp_path / "job.json",
            tmp_path / "result.json",
            tmp_path / "progress.log",
        )
        job_path.write_text(json.dumps(job), encoding="utf-8")
        with open(log_path, "wb") as log_handle:
            process = subprocess.Popen(
                [*argv, "--job", str(job_path), "--out", str(out_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                start_new_session=(os.name == "posix"),
            )
        deadline = time.monotonic() + timeout_s + 15.0
        try:
            while process.poll() is None:
                _cancel(cancel_event)
                if time.monotonic() > deadline:
                    raise GoalResearchError("Goal Research crawl timed out")
                try:
                    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                        try:
                            payload = json.loads(line).get("progress")
                        except ValueError:
                            continue
                        if isinstance(payload, dict) and payload.get("url"):
                            _progress(
                                progress_cb,
                                f"Reading {payload['url']} ({payload.get('pages', 0)} pages)",
                            )
                except OSError:
                    pass
                time.sleep(0.3)
            _cancel(cancel_event)
            if not out_path.is_file():
                raise GoalResearchError("The research worker did not return a result")
            result = json.loads(out_path.read_text(encoding="utf-8"))
            if not isinstance(result, dict):
                raise GoalResearchError("The research worker returned an invalid result")
            return result
        finally:
            if process.poll() is None:
                deep_research._terminate(process)


def _summarize(
    llm,
    *,
    pages: list[dict[str, Any]],
    refs_by_url: dict[str, list[str]],
    goals: list[dict],
    tasks: list[dict],
    max_chunks: int,
    cancel_event: threading.Event | None,
    progress_cb,
) -> str:
    """Group pages by the goal/task that surfaced them and summarize each group."""
    groups: dict[str, list[dict[str, Any]]] = {}
    goal_contexts = {str(g.get("text", "")): str(g.get("text", "")) for g in goals}
    task_contexts = {str(t.get("title", "")): str(t.get("title", "")) for t in tasks}
    for page in pages:
        url = str(page.get("url") or "")
        for ref in refs_by_url.get(url, []):
            groups.setdefault(ref, [])
            if page not in groups[ref]:
                groups[ref].append(page)

    if not groups:
        groups["All sources"] = list(pages)

    # Prioritise higher-impact goals, then tasks, then alphabetical.
    impact = {str(g.get("text", "")): int(g.get("impact") or 0) for g in goals}
    ordered = sorted(
        groups,
        key=lambda ref: (-impact.get(ref, 0), 0 if ref in goal_contexts else 1, ref),
    )[:max_chunks]

    sections: list[str] = []
    for ref in ordered:
        _cancel(cancel_event)
        _progress(progress_cb, f"Summarizing sources: {ref[:60]}")
        chunks: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        used = 0
        for page in groups[ref]:
            size = len(str(page.get("text") or ""))
            if current and used + size > _CHUNK_CHARS:
                chunks.append(current)
                current, used = [], 0
            current.append(page)
            used += size
        if current:
            chunks.append(current)

        notes: list[str] = []
        for chunk in chunks[:2]:
            prompt = build_summary_prompt(
                section=ref,
                pages=chunk,
                context=goal_contexts.get(ref) or task_contexts.get(ref, ""),
            )
            if prompt:
                note = _invoke(llm, prompt)
                if note:
                    notes.append(note)
        if len(notes) > 1:
            combined = _invoke(llm, build_combine_prompt(section=ref, notes=notes))
            sections.append(combined or "\n\n".join(notes))
        elif notes:
            sections.append(notes[0])
    return "\n\n---\n\n".join(s for s in sections if s)


def _write_brief(markdown: str, metadata: dict) -> tuple[str, str]:
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    brief_dir = Path(get_tasks_file_path("research_briefs"))
    brief_dir.mkdir(parents=True, exist_ok=True)
    timestamped = brief_dir / f"{stamp}.md"
    timestamped.write_text(markdown, encoding="utf-8")
    latest = Path(get_tasks_file_path("research_brief_latest.md"))
    latest.write_text(markdown, encoding="utf-8")
    metadata_path = get_tasks_file_path("research_brief_meta.json")
    atomic_write_json(metadata_path, dict(metadata, latest_path=str(latest), path=str(timestamped)))
    return str(timestamped), metadata_path


def run_goal_research(
    *,
    config=None,
    allow_download: bool = False,
    max_queries: int = MAX_QUERIES,
    max_urls: int = DEFAULT_MAX_URLS,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
    crawl_timeout_s: float = DEFAULT_CRAWL_TIMEOUT_S,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
    llm=None,
    search_fn: Callable[[str], str] | None = None,
    crawl_fn: Callable[..., dict[str, Any]] | None = None,
) -> GoalResearchResult:
    """Run the full tasks/goals -> web -> grounded markdown pipeline."""
    _cancel(cancel_event)
    goals, tasks = _snapshot()
    if not goals and not tasks:
        raise GoalResearchError("There are no goals or tasks to research yet.")

    search_fn = search_fn or run_web_search
    crawl_fn = crawl_fn or _crawl_urls
    owned_server: local_llm.LocalLLMServer | None = None
    session_id = f"goal-research-{uuid.uuid4().hex[:8]}"
    errors: list[str] = []
    try:
        base_url = model_name = ""
        if llm is None:
            base_url, model_name, owned_server = local_llm.resolve_local_endpoint(
                config,
                allow_download=allow_download,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            if not local_llm.is_local_base_url(base_url):
                raise GoalResearchError(
                    "Goal Research refuses to send goals or tasks to a remote model."
                )
            from system_sl.chatbot.llm_factory import create_llm

            llm = create_llm(
                "openai",
                model_name,
                base_url=base_url,
                api_key="dummy",
                temperature=0.0,
                max_tokens=1200,
                session_id=session_id,
            )

        _progress(progress_cb, "Planning search queries…")
        plan_prompt = build_query_plan_prompt(goals, tasks, max_queries=max_queries)
        if not plan_prompt:
            raise GoalResearchError("No usable goals or tasks were found.")
        queries = parse_query_plan(_invoke(llm, plan_prompt), max_queries=max_queries)
        if not queries:
            raise GoalResearchError(
                "The local model did not return any usable search queries. Try again or "
                "use a stronger local model."
            )
        _cancel(cancel_event)

        urls, refs_by_url = _collect_urls(
            queries,
            max_urls=max_urls,
            search_fn=search_fn,
            config=config,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if not urls:
            raise GoalResearchError("Web search did not return any usable URLs.")
        _cancel(cancel_event)

        _progress(progress_cb, f"Crawling {len(urls)} pages…")
        result = crawl_fn(
            urls,
            config=config,
            timeout_s=crawl_timeout_s,
            max_pages=max_pages,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        pages = [p for p in (result.get("pages") or []) if isinstance(p, dict) and p.get("text")]
        errors = [str(e) for e in (result.get("errors") or [])]
        if not pages:
            raise GoalResearchError(
                "The crawl returned no readable pages. "
                + ("; ".join(errors[:2]) if errors else "")
            )
        _cancel(cancel_event)

        body = _summarize(
            llm,
            pages=pages,
            refs_by_url=refs_by_url,
            goals=goals,
            tasks=tasks,
            max_chunks=max_chunks,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if not body.strip():
            raise GoalResearchError("The local model did not produce a usable summary.")

        source_lines = "\n".join(
            f"- {p.get('title') or '(no title)'} — {p.get('url')}" for p in pages
        )
        markdown = (
            "# Goal Research Brief\n\n"
            f"Generated: {datetime.now().isoformat(timespec='seconds')}  \n"
            f"Model: {model_name or getattr(config, 'system_model', 'local')}  \n"
            f"Sources: {len(pages)} pages from {len(queries)} queries\n\n"
            "---\n\n"
            + body.strip()
            + "\n\n---\n\n## Source index\n\n"
            + source_lines
            + "\n"
        )
        metadata = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "model": model_name or getattr(config, "system_model", "local"),
            "base_url": base_url,
            "queries": [q["query"] for q in queries],
            "urls": urls,
            "pages": len(pages),
            "errors": errors,
        }
        path, meta_path = _write_brief(markdown, metadata)
        _progress(progress_cb, "Goal Research brief saved")
        return GoalResearchResult(
            markdown=markdown,
            markdown_path=path,
            metadata_path=meta_path,
            queries=metadata["queries"],
            urls=urls,
            pages=len(pages),
            model=metadata["model"],
            base_url=base_url,
            errors=errors,
        )
    finally:
        if owned_server is not None:
            owned_server.stop()
        try:
            from system_sl.chatbot.llm_factory import cancel_current_stream

            cancel_current_stream(session_id)
        except Exception:
            pass
