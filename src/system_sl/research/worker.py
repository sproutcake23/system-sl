"""Standalone deep-research crawl worker (the B2 payload).

Protocol (deliberately boring, subprocess-friendly):

- Input: a JSON job file (``--job``) with ``seeds``, ``max_depth``,
  ``max_pages``, ``timeout_s``, ``browser`` (a ``BrowserChoice`` dict) and
  ``engine`` (``auto`` | ``crawl4ai`` | ``playwright`` | ``static``).
- Output: one JSON result file (``--out``) with ``engine``, ``pages``
  (``{url, title, text}``) and ``errors``. Progress is JSON lines on
  stderr. The process exit code is 0 whenever a result file was written.

Engines, in preference order for ``auto``:

- ``crawl4ai`` — branded-channel or bundled browsers. Native deep crawl
  (BFS, same-domain) with LLM-ready Markdown. Crawl4AI has no
  ``executable_path`` option, so it cannot drive a distro Chromium binary.
- ``playwright`` — direct Playwright drive of an ``executable_path``
  browser (system Chromium/Brave/...), BFS over the rendered DOM.
- ``static`` — the guarded ``research.page_fetch`` BFS. No browser at all;
  used when neither library is installed (source checkouts) and as the
  honest floor everywhere else.

``--check`` prints a JSON capability report (module versions, detected
browser) and exits 0 — the frozen-build gate uses it the way the main app
uses ``--check-vector``/``--check-web-search``.

This module must stay importable without the GUI stack: the worker build
excludes PySide6. Keep imports lazy (crawl4ai/playwright inside the engine
functions) so ``--check`` and the static engine work anywhere.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import importlib.metadata
import importlib.util
import json
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from system_sl.intel.extraction import extract_readable_text
from system_sl.research.browser_detect import BrowserChoice, detect_system_browser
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
    return {
        "python": sys.version.split()[0],
        "crawl4ai": _dist_version("crawl4ai") if importlib.util.find_spec("crawl4ai") else "",
        "playwright": _dist_version("playwright") if importlib.util.find_spec("playwright") else "",
        "browser": detect_system_browser().label,
    }


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    # Crawl4AI MarkdownGenerationResult: prefer the pruned/fit variant.
    for attr in ("fit_markdown", "raw_markdown"):
        candidate = getattr(value, attr, None)
        if candidate:
            return str(candidate)
    return str(value)


def _result_page(result: object, max_chars: int) -> dict | None:
    if getattr(result, "success", True) is False:
        return None
    url = str(getattr(result, "url", "") or "")
    if not url or not is_public_url_bounded(url):
        return None
    title = ""
    metadata = getattr(result, "metadata", None)
    if isinstance(metadata, dict):
        title = str(metadata.get("title") or "")
    text = _clean_text(getattr(result, "markdown", "")).strip()
    return {"url": url, "title": title[:200], "text": text[:max_chars]}


def _build_crawl4ai_filter_chain():
    """Return a Crawl4AI FilterChain that blocks non-public URLs pre-fetch."""
    try:
        from crawl4ai.deep_crawling.filters import FilterChain, URLFilter
    except Exception:
        return None

    class _PublicURLFilter(URLFilter):
        def apply(self, url: str) -> bool:
            return is_public_url_bounded(str(url or ""))

    try:
        return FilterChain([_PublicURLFilter()])
    except Exception:
        return None


async def _crawl_crawl4ai(job: dict, deadline: float, progress) -> list[dict]:
    from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig

    try:
        from crawl4ai.deep_crawling import BFSDeepCrawlStrategy
    except ImportError:  # older/newer layouts
        from crawl4ai.deep_crawling.bfs_strategy import BFSDeepCrawlStrategy  # type: ignore

    browser = BrowserChoice.from_dict(job.get("browser"))
    max_pages = max(1, int(job.get("max_pages") or 25))
    max_depth = max(0, int(job.get("max_depth") if job.get("max_depth") is not None else 2))
    max_chars = max(500, int(job.get("max_chars_per_page") or 4000))
    browser_kwargs: dict = {
        "headless": True,
        "browser_type": str(job.get("browser_type") or "chromium"),
    }
    if browser.kind == "channel" and browser.channel:
        browser_kwargs["chrome_channel"] = browser.channel
    elif browser.kind == "bundled":
        browser_kwargs["chrome_channel"] = "chromium"

    strategy_kwargs: dict = {
        "max_depth": max_depth,
        "include_external": False,
        "max_pages": max_pages,
    }
    filter_chain = _build_crawl4ai_filter_chain()
    if filter_chain is not None:
        strategy_kwargs["filter_chain"] = filter_chain
    strategy = BFSDeepCrawlStrategy(**strategy_kwargs)
    run_config = CrawlerRunConfig(deep_crawl_strategy=strategy)

    pages: list[dict] = []
    seen: set[str] = set()
    async with AsyncWebCrawler(config=BrowserConfig(**browser_kwargs)) as crawler:
        for seed in job.get("seeds") or []:
            if time.monotonic() > deadline or len(pages) >= max_pages:
                break
            if not is_public_url_bounded(seed):
                continue
            progress({"url": seed, "pages": len(pages), "engine": "crawl4ai"})
            results = await crawler.arun(url=seed, config=run_config)
            if not isinstance(results, (list, tuple)):
                results = [results]
            for result in results:
                page = _result_page(result, max_chars)
                if page is None:
                    continue
                # Deep-crawl results include discovered and redirected URLs;
                # _result_page rejects non-public ones before they surface.
                if page["url"] in seen:
                    continue
                seen.add(page["url"])
                pages.append(page)
                if len(pages) >= max_pages:
                    break
    return pages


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


async def _crawl_playwright(job: dict, deadline: float, progress) -> list[dict]:
    from playwright.async_api import async_playwright

    browser = BrowserChoice.from_dict(job.get("browser"))
    page_timeout_ms = int(min(30.0, max(1.0, float(job.get("timeout_s") or 30))) * 1000)

    launch_kwargs: dict = {
        "headless": True,
        # Belt and braces alongside _clear_loader_path_env(): never let the
        # bundle's library path leak into an external browser process.
        "env": {**os.environ, "LD_LIBRARY_PATH": "", "DYLD_LIBRARY_PATH": ""},
    }
    if browser.kind == "executable" and browser.executable_path:
        launch_kwargs["executable_path"] = browser.executable_path
    elif browser.kind == "channel" and browser.channel:
        launch_kwargs["channel"] = browser.channel

    async with async_playwright() as pw:
        browser_obj = await pw.chromium.launch(**launch_kwargs)
        try:
            page = await browser_obj.new_page()
            if hasattr(page, "route"):

                async def _guard_route(route) -> None:
                    req_url = str(getattr(route.request, "url", "") or "")
                    scheme = urlsplit(req_url).scheme.lower()
                    if scheme in ("http", "https") and not is_public_url_bounded(req_url):
                        await route.abort()
                        return
                    await route.continue_()

                await page.route("**/*", _guard_route)

            async def fetch_one(url: str) -> FetchedPage:
                result = FetchedPage(url=url)
                try:
                    await page.goto(url, wait_until="load", timeout=page_timeout_ms)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=2500)
                    except Exception:
                        pass  # load is enough; networkidle is a bonus
                    html_text = await page.content()
                    result.final_url = page.url or url
                    result.title = (await page.title())[:200]
                    result.text = extract_readable_text(html_text, result.final_url)
                    result.links = extract_links(html_text, result.final_url)
                except Exception as exc:
                    result.error = f"{type(exc).__name__}: {exc}"[:300]
                return result

            return await _bfs(job, deadline, progress, fetch_one)
        finally:
            await browser_obj.close()


async def _crawl_static(job: dict, deadline: float, progress) -> list[dict]:
    async def fetch_one(url: str) -> FetchedPage:
        remaining = deadline - time.monotonic()
        return fetch_page(url, timeout=max(1.0, min(30.0, remaining)))

    return await _bfs(job, deadline, progress, fetch_one)


_ENGINES = ("auto", "crawl4ai", "playwright", "static")


def select_engine(job: dict) -> str:
    requested = str(job.get("engine") or "auto").strip().lower()
    if requested in _ENGINES and requested != "auto":
        return requested
    if requested not in _ENGINES:
        requested = "auto"
    browser = BrowserChoice.from_dict(job.get("browser"))
    if browser.kind == "executable":
        # Crawl4AI cannot launch by executable path; drive Playwright directly.
        return "playwright" if importlib.util.find_spec("playwright") else "static"
    if importlib.util.find_spec("crawl4ai"):
        return "crawl4ai"
    if importlib.util.find_spec("playwright"):
        return "playwright"
    return "static"


async def run_job(job: dict, progress=None) -> dict:
    progress = progress or _emit_progress
    deadline = time.monotonic() + max(5.0, float(job.get("timeout_s") or 180))
    engine = select_engine(job)
    errors: list[str] = []
    pages: list[dict] = []
    try:
        if engine == "crawl4ai":
            pages = await _crawl_crawl4ai(job, deadline, progress)
        elif engine == "playwright":
            pages = await _crawl_playwright(job, deadline, progress)
        else:
            engine = "static"
            pages = await _crawl_static(job, deadline, progress)
    except Exception as exc:
        # A browser engine failing (missing binary, version skew) must not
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
    sys.exit(main())