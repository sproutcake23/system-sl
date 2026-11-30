"""Selective full-article extraction for Daily Intel.

Daily Intel does not download every page it collects. Extraction runs only for
articles that are being considered for a briefing and whose feed description is
too thin to summarize honestly. Results are cached so the same URL is not
fetched twice, and failures fall back to the RSS excerpt.

The extractor is deliberately lightweight: standard-library HTML parsing plus
``requests``. It removes navigation, footers, cookie banners, newsletter
prompts and similar boilerplate, and never attempts to bypass a paywall or an
access restriction.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from system_sl.intel.constants import (
    MAX_ROBOTS_BYTES,
    ROBOTS_ERROR_TTL_SECONDS,
    ROBOTS_TTL_SECONDS,
)
from system_sl.intel.net_safety import is_public_url, safe_redirect_target
from system_sl.intel.sources import (
    USER_AGENT,
    canonicalize_url,
    decode_body,
    read_limited,
)
from system_sl.intel.topics import strip_html

STATUS_FULL = "full"
STATUS_EXCERPT = "excerpt"
STATUS_FAILED = "failed"
STATUS_BLOCKED = "blocked"

MIN_USEFUL_DESCRIPTION_CHARS = 420
MIN_ARTICLE_CHARS = 350
MAX_RESPONSE_BYTES = 1_500_000
MAX_STORED_CHARS = 12_000
REQUEST_TIMEOUT = 8.0
MAX_REDIRECTS = 5

CACHE_TTL_HOURS = {
    STATUS_FULL: 14 * 24,
    STATUS_FAILED: 24,
    STATUS_BLOCKED: 7 * 24,
}

BLOCK_STATUSES = (401, 402, 403, 451)
BOILERPLATE_HINTS = (
    "cookie",
    "consent",
    "newsletter",
    "subscribe",
    "subscription",
    "advert",
    "sponsor",
    "promo",
    "share",
    "social",
    "comment",
    "related",
    "sidebar",
    "navbar",
    "breadcrumb",
    "paywall",
    "banner",
    "footer",
    "header",
    "signup",
    "sign-up",
    "modal",
    "popup",
)
BLOCK_TAGS = {"p", "h2", "h3", "h4", "blockquote", "pre", "li"}
SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "nav",
    "footer",
    "header",
    "aside",
    "form",
    "iframe",
    "svg",
    "button",
    "select",
    "option",
    "menu",
    "dialog",
    "template",
}
# HTML void elements have no end tag. They must never change the depth counter
# or push a skip marker, or everything after a <br>/<img> disappears.
VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
PAYWALL_MARKERS = (
    "subscribe to continue",
    "subscribers only",
    "subscriber-only",
    "sign in to read",
    "log in to continue",
    "this article is for",
    "already a subscriber",
    "create a free account to read",
    "paywall",
)
BOILERPLATE_TEXT = re.compile(
    r"^(advertisement|share this|follow us|sign up for|subscribe to our|"
    r"all rights reserved|cookie policy|privacy policy|terms of service)\b",
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")


def _normalize(text: object) -> str:
    return " ".join(str(text or "").split())


def _is_boilerplate(attrs) -> bool:
    for key, value in attrs or ():
        if key in ("class", "id", "role", "aria-label", "data-testid") and value:
            lowered = str(value).lower()
            if any(hint in lowered for hint in BOILERPLATE_HINTS):
                return True
    return False


class _ReadableParser(HTMLParser):
    """Collect readable paragraphs while skipping page furniture."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str]] = []
        self.text_parts: list[str] = []
        self._skip_stack: list[str] = []
        self._capture_tag: str | None = None
        self._capture_depth = 0
        self._capture_parts: list[str] = []
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in VOID_TAGS:
            # A void element never opens a scope. In particular, an
            # <img class="share-icon"> must not hide the article that follows.
            return
        self._depth += 1
        if self._skip_stack:
            if tag not in SKIP_TAGS:
                self._skip_stack.append(tag)
            return
        if tag in SKIP_TAGS or _is_boilerplate(attrs):
            self._skip_stack.append(tag)
            return
        if tag in BLOCK_TAGS and self._capture_tag is None:
            self._capture_tag = tag
            self._capture_depth = self._depth
            self._capture_parts = []

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in VOID_TAGS:
            return
        # A self-closing non-void tag opens and closes in place.
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in VOID_TAGS:
            # Malformed markup sometimes emits </br> or </img>; they must not
            # decrement a depth that was never incremented.
            return
        if self._skip_stack:
            if tag == self._skip_stack[-1]:
                self._skip_stack.pop()
            elif tag in self._skip_stack:
                while self._skip_stack and self._skip_stack[-1] != tag:
                    self._skip_stack.pop()
                if self._skip_stack:
                    self._skip_stack.pop()
            self._depth = max(0, self._depth - 1)
            return
        if self._capture_tag == tag and self._capture_depth == self._depth:
            text = _normalize(" ".join(self._capture_parts))
            if text:
                self.blocks.append((tag, text))
            self._capture_tag = None
            self._capture_parts = []
        self._depth = max(0, self._depth - 1)

    def handle_data(self, data):
        if not data:
            return
        if self._skip_stack:
            return
        if self._capture_tag is not None:
            self._capture_parts.append(data)
        self.text_parts.append(data)

    def close(self):
        super().close()
        if self._capture_tag is not None:
            text = _normalize(" ".join(self._capture_parts))
            if text:
                self.blocks.append((self._capture_tag, text))
            self._capture_tag = None


