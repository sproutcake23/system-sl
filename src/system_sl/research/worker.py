"""Standalone deep-research crawl worker (the B2 payload).

Protocol (deliberately boring, subprocess-friendly):

- Input: a JSON job file (``--job``) with ``seeds``, ``max_depth``,
  ``max_pages``, ``timeout_s``, ``browser`` (a ``BrowserChoice`` dict) and
  ``engine`` (``auto`` | ``spider`` | ``static``).
- Output: one JSON result file (``--out``) with ``engine``, ``pages``
  (``{url, title, text}``) and ``errors``. Progress is JSON lines on
  stderr. The process exit code is 0 whenever a result file was written.

Engines, in preference order for ``auto``:

- ``spider`` — the Rust Spider crawler (``spider_rs``). HTTP fetching works
  with no browser at all; when a system Chromium-family browser (or the
  optional pinned Chrome Headless Shell download) is available, the worker
  launches it with a private profile and drives it over CDP so JS-rendered
  pages are captured too. All requests go through the loopback guard proxy
  so non-public URLs are blocked before any connection is opened.
- ``static`` — the guarded ``research.page_fetch`` BFS. No browser and no
  native crawler; used when ``spider_rs`` is not installed (source checkouts
  without the research extra) and as the honest fallback everywhere else.

``--check`` prints a JSON capability report (module versions, detected
browser) and exits 0 — the frozen-build gate uses it the way the main app
uses ``--check-vector``/``--check-web-search``.

This module must stay importable without the GUI stack: the worker build
excludes PySide6. Keep imports lazy (spider_rs/browser launch inside the
engine functions) so ``--check`` and the static engine work anywhere.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import importlib.util
import json
import os
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from system_sl.intel.extraction import extract_readable_text
from system_sl.research.browser_detect import BrowserChoice, detect_system_browser
from system_sl.research.guard_proxy import GuardProxy
from system_sl.research.page_fetch import FetchedPage, extract_links, fetch_page, is_public_url_bounded


def _clear_loader_path_env() -> None:
    """Drop LD_LIBRARY_PATH/DYLD_LIBRARY_PATH from the worker environment.

    The PyInstaller bootloader points these at the bundle's ``_internal``
    dir so bundled libraries resolve. External browsers inherit the
    environment, so a system Chromium then loads the bundle's (older,
    CI-built) ``libbrotlidec.so.1`` instead of the distro one and dies
    with an undefined-symbol error. The worker's own libraries are found
    via RUNPATH, so clearing the variables only affects child browsers.
    """
    for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        os.environ.pop(var, None)


def _emit_progress(payload: dict) -> None:
    print(json.dumps({"progress": payload}), file=sys.stderr, flush=True)


def _dist_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return ""


def capability_report() -> dict:
    browser_choice = detect_system_browser()
    executable = ""
    try:
        from system_sl.research.browser_launch import resolve_browser_executable

        resolved = resolve_browser_executable(browser_choice)
        executable = str(resolved) if resolved is not None else ""
    except Exception:
        pass
    return {
        "python": sys.version.split()[0],
        "spider_rs": _dist_version("spider-rs") if importlib.util.find_spec("spider_rs") else "",
        "browser": browser_choice.label,
        "browser_executable": executable,
    }


def _fetch_with_spider(url: str, *, proxy_url: str, endpoint: str, timeout_s: float) -> FetchedPage:
    """Fetch exactly one page through Spider (and headless Chrome when *endpoint*)."""
    from spider_rs import Website

    result = FetchedPage(url=url)
    timeout_ms = max(1000, int(timeout_s * 1000))
    website = (
        Website(url)
        .with_budget({"*": 1})
        .with_request_timeout(timeout_ms)
        .with_proxies([proxy_url])
        .with_respect_robots_txt(True)
        .with_user_agent("system-sl-deep-research")
    )
    if endpoint:
        website.with_chrome_connection(endpoint)
    pages: list = []

    def on_page(page) -> None:
        pages.append(page)

    website.crawl(on_page, headless=bool(endpoint))
    if not pages:
        result.error = "spider returned no page"
        return result
    page = pages[-1]
    status = int(getattr(page, "status_code", 0) or 0)
    html_text = str(getattr(page, "content", "") or "")
    final_url = str(getattr(page, "url", "") or url)
    result.final_url = final_url
    if status >= 400:
        result.error = f"HTTP {status}"
        return result
    if not html_text:
        result.error = "empty response"
        return result
    try:
        result.title = str(page.title() or "")[:200]
    except Exception:
        result.title = ""
    result.text = extract_readable_text(html_text, final_url)
    result.links = extract_links(html_text, final_url)
    return result


async def _crawl_spider(job: dict, deadline: float, progress) -> list[dict]:
    from system_sl.research.browser_launch import (
        BrowserUnavailableError,
        resolve_browser_executable,
        start_browser,
    )

    browser = BrowserChoice.from_dict(job.get("browser"))
    executable = resolve_browser_executable(browser)
    if executable is None and browser.kind != "bundled":
        raise BrowserUnavailableError(f"No usable browser for {browser.label}")

    async with GuardProxy(is_public_url_bounded) as proxy:
        session = None
        try:
            if executable is not None:
                launch_timeout = min(20.0, max(1.0, deadline - time.monotonic()))
                try:
                    session = await asyncio.to_thread(
                        start_browser, browser, proxy.url, launch_timeout
                    )
                except BrowserUnavailableError:
                    # A broken configured/system browser must not lose the
                    # HTTP crawl: Spider fetches without a browser too.
                    session = None
            endpoint = session.endpoint if session is not None else ""

            async def fetch_one(url: str) -> FetchedPage:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return FetchedPage(url=url, error="deadline exceeded")
                try:
                    return await asyncio.to_thread(
                        _fetch_with_spider,
                        url,
                        proxy_url=proxy.url,
                        endpoint=endpoint,
                        timeout_s=max(1.0, min(30.0, remaining)),
                    )
                except Exception as exc:
                    return FetchedPage(url=url, error=f"{type(exc).__name__}: {exc}"[:300])

            return await _bfs(job, deadline, progress, fetch_one)
        finally:
            if session is not None:
                await asyncio.to_thread(session.close)


async def _bfs(job: dict, deadline: float, progress, fetch_one) -> list[dict]:
    """Breadth-first same-domain crawl over an async one-page fetcher."""
    max_pages = max(1, int(job.get("max_pages") or 25))
    max_depth = max(0, int(job.get("max_depth") if job.get("max_depth") is not None else 2))
    max_chars = max(500, int(job.get("max_chars_per_page") or 4000))
    seeds = [str(s) for s in (job.get("seeds") or []) if str(s).startswith(("http://", "https://"))]
    allowed_hosts = {urlsplit(s).netloc.lower() for s in seeds}
    queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
    seen: set[str] = set()
    pages: list[dict] = []
    attempted = 0
    while queue and attempted < max_pages and time.monotonic() < deadline:
        url, depth = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        attempted += 1
        progress({"url": url, "pages": len(pages), "attempted": attempted})
        if not is_public_url_bounded(url):
            continue
        page: FetchedPage = await fetch_one(url)
        if page.error or not page.text:
            continue
        final_url = page.final_url or url
        if not is_public_url_bounded(final_url):
            continue
        pages.append(
            {
                "url": final_url,
                "title": page.title[:200],
                "text": page.text[:max_chars],
            }
        )
        if depth < max_depth:
            for link in page.links:
                if urlsplit(link).netloc.lower() in allowed_hosts and link not in seen:
                    queue.append((link, depth + 1))
    return pages


async def _crawl_static(job: dict, deadline: float, progress) -> list[dict]:
    async def fetch_one(url: str) -> FetchedPage:
        remaining = deadline - time.monotonic()
        return fetch_page(url, timeout=max(1.0, min(30.0, remaining)))

    return await _bfs(job, deadline, progress, fetch_one)


_ENGINES = ("auto", "spider", "static")


def select_engine(job: dict) -> str:
    requested = str(job.get("engine") or "auto").strip().lower()
    if requested in ("crawl4ai", "playwright"):
        requested = "auto"  # legacy job files from older worker versions
    if requested in _ENGINES and requested != "auto":
        if requested == "spider" and importlib.util.find_spec("spider_rs") is None:
            return "static"
        return requested
    if importlib.util.find_spec("spider_rs") is not None:
        return "spider"
    return "static"


async def run_job(job: dict, progress=None) -> dict:
    progress = progress or _emit_progress
    deadline = time.monotonic() + max(5.0, float(job.get("timeout_s") or 180))
    engine = select_engine(job)
    errors: list[str] = []
    pages: list[dict] = []
    try:
        if engine == "spider":
            pages = await _crawl_spider(job, deadline, progress)
        else:
            engine = "static"
            pages = await _crawl_static(job, deadline, progress)
    except Exception as exc:
        # A crawler/browser failure (missing binary, version skew) must not
        # lose the whole job when the static tier can still answer.
        errors.append(f"{engine}: {type(exc).__name__}: {exc}"[:300])
        if engine != "static":
            engine = "static"
            try:
                pages = await _crawl_static(job, deadline, progress)
            except Exception as exc2:
                errors.append(f"static: {type(exc2).__name__}: {exc2}"[:300])
    return {
        "engine": engine,
        "pages": pages,
        "errors": errors,
        "browser": BrowserChoice.from_dict(job.get("browser")).label,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="system-sl-research-worker")
    parser.add_argument("--job", help="Path to the JSON job file")
    parser.add_argument("--out", help="Path to write the JSON result file")
    parser.add_argument("--check", action="store_true", help="Print capabilities as JSON and exit")
    _clear_loader_path_env()
    args = parser.parse_args(argv)

    if args.check:
        print(json.dumps(capability_report()))
        return 0
    if not args.job or not args.out:
        parser.error("--job and --out are required (or use --check)")

    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    if not isinstance(job, dict):
        job = {}
    result = asyncio.run(run_job(job))
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
