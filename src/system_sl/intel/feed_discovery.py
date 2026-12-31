"""Turn a domain or URL into a validated RSS/Atom feed.

Used by the goal-driven source planner and by user/expert source suggestions.
Discovery never bypasses the existing safety rules: every request goes through
``is_public_url`` (SSRF guard), follows redirects only after re-checking the
target, caps response size, and a candidate only counts as a feed after it
parses into at least one valid article.
"""

from __future__ import annotations

import html
import re
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

from system_sl.intel.net_safety import is_public_url
from system_sl.intel.sources import NewsSource, parse_feed

USER_AGENT = "System-SL-DailyIntel/1.0 (+https://github.com/sproutcake23/System-SL)"
MAX_BYTES = 1_500_000
TIMEOUT = 8.0
MAX_REQUESTS = 8

COMMON_FEED_PATHS = ("/feed", "/rss", "/rss.xml", "/atom.xml", "/feed.xml", "/index.xml")

_LINK_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _attributes(tag: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for match in _ATTR_RE.finditer(tag):
        name = match.group(1).lower()
        value = match.group(2) if match.group(2) is not None else match.group(3)
        values[name] = html.unescape(value or "")
    return values


def _fetch(url: str, *, timeout: float = TIMEOUT) -> tuple[int, str, bytes]:
    """Fetch one URL without automatic redirects, capped at MAX_BYTES."""
    import requests

    response = requests.get(
        url,
        timeout=timeout,
        headers={"User-Agent": USER_AGENT},
        allow_redirects=False,
        stream=True,
    )
    try:
        status = int(response.status_code)
        content_type = str(response.headers.get("Content-Type") or "")
        if status in (301, 302, 303, 307, 308):
            return status, content_type, b""
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=32768):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_BYTES:
                break
        return status, content_type, b"".join(chunks)[:MAX_BYTES]
    finally:
        response.close()


def _safe_fetch(
    url: str,
    *,
    fetcher: Callable[[str], tuple[int, str, bytes]],
    guard: Callable[[str], bool],
) -> Optional[tuple[str, str, bytes]]:
    """Follow up to 4 redirects, checking the guard on every hop."""
    current = url
    for _ in range(5):
        if not guard(current):
            return None
        try:
            status, content_type, body = fetcher(current)
        except Exception:
            return None
        if status in (301, 302, 303, 307, 308):
            # The default fetcher reports the redirect location in headers,
            # but we do not have it here; callers using the real fetcher go
            # through ``_default_fetcher`` which embeds redirect handling.
            return None
        if status != 200 or not body:
            return None
        return current, content_type, body
    return None


class _RedirectFetcher:
    def __init__(self, *, timeout: float = TIMEOUT):
        self.timeout = timeout

    def __call__(self, url: str) -> tuple[str, str, bytes]:
        import requests

        response = requests.get(
            url,
            timeout=self.timeout,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=False,
            stream=True,
        )
        try:
            status = int(response.status_code)
            if status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location") or ""
                return status, location, b""
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_BYTES:
                    break
            return status, str(response.headers.get("Content-Type") or ""), b"".join(chunks)[:MAX_BYTES]
        finally:
            response.close()


def _get_with_redirects(
    url: str,
    *,
    fetcher: Callable[[str], tuple[str, str, bytes]],
    guard: Callable[[str], bool],
    redirect_location: bool,
) -> Optional[tuple[str, str, bytes]]:
    current = url
    for _ in range(5):
        if not guard(current):
            return None
        try:
            status, content_type, body = fetcher(current)
        except Exception:
            return None
        if status in (301, 302, 303, 307, 308):
            location = content_type if redirect_location else ""
            if not location:
                return None
            current = urljoin(current, location)
            continue
        if status != 200 or not body:
            return None
        return current, content_type, body
    return None


def _looks_like_feed(content_type: str, body: bytes) -> bool:
    head = body[:512].lower()
    if "xml" in content_type.lower() and (b"<rss" in head or b"<feed" in head):
        return True
    return b"<rss" in head or b"<feed" in head or b"<rdf:rdf" in head


def _find_alternate_links(page: str, base_url: str) -> list[str]:
    links: list[str] = []
    for match in _LINK_RE.finditer(page):
        attrs = _attributes(match.group(0))
        rel = attrs.get("rel", "").lower().split()
        kind = attrs.get("type", "").lower()
        href = attrs.get("href", "").strip()
        if not href:
            continue
        if "alternate" in rel and ("rss" in kind or "atom" in kind or "xml" in kind):
            absolute = urljoin(base_url, href)
            if absolute not in links:
                links.append(absolute)
    return links


