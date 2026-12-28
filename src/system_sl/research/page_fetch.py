"""One guarded, robots-polite page fetch plus readable-text extraction.

Reuses the Daily Intel safety machinery (``intel.net_safety`` SSRF guard,
``intel.extraction`` readability parser and robots policy, and the bounded
stream reader in ``intel.sources``) instead of growing a second fetcher.
This module is the static tier of web access: no browser, no JavaScript.
Pages that only render in a browser yield little or no text here, which the
caller reports honestly rather than disguising as an empty page.

``fetch_page`` never raises. Every failure is a ``FetchedPage`` with
``error`` set, mirroring the intel extractor's outcome style.
"""

from __future__ import annotations

import html
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin

from system_sl.intel.extraction import RobotsPolicy, extract_readable_text
from system_sl.intel.net_safety import is_public_url, safe_redirect_target
from system_sl.intel.sources import canonicalize_url, decode_body, read_limited

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 1_500_000
MAX_REDIRECTS = 5
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_LINKS = 50

_HREF_RE = re.compile(r"""<a\b[^>]*\bhref\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
# One process-wide robots cache: hosts recur across a research crawl and
# re-reading robots.txt per page would hammer the same file.
_DEFAULT_ROBOTS = RobotsPolicy(url_guard=lambda url: _bounded_guard(is_public_url, url))


def _bounded_guard(guard, url: str, timeout: float = 10.0) -> bool:
    """Run a URL guard with a hard time bound; a stuck DNS lookup is a block.

    ``socket.getaddrinfo`` has no timeout parameter, and a degraded
    resolver can hang it for minutes — long past every fetch deadline
    built on top of it. The lookup runs on a daemon thread: on timeout we
    treat the URL as blocked and move on (the orphaned thread finishes or
    dies with the process; a handful of stuck threads per crawl is the
    accepted cost).
    """
    result: dict[str, bool] = {}

    def run() -> None:
        try:
            result["ok"] = bool(guard(url))
        except Exception:
            result["ok"] = False

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        logger.warning("URL guard timed out after %.0fs for %r", timeout, url)
        return False
    return result.get("ok", False)


def is_public_url_bounded(url: str, timeout: float = 10.0) -> bool:
    """``is_public_url`` with the DNS lookup time-bounded (see _bounded_guard)."""
    return _bounded_guard(is_public_url, url, timeout=timeout)


@dataclass
class FetchedPage:
    url: str
    final_url: str = ""
    title: str = ""
    text: str = ""
    links: tuple[str, ...] = field(default_factory=tuple)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


def _page_title(raw_text: str) -> str:
    match = _TITLE_RE.search(raw_text or "")
    if not match:
        return ""
    title = html.unescape(_TAG_RE.sub(" ", match.group(1)))
    return " ".join(title.split())[:200]


def extract_links(raw_text: str, base_url: str, max_links: int = DEFAULT_MAX_LINKS) -> tuple[str, ...]:
    """Outbound links as absolute, canonical, de-duplicated URLs."""
    if max_links <= 0:
        return ()
    links: list[str] = []
    seen: set[str] = set()
    for href in _HREF_RE.findall(raw_text or ""):
        href = html.unescape(href.strip())
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        absolute = urljoin(base_url, href)
        canonical = canonicalize_url(absolute)
        if not canonical.startswith(("http://", "https://")) or canonical in seen:
            continue
        seen.add(canonical)
        links.append(canonical)
        if len(links) >= max_links:
            break
    return tuple(links)


def fetch_page(
    url: str,
    *,
    session=None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RESPONSE_BYTES,
    url_guard=is_public_url,
    robots: RobotsPolicy | None = None,
    max_links: int = DEFAULT_MAX_LINKS,
) -> FetchedPage:
    """Fetch one public http(s) page and extract its readable text.

    Redirects are followed manually so every hop is re-checked against the
    SSRF guard and robots policy — a public URL must not bounce the fetch
    into a private address. Never raises.
    """
    url = " ".join(str(url or "").split())
    page = FetchedPage(url=url)
    if not url:
        page.error = "empty URL"
        return page
    if not _bounded_guard(url_guard, url):
        page.error = "URL is not a public address (or DNS lookup timed out)"
        return page

    if robots is not None:
        policy = robots
    elif session is not None or url_guard is not is_public_url:
        # A custom guard/session must also cover the robots.txt fetch; the
        # process-wide cached policy would use the default guard and the real
        # requests module instead.
        guard = url_guard
        policy = RobotsPolicy(
            session=session,
            url_guard=lambda target, guard=guard: _bounded_guard(guard, target),
        )
    else:
        policy = _DEFAULT_ROBOTS
    deadline = time.monotonic() + max(1.0, float(timeout))
    headers = {
        "User-Agent": "System-SL-Research/1.0",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.5",
    }
    try:
        import requests

        getter = session.get if session is not None else requests.get
        current = url
        response = None
        for _hop in range(MAX_REDIRECTS + 1):
            if not _bounded_guard(url_guard, current):
                page.error = "redirected to a non-public address"
                page.final_url = current
                return page
            if not policy.allowed(current):
                page.error = "robots.txt disallows this page"
                page.final_url = current
                return page
            response = getter(
                current,
                timeout=(min(float(timeout), 5.0), float(timeout)),
                headers=headers,
                allow_redirects=False,
                stream=True,
            )
            target = safe_redirect_target(response)
            if not target:
                break
            close = getattr(response, "close", None)
            if callable(close):
                close()
            response = None
            current = urljoin(current, target)
        else:
            page.error = "too many redirects"
            return page
    except Exception as exc:  # network, DNS, TLS: reported, never raised
        page.error = f"{type(exc).__name__}: {exc}"[:300]
        logger.warning("page fetch failed for %r: %s", url, page.error)
        return page

    try:
        status = int(getattr(response, "status_code", 200) or 200)
    except (TypeError, ValueError):
        status = 0
    response_headers = {}
    try:
        if status >= 400:
            page.error = f"HTTP {status}"
            page.final_url = current
            return page
        response_headers = getattr(response, "headers", None) or {}
        content_type = str(
            response_headers.get("Content-Type")
            or response_headers.get("content-type")
            or ""
        ).lower()
        if content_type and "html" not in content_type and "text/" not in content_type:
            page.error = f"unsupported content type: {content_type[:80]}"
            page.final_url = current
            return page
        payload, error = read_limited(response, max_bytes, deadline=deadline)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    if payload is None:
        page.error = error or "could not read the page"
        page.final_url = current
        return page

    raw_text = decode_body(payload, response_headers)
    page.final_url = current
    page.title = _page_title(raw_text)
    page.text = extract_readable_text(raw_text, current)
    page.links = extract_links(raw_text, current, max_links=max_links)
    return page