def extract_readable_text(payload: object, url: str = "") -> str:
    """Return the main readable text from an HTML document.

    Paragraph and heading blocks are preferred. If a page has no usable blocks
    (for example, a JavaScript-only page), the visible text is returned instead;
    callers treat a short or empty result as an extraction failure.
    """
    if isinstance(payload, bytes):
        text = decode_body(payload)
    elif isinstance(payload, str):
        text = payload
    else:
        return ""

    marker = url.lower()
    if marker.endswith((".pdf", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".mp4")):
        return ""

    parser = _ReadableParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:
        return ""

    blocks: list[str] = []
    previous = ""
    for _tag, block in parser.blocks:
        if len(block) < 40 or block == previous:
            continue
        if BOILERPLATE_TEXT.match(block):
            continue
        blocks.append(block)
        previous = block

    if blocks:
        extracted = "\n\n".join(blocks)
    else:
        extracted = _normalize(" ".join(parser.text_parts))

    extracted = _collapse_repeated_lines(extracted)
    return extracted[:MAX_STORED_CHARS].strip()


def _collapse_repeated_lines(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    seen: set[str] = set()
    unique: list[str] = []
    for line in lines:
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(line)
    if len(unique) > 1:
        return "\n\n".join(unique)
    return " ".join(unique)


def needs_extraction(article: dict, *, min_chars: int = MIN_USEFUL_DESCRIPTION_CHARS) -> bool:
    """Whether the feed description is too thin to summarize honestly."""
    description = strip_html(article.get("description"))
    if not description:
        return True
    if len(description) < min_chars:
        return True
    lowered = description.lower()
    return "read more" in lowered or "continue reading" in lowered


def _parse_time(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class RobotsPolicy:
    """Best-effort robots.txt gate, cached per host with a bounded lifetime.

    RFC 9309 treats a 5xx robots response as a full disallow and a 4xx as
    "no restrictions". Network failures are allowed but cached only briefly, so
    one transient outage cannot decide the policy for the whole session.
    """

    def __init__(
        self,
        *,
        session=None,
        timeout: float = 4.0,
        url_guard=None,
        clock=None,
    ) -> None:
        self.session = session
        self.timeout = timeout
        self.url_guard = url_guard or is_public_url
        self._clock = clock or time.monotonic
        # host -> (expires_at, rules). ``None`` rules mean "allow everything".
        self._cache: dict[str, tuple[float, RobotFileParser | None]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _disallow_all() -> RobotFileParser:
        parser = RobotFileParser()
        parser.parse(["User-agent: *", "Disallow: /"])
        return parser

    def allowed(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.netloc:
                return False
            host = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        except ValueError:
            return False

        if not self.url_guard(url):
            return False

        now = self._clock()
        with self._lock:
            cached = self._cache.get(host)
            if cached is not None and cached[0] > now:
                rules = cached[1]
                return True if rules is None else rules.can_fetch(USER_AGENT, url)

        rules: RobotFileParser | None = None
        ttl = ROBOTS_TTL_SECONDS
        try:
            import requests

            getter = self.session.get if self.session is not None else requests.get
            current = host + "/robots.txt"
            response = None
            try:
                for _hop in range(MAX_REDIRECTS + 1):
                    if not self.url_guard(current):
                        rules = self._disallow_all()
                        break
                    response = getter(
                        current,
                        timeout=(min(self.timeout, 3.0), self.timeout),
                        headers={"User-Agent": USER_AGENT},
                        allow_redirects=False,
                        stream=True,
                    )
                    target = safe_redirect_target(response)
                    if not target:
                        break
                    close = getattr(response, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
                    response = None
                    current = urljoin(current, target)
                else:
                    rules = self._disallow_all()

                if response is not None:
                    status = int(getattr(response, "status_code", 200) or 200)
                    if status >= 500:
                        rules = self._disallow_all()
                    elif status >= 400:
                        rules = None
                    elif status < 400:
                        deadline = time.monotonic() + max(1.0, float(self.timeout))
                        body, _error = read_limited(
                            response, MAX_ROBOTS_BYTES, deadline=deadline
                        )
                        if body is not None:
                            parser = RobotFileParser()
                            parser.parse(decode_body(body).splitlines())
                            rules = parser
            finally:
                if response is not None:
                    close = getattr(response, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
        except Exception:
            # A transient publisher/network problem is allowed, but only for a
            # short while so the policy can recover.
            rules = None
            ttl = ROBOTS_ERROR_TTL_SECONDS

        with self._lock:
            self._cache[host] = (self._clock() + ttl, rules)
        return True if rules is None else rules.can_fetch(USER_AGENT, url)


class ContentExtractor:
    """Fetches, extracts and caches article text."""

    def __init__(
        self,
        store,
        *,
        session=None,
        timeout: float = REQUEST_TIMEOUT,
        max_bytes: int = MAX_RESPONSE_BYTES,
        robots: RobotsPolicy | None = None,
        url_guard=None,
        clock=None,
    ) -> None:
        self.store = store
        self.session = session
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.url_guard = url_guard or is_public_url
        self.robots = (
            robots
            if robots is not None
            else RobotsPolicy(session=session, url_guard=self.url_guard)
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    # ------------------------------------------------------------------
    # Cache
    # ------------------------------------------------------------------

    def cached(self, article_id: str) -> Optional[dict]:
        if not article_id:
            return None
        entry = self.store.get_content(article_id)
        if not isinstance(entry, dict):
            return None
        status = entry.get("status")
        if status not in (STATUS_FULL, STATUS_EXCERPT, STATUS_FAILED, STATUS_BLOCKED):
            return None
        if status == STATUS_FULL and not entry.get("text"):
            return None
        fetched = _parse_time(entry.get("fetched_at"))
        ttl = CACHE_TTL_HOURS.get(status)
        if fetched is None or ttl is None:
            return None
        if self.now() - fetched > timedelta(hours=ttl):
            return None
        return entry

    def clear(self) -> None:
        self.store.clear_content()

    # ------------------------------------------------------------------
    # Decisions
    # ------------------------------------------------------------------

    def should_fetch(self, article: dict, *, source=None) -> bool:
        if source is not None and not getattr(source, "extract", True):
            return False
        url = article.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return False
        return needs_extraction(article)

    def status_for(self, article: dict) -> dict:
        """Return the known status without doing network work."""
        cached = self.cached(str(article.get("id") or ""))
        if cached:
            return cached
        if strip_html(article.get("description")):
            return {"status": STATUS_EXCERPT, "reason": "feed excerpt only"}
        return {"status": STATUS_FAILED, "reason": "no feed description"}

    # ------------------------------------------------------------------
    # Fetching
    # ------------------------------------------------------------------

    def fetch(self, article: dict, *, source=None) -> dict:
        """Fetch and cache one article. Never raises."""
        article_id = str(article.get("id") or "")
        url = article.get("url")
        if not article_id or not isinstance(url, str):
            return self._store(article_id, {"status": STATUS_FAILED, "reason": "missing article URL"})
        if source is not None and not getattr(source, "extract", True):
            return {
                "status": STATUS_EXCERPT,
                "reason": "full-text extraction is disabled for this source",
                "url": url,
            }

        with self._lock:
            existing = self.cached(article_id)
        if existing is not None:
            return existing

        # The URL comes from an untrusted feed. Never fetch a private address
        # or the cloud metadata endpoint, and never let a public page redirect
        # into one.
        if not self.url_guard(url):
            return self._store(
                article_id,
                {
                    "status": STATUS_BLOCKED,
                    "reason": "URL is not a public address",
                    "url": url,
                    "http_status": None,
                },
            )

        started = self.now()
        deadline = time.monotonic() + max(1.0, float(self.timeout))
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.5",
        }
        try:
            import requests

            getter = self.session.get if self.session is not None else requests.get
            current = url
            response = None
            for _hop in range(MAX_REDIRECTS + 1):
                if not self.url_guard(current):
                    return self._store(
                        article_id,
                        {
                            "status": STATUS_BLOCKED,
                            "reason": "redirected to a non-public address",
                            "url": current,
                            "http_status": None,
                            "fetched_at": started.isoformat(),
                        },
                    )
                if not self.robots.allowed(current):
                    return self._store(
                        article_id,
                        {
                            "status": STATUS_BLOCKED,
                            "reason": "robots.txt disallows this page",
                            "url": current,
                            "http_status": None,
                            "fetched_at": started.isoformat(),
                        },
                    )
                response = getter(
                    current,
                    timeout=(min(float(self.timeout), 5.0), float(self.timeout)),
                    headers=headers,
                    allow_redirects=False,
                    stream=True,
                )
                target = safe_redirect_target(response)
                if not target:
                    break
                close = getattr(response, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
                response = None
                current = urljoin(current, target)
            else:
                return self._store(
                    article_id,
                    {
                        "status": STATUS_FAILED,
                        "reason": "too many redirects",
                        "url": url,
                        "http_status": None,
                        "fetched_at": started.isoformat(),
                    },
                )
        except Exception as exc:  # noqa: BLE001 - extraction failures are normal
            return self._store(
                article_id,
                {
                    "status": STATUS_FAILED,
                    "reason": f"{type(exc).__name__}: {exc}"[:300],
                    "url": url,
                    "fetched_at": started.isoformat(),
                },
            )

        try:
            status = int(getattr(response, "status_code", 200) or 200)
        except (TypeError, ValueError):
            status = 0

        response_headers = {}
        try:
            if status in BLOCK_STATUSES:
                return self._store(
                    article_id,
                    {
                        "status": STATUS_BLOCKED,
                        "reason": f"publisher access restriction (HTTP {status})",
                        "url": url,
                        "http_status": status,
                        "fetched_at": started.isoformat(),
                    },
                )
            if status == 429:
                return self._store(
                    article_id,
                    {
                        "status": STATUS_FAILED,
                        "reason": "HTTP 429 (rate limited)",
                        "url": url,
                        "http_status": status,
                        "fetched_at": started.isoformat(),
                    },
                )
            if status >= 400:
                return self._store(
                    article_id,
                    {
                        "status": STATUS_FAILED,
                        "reason": f"HTTP {status}",
                        "url": url,
                        "http_status": status,
                        "fetched_at": started.isoformat(),
                    },
                )

            response_headers = getattr(response, "headers", None) or {}
            content_type = str(
                response_headers.get("Content-Type")
                or response_headers.get("content-type")
                or ""
            ).lower()
            if content_type and "html" not in content_type and "text/" not in content_type:
                return self._store(
                    article_id,
                    {
                        "status": STATUS_FAILED,
                        "reason": f"unsupported content type: {content_type[:80]}",
                        "url": url,
                        "http_status": status,
                        "fetched_at": started.isoformat(),
                    },
                )

            payload, error = read_limited(
                response, self.max_bytes, deadline=deadline
            )
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

        if payload is None:
            return self._store(
                article_id,
                {
                    "status": STATUS_FAILED,
                    "reason": error or "could not read the page",
                    "url": url,
                    "http_status": status,
                    "fetched_at": started.isoformat(),
                },
            )

        raw_text = decode_body(payload, response_headers)
        extracted = extract_readable_text(raw_text, url)
        # Check the extracted body only. Nav and footer links say "subscribe"
        # on almost every page, so scanning the raw HTML hid real articles.
        lowered = extracted.lower()
        paywall = any(marker in lowered for marker in PAYWALL_MARKERS)

        if extracted and paywall and len(extracted) < 900:
            return self._store(
                article_id,
                {
                    "status": STATUS_BLOCKED,
                    "reason": "publisher access restriction",
                    "url": url,
                    "http_status": status,
                    "fetched_at": started.isoformat(),
                },
            )
        if len(extracted) < MIN_ARTICLE_CHARS:
            return self._store(
                article_id,
                {
                    "status": STATUS_FAILED,
                    "reason": "could not extract readable article text",
                    "url": url,
                    "http_status": status,
                    "fetched_at": started.isoformat(),
                },
            )

        entry = {
            "status": STATUS_FULL,
            "text": extracted,
            "chars": len(extracted),
            "url": canonicalize_url(url),
            "http_status": status,
            "reason": "",
            "fetched_at": started.isoformat(),
        }
        return self._store(article_id, entry)

    def _store(self, article_id: str, entry: dict) -> dict:
        entry = {**entry, "fetched_at": entry.get("fetched_at") or self.now().isoformat()}
        if article_id:
            with self._lock:
                self.store.save_content(article_id, entry)
        return entry