def _page_title(page: str) -> str:
    match = _TITLE_RE.search(page)
    if not match:
        return ""
    return " ".join(html.unescape(match.group(1)).split())[:80]


def _validate_feed(url: str, payload: bytes) -> int:
    parts = urlsplit(url)
    source = NewsSource(
        id="discovered",
        name=parts.netloc or "Feed",
        url=url,
        homepage=f"{parts.scheme}://{parts.netloc}",
        category="General Technology",
        reliability=70,
    )
    try:
        articles = parse_feed(payload, source)
    except Exception:
        return 0
    return len(articles) if isinstance(articles, list) else 0


def normalize_query(query: str) -> Optional[str]:
    """Turn a user/LLM query into an http(s) URL, or None when not URL-like."""
    raw = str(query or "").strip()
    if not raw or " " in raw:
        return None
    if raw.startswith(("http://", "https://")):
        return raw
    if "." in raw and "/" not in raw:
        return f"https://{raw}"
    return None


def discover_feed(
    query: str,
    *,
    timeout: float = TIMEOUT,
    fetcher: Optional[Callable[[str], tuple[int, str, bytes]]] = None,
    guard: Callable[[str], bool] = is_public_url,
    _redirect_location: bool = False,
) -> Optional[dict]:
    """Resolve *query* (feed URL, domain or homepage) to a working feed.

    Returns ``{url, homepage, title, item_count, domain}`` or ``None``.
    ``fetcher`` and ``guard`` are injectable for tests.
    """
    raw = str(query or "").strip()
    if not raw:
        return None
    url = normalize_query(raw)
    if url is None:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    homepage = f"{parts.scheme}://{parts.netloc}"
    real_fetcher = fetcher or _RedirectFetcher(timeout=timeout)
    redirect_location = _redirect_location or fetcher is None

    attempted: set[str] = set()
    requests_made = 0
    candidates: list[str] = []

    # 1. If the query itself looks like a feed URL, try it before the page.
    path = parts.path.lower()
    if any(token in path for token in ("feed", "rss", "atom", ".xml")) or raw.endswith((".xml", ".rss")):
        candidates.append(url)
    candidates.append(url if url != homepage else homepage)

    final_homepage = homepage
    page_title = ""
    alternates: list[str] = []
    idx = 0
    while idx < len(candidates):
        candidate = candidates[idx]
        idx += 1
        if candidate in attempted or requests_made >= MAX_REQUESTS:
            continue
        attempted.add(candidate)
        requests_made += 1
        result = _get_with_redirects(
            candidate,
            fetcher=real_fetcher,
            guard=guard,
            redirect_location=redirect_location,
        )
        if result is None:
            continue
        final_url, content_type, body = result
        if _looks_like_feed(content_type, body):
            count = _validate_feed(final_url, body)
            if count > 0:
                final_parts = urlsplit(final_url)
                return {
                    "url": final_url,
                    "homepage": f"{final_parts.scheme}://{final_parts.netloc}",
                    "title": _page_title(body.decode("utf-8", errors="ignore")) or final_parts.netloc,
                    "item_count": count,
                    "domain": final_parts.netloc,
                }
            continue
        # HTML page: look for advertised feeds.
        page = body.decode("utf-8", errors="ignore")
        if not page_title:
            page_title = _page_title(page)
            final_homepage = f"{urlsplit(final_url).scheme}://{urlsplit(final_url).netloc}"
        found = _find_alternate_links(page, final_url)
        for link in found:
            if link not in attempted and link not in candidates:
                candidates.append(link)
        if not alternates:
            alternates = found

    # 2. Probe common feed paths on the homepage as a fallback.
    for common in COMMON_FEED_PATHS:
        candidate = homepage.rstrip("/") + common
        if candidate in attempted or requests_made >= MAX_REQUESTS:
            continue
        attempted.add(candidate)
        requests_made += 1
        result = _get_with_redirects(
            candidate,
            fetcher=real_fetcher,
            guard=guard,
            redirect_location=redirect_location,
        )
        if result is None:
            continue
        final_url, content_type, body = result
        if _looks_like_feed(content_type, body):
            count = _validate_feed(final_url, body)
            if count > 0:
                final_parts = urlsplit(final_url)
                return {
                    "url": final_url,
                    "homepage": f"{final_parts.scheme}://{final_parts.netloc}",
                    "title": _page_title(body.decode("utf-8", errors="ignore")) or page_title or final_parts.netloc,
                    "item_count": count,
                    "domain": final_parts.netloc,
                }
    return None
