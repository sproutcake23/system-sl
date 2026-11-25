"""RSS/Atom collection for Daily Intel.

The parser is intentionally small and dependency-free: it uses the standard
library's ElementTree plus ``requests`` (already a project dependency). Each
source is isolated, so a malformed or unavailable feed cannot break the rest.
"""

from __future__ import annotations

import hashlib
import html
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from defusedxml import ElementTree

from system_sl.intel.constants import MAX_FEED_BYTES
from system_sl.intel.topics import classify, strip_html, tokenize

USER_AGENT = "System-SL-DailyIntel/1.0 (+https://github.com/sproutcake23/System-SL)"
MAX_ARTICLES_PER_FEED = 30
MAX_DESCRIPTION_CHARS = 2000

# Strip an exact list of tracking parameters, plus the utm_ prefix. Prefix
# matching on short names like "ref" or "source" collapsed distinct articles
# (``?refid=1`` and ``?refid=2``) into one URL and dropped one as a duplicate.
TRACKING_PARAMS = frozenset(
    {
        "ref",
        "referrer",
        "source",
        "campaign",
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "mkt_tok",
        "s_cid",
        "cmpid",
        "ncid",
        "_hsenc",
        "_hsmi",
        "oly_anon_id",
        "oly_enc_id",
        "rb_clickid",
    }
)
TRACKING_PARAM_PREFIXES = ("utm_",)
SOURCE_TYPES = ("rss", "atom", "api")


@dataclass(frozen=True)
class NewsSource:
    """A feed the player can enable or disable.

    ``reliability`` is publisher credibility (a stable classification), not a
    measure of whether the feed answered recently. Technical availability lives
    in :mod:`system_sl.intel.health` so the two never get confused.
    """

    id: str
    name: str
    url: str
    homepage: str
    category: str
    reliability: int
    enabled: bool = True
    official: bool = False
    source_type: str = "rss"
    interval_minutes: int | None = None
    extract: bool = True

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "url": self.url,
            "homepage": self.homepage,
            "category": self.category,
            "reliability": self.reliability,
            "enabled": self.enabled,
            "official": self.official,
            "type": self.source_type,
            "interval_minutes": self.interval_minutes,
            "extract": self.extract,
        }


@dataclass
class SourceFetchOutcome:
    """The result of one conditional request to one source."""

    source_id: str
    source_name: str
    status: str  # "ok" | "not_modified" | "failed" | "rate_limited"
    articles: list[dict] = field(default_factory=list)
    http_status: int | None = None
    error: str = ""
    etag: str | None = None
    last_modified: str | None = None
    response_ms: float = 0.0
    retry_after_seconds: float | None = None
    cache_max_age_seconds: float | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "not_modified")


# Reliability is a quality signal, not a claim of objectivity. Official
# company/research feeds rank highest; established publications follow.
DEFAULT_SOURCES: tuple[NewsSource, ...] = (
    NewsSource("openai", "OpenAI Blog", "https://openai.com/news/rss.xml", "https://openai.com/news", "AI & Machine Learning", 96, official=True),
    NewsSource("deepmind", "Google DeepMind", "https://deepmind.google/blog/rss.xml", "https://deepmind.google/blog", "AI & Machine Learning", 96, official=True),
    NewsSource("google-research", "Google Research", "https://research.google/blog/rss/", "https://research.google/blog", "AI & Machine Learning", 94, official=True),
    NewsSource("nvidia", "NVIDIA Blog", "https://blogs.nvidia.com/feed/", "https://blogs.nvidia.com", "Hardware & Chips", 92, official=True),
    NewsSource("github", "GitHub Blog", "https://github.blog/feed/", "https://github.blog", "Software & Developer Tools", 92, official=True),
    NewsSource("arxiv-ai", "arXiv cs.AI", "https://rss.arxiv.org/rss/cs.AI", "https://arxiv.org/list/cs.AI/recent", "AI & Machine Learning", 90, official=True),
    NewsSource("nature", "Nature", "https://www.nature.com/nature.rss", "https://www.nature.com", "Science & Research", 94, official=True),
    NewsSource("ieee-spectrum", "IEEE Spectrum", "https://spectrum.ieee.org/feeds/feed.rss", "https://spectrum.ieee.org", "Science & Research", 90),
    NewsSource("ars-technica", "Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", "https://arstechnica.com", "General Technology", 86),
    NewsSource("mit-tech-review", "MIT Technology Review", "https://www.technologyreview.com/feed/", "https://www.technologyreview.com", "General Technology", 88),
    NewsSource("the-verge", "The Verge", "https://www.theverge.com/rss/index.xml", "https://www.theverge.com", "Consumer Tech", 82),
    NewsSource("techcrunch", "TechCrunch", "https://techcrunch.com/feed/", "https://techcrunch.com", "Business & Industry", 80),
    NewsSource("krebs", "Krebs on Security", "https://krebsonsecurity.com/feed/", "https://krebsonsecurity.com", "Cybersecurity", 90),
    NewsSource("hn", "Hacker News", "https://hnrss.org/frontpage", "https://news.ycombinator.com", "Software & Developer Tools", 72),
)

SOURCES_BY_ID: dict[str, NewsSource] = {source.id: source for source in DEFAULT_SOURCES}


@dataclass
class FetchResult:
    """Outcome of one collection pass."""

    articles: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    attempted: int = 0
    succeeded: int = 0
    not_modified: int = 0
    outcomes: list[SourceFetchOutcome] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return max(0, self.attempted - self.succeeded)


def canonicalize_url(url: object, base: str = "") -> str:
    """Normalize a URL so tracking variants deduplicate to one article."""
    if not isinstance(url, str):
        return ""
    value = html.unescape(url.strip())
    if not value:
        return ""
    if base:
        value = urljoin(base, value)

    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""

    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    path = re.sub(r"/+", "/", parts.path or "/")
    if path != "/":
        path = path.rstrip("/")

    kept = []
    for key, val in parse_qsl(parts.query, keep_blank_values=False):
        lowered = key.lower()
        if lowered in TRACKING_PARAMS or any(
            lowered.startswith(prefix) for prefix in TRACKING_PARAM_PREFIXES
        ):
            continue
        kept.append((key, val))
    query = urlencode(sorted(kept))
    return urlunsplit((parts.scheme.lower(), host, path, query, ""))


def article_id(url: object) -> str:
    canonical = canonicalize_url(url)
    if not canonical:
        return ""
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:16]


def _header_value(headers: object, name: str) -> str:
    if not headers:
        return ""
    try:
        value = headers.get(name)
    except Exception:
        return ""
    return str(value) if value is not None else ""


def _charset_from_headers(headers: object) -> str:
    content_type = _header_value(headers, "Content-Type") or _header_value(
        headers, "content-type"
    )
    match = re.search(r"charset\s*=\s*[\"']?([\w.:-]+)", content_type, re.IGNORECASE)
    return match.group(1) if match else ""


def _charset_from_meta(payload: bytes) -> str:
    head = payload[:4096]
    match = re.search(
        rb"<meta[^>]+charset\s*=\s*[\"']?([\w.:-]+)", head, re.IGNORECASE
    )
    if match:
        return match.group(1).decode("ascii", errors="ignore")
    match = re.search(
        rb"content\s*=\s*[\"'][^\"']*charset\s*=\s*([\w.:-]+)",
        head,
        re.IGNORECASE,
    )
    if match:
        return match.group(1).decode("ascii", errors="ignore")
    return ""


def decode_body(
    payload: bytes,
    headers: object = None,
    apparent_encoding: str | None = None,
) -> str:
    """Decode an HTTP body using its declared charset instead of assuming UTF-8."""
    if not isinstance(payload, (bytes, bytearray)):
        return str(payload or "")
    data = bytes(payload)
    candidates = [
        _charset_from_headers(headers),
        _charset_from_meta(data),
        apparent_encoding or "",
        "utf-8",
    ]
    for candidate in candidates:
        charset = (candidate or "").strip().strip("\"'")
        if not charset:
            continue
        try:
            return data.decode(charset, errors="replace")
        except (LookupError, TypeError, ValueError):
            continue
    return data.decode("utf-8", errors="replace")


def read_limited(
    response: object,
    limit: int = MAX_FEED_BYTES,
    *,
    deadline: float | None = None,
) -> tuple[Optional[bytes], str]:
    """Read a streaming response with a hard size and wall-clock limit."""
    headers = getattr(response, "headers", None) or {}
    try:
        declared = _header_value(headers, "Content-Length") or _header_value(
            headers, "content-length"
        )
        if declared is not None and int(declared) > limit:
            return None, "response too large"
    except (TypeError, ValueError):
        pass

    chunks: list[bytes] = []
    total = 0
    iterator = getattr(response, "iter_content", None)
    if callable(iterator):
        try:
            for chunk in iterator(64 * 1024):
                if deadline is not None and time.monotonic() > deadline:
                    return None, "response timed out"
                if not chunk:
                    continue
                total += len(chunk)
                if total > limit:
                    return None, "response too large"
                chunks.append(chunk)
            return b"".join(chunks), ""
        except Exception as exc:  # noqa: BLE001 - read failures become a status
            return None, f"read failed: {type(exc).__name__}"

    content = getattr(response, "content", None)
    if content is None:
        content = getattr(response, "text", "")
    if isinstance(content, str):
        content = content.encode("utf-8", errors="replace")
    if not isinstance(content, (bytes, bytearray)):
        return None, "empty response"
    if len(content) > limit:
        return None, "response too large"
    return bytes(content), ""


def _local(tag: object) -> str:
    value = str(tag)
    return value.rsplit("}", 1)[-1].split(":")[-1].lower()


def _first_text(element: ElementTree.Element, names: Iterable[str]) -> str:
    wanted = {name.lower() for name in names}
    for child in element.iter():
        if child is element:
            continue
        if _local(child.tag) in wanted:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _link_for(element: ElementTree.Element, base: str) -> str:
    # RSS: <link>https://…</link>, RDF: rdf:about, Atom: <link href="…">
    for child in element.iter():
        if _local(child.tag) != "link":
            continue
        href = child.attrib.get("href")
        rel = child.attrib.get("rel", "alternate").lower()
        if href and rel in ("alternate", ""):
            return canonicalize_url(href, base)
        text = "".join(child.itertext()).strip()
        if text:
            return canonicalize_url(text, base)

    about = element.attrib.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about")
    if about:
        return canonicalize_url(about, base)

    guid = _first_text(element, ("guid", "id"))
    return canonicalize_url(guid, base)


def parse_published(value: object) -> Optional[str]:
    """Parse common RSS/Atom date formats into an ISO UTC string."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    # RFC 822 / RFC 2822 (RSS pubDate).
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(raw)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        pass

    # ISO 8601 (Atom, arXiv).
    candidate = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError:
        pass

    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d %b %Y %H:%M:%S"):
        try:
            parsed = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return parsed.isoformat()
        except ValueError:
            continue
    return None


def validate_article(raw: dict, source: NewsSource, *, now: Optional[datetime] = None) -> Optional[dict]:
    """Validate and normalize one article. Returns ``None`` when unusable."""
    if not isinstance(raw, dict):
        return None

    title = strip_html(raw.get("title"))
    url = canonicalize_url(raw.get("url"), source.homepage)
    if len(title) < 3 or len(title) > 300 or not url:
        return None

    description = strip_html(raw.get("description"))
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[:MAX_DESCRIPTION_CHARS].rsplit(" ", 1)[0].rstrip() + "…"

    published = raw.get("published_at")
    if published and not isinstance(published, str):
        published = None
    if isinstance(published, str):
        published = parse_published(published) or None

    category = raw.get("category")
    if not isinstance(category, str) or not category.strip():
        category, _ = classify(f"{title} {description}")
    else:
        category = category.strip()[:80]

    fetched = now or datetime.now(timezone.utc)
    return {
        "id": article_id(url),
        "title": title,
        "url": url,
        "description": description,
        "source_id": source.id,
        "source_name": source.name,
        "category": category,
        "reliability": int(source.reliability),
        "published_at": published,
        "fetched_at": fetched.astimezone(timezone.utc).isoformat(),
    }


def _items(root: ElementTree.Element) -> list[ElementTree.Element]:
    tag = _local(root.tag)
    if tag == "feed":  # Atom
        return [child for child in root.iter() if _local(child.tag) == "entry"]
    return [child for child in root.iter() if _local(child.tag) == "item"]


def parse_feed(payload: object, source: NewsSource, *, now: Optional[datetime] = None) -> list[dict]:
    """Parse an RSS 2.0, RSS 1.0 (RDF) or Atom feed payload."""
    if isinstance(payload, bytes):
        text = decode_body(payload)
    elif isinstance(payload, str):
        text = payload
    else:
        return []

    text = text.lstrip("\ufeff").strip()
    if not text:
        return []

    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        # A few feeds prepend junk or contain stray control characters.
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        try:
            root = ElementTree.fromstring(cleaned)
        except ElementTree.ParseError:
            return []

    articles: list[dict] = []
    for item in _items(root)[:MAX_ARTICLES_PER_FEED]:
        raw = {
            "title": _first_text(item, ("title",)),
            "url": _link_for(item, source.homepage),
            "description": _first_text(item, ("description", "summary", "content", "encoded", "subtitle")),
            "published_at": _first_text(item, ("pubdate", "published", "updated", "date", "created")),
        }
        article = validate_article(raw, source, now=now)
        if article:
            articles.append(article)
    return articles


def _header(response: object, name: str) -> str:
    headers = getattr(response, "headers", None)
    if not headers:
        return ""
    try:
        value = headers.get(name)
    except Exception:
        return ""
    return str(value) if value is not None else ""


def parse_retry_after(value: object) -> float | None:
    """Translate a Retry-After header (seconds or HTTP date) into seconds."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(raw)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        delta = (parsed - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def parse_cache_max_age(value: object) -> float | None:
    """Read a Cache-Control max-age value, if the response supplies one."""
    if value is None:
        return None
    raw = str(value).lower()
    if "no-store" in raw or "no-cache" in raw:
        return 0.0
    match = re.search(r"(?:s-maxage|max-age)\s*=\s*(\d+)", raw)
    if not match:
        return None
    try:
        seconds = float(match.group(1))
    except ValueError:
        return None
    return max(0.0, min(seconds, 24 * 60 * 60))


def fetch_source(
    source: NewsSource,
    *,
    timeout: float = 10.0,
    session=None,
    etag: str | None = None,
    last_modified: str | None = None,
) -> SourceFetchOutcome:
    """Conditionally fetch and parse one source.

    Transport errors, rate limits and malformed feeds are returned as an
    outcome instead of raising, so one source can never stop the others.
    """
    if source.source_type not in ("rss", "atom", "feed"):
        return SourceFetchOutcome(
            source.id,
            source.name,
            "failed",
            error=f"{source.source_type} sources are not supported yet",
        )

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    started = time.monotonic()
    deadline = started + max(1.0, float(timeout))
    response = None
    try:
        import requests

        getter = session.get if session is not None else requests.get
        response = getter(
            source.url,
            timeout=(min(float(timeout), 5.0), float(timeout)),
            headers=headers,
            stream=True,
        )
    except Exception as exc:  # noqa: BLE001 - a failed feed is a normal state
        return SourceFetchOutcome(
            source.id,
            source.name,
            "failed",
            error=f"{type(exc).__name__}: {exc}",
            response_ms=(time.monotonic() - started) * 1000.0,
        )

    try:
        elapsed = (time.monotonic() - started) * 1000.0
        try:
            status = int(getattr(response, "status_code", 200) or 200)
        except (TypeError, ValueError):
            status = 0

        if status == 304:
            return SourceFetchOutcome(
                source.id,
                source.name,
                "not_modified",
                http_status=304,
                etag=_header(response, "ETag") or etag,
                last_modified=_header(response, "Last-Modified") or last_modified,
                response_ms=elapsed,
                cache_max_age_seconds=parse_cache_max_age(_header(response, "Cache-Control")),
            )

        retry_after = parse_retry_after(_header(response, "Retry-After"))
        if status == 429:
            return SourceFetchOutcome(
                source.id,
                source.name,
                "rate_limited",
                http_status=status,
                error="HTTP 429 (rate limited)",
                etag=etag,
                last_modified=last_modified,
                response_ms=elapsed,
                retry_after_seconds=retry_after,
            )
        if status in (401, 402, 403, 451):
            return SourceFetchOutcome(
                source.id,
                source.name,
                "failed",
                http_status=status,
                error=f"access restricted (HTTP {status})",
                etag=etag,
                last_modified=last_modified,
                response_ms=elapsed,
            )
        if status >= 400:
            return SourceFetchOutcome(
                source.id,
                source.name,
                "failed",
                http_status=status,
                error=f"HTTP {status}",
                etag=etag,
                last_modified=last_modified,
                response_ms=elapsed,
                retry_after_seconds=retry_after,
            )

        payload, error = read_limited(response, MAX_FEED_BYTES, deadline=deadline)
        elapsed = (time.monotonic() - started) * 1000.0
        if payload is None:
            return SourceFetchOutcome(
                source.id,
                source.name,
                "failed",
                http_status=status,
                error=f"feed response {error or 'could not be read'}",
                etag=etag,
                last_modified=last_modified,
                response_ms=elapsed,
            )

        articles = parse_feed(payload, source)
        if not articles:
            return SourceFetchOutcome(
                source.id,
                source.name,
                "failed",
                http_status=status,
                error="feed contained no usable articles",
                etag=etag,
                last_modified=last_modified,
                response_ms=elapsed,
            )
        return SourceFetchOutcome(
            source.id,
            source.name,
            "ok",
            articles=articles,
            http_status=status,
            etag=_header(response, "ETag") or etag,
            last_modified=_header(response, "Last-Modified") or last_modified,
            response_ms=elapsed,
            cache_max_age_seconds=parse_cache_max_age(_header(response, "Cache-Control")),
        )
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def fetch_all(
    sources: Iterable[NewsSource],
    *,
    timeout: float = 8.0,
    session=None,
    now: Optional[datetime] = None,
    max_workers: int = 6,
    state: Optional[dict] = None,
) -> FetchResult:
    """Fetch every source in parallel, keeping failures local to their feed.

    ``state`` maps source id to ``{"etag": ..., "last_modified": ...}`` so
    unchanged feeds can answer ``304 Not Modified`` instead of resending the
    whole document.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    feed_list = list(sources)
    validators = state if isinstance(state, dict) else {}
    result = FetchResult(attempted=len(feed_list))
    if not feed_list:
        return result

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(feed_list)))) as pool:
        futures = {}
        for source in feed_list:
            validators_for_source = validators.get(source.id)
            if not isinstance(validators_for_source, dict):
                validators_for_source = {}
            futures[
                pool.submit(
                    fetch_source,
                    source,
                    timeout=timeout,
                    session=session,
                    etag=validators_for_source.get("etag"),
                    last_modified=validators_for_source.get("last_modified"),
                )
            ] = source

        for future in as_completed(futures):
            source = futures[future]
            try:
                outcome = future.result()
            except Exception as exc:  # noqa: BLE001 - one feed must not break the rest
                outcome = SourceFetchOutcome(
                    source.id,
                    source.name,
                    "failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            result.outcomes.append(outcome)
            if outcome.status == "ok":
                if now is not None:
                    for article in outcome.articles:
                        article["fetched_at"] = now.astimezone(timezone.utc).isoformat()
                result.articles.extend(outcome.articles)
                result.succeeded += 1
            elif outcome.status == "not_modified":
                result.not_modified += 1
                result.succeeded += 1
            else:
                result.errors.append(f"{source.name}: {outcome.error or 'unavailable'}")
    return result


def title_similarity(left: str, right: str) -> float:
    """Return 0–1 similarity between two titles, robust to punctuation."""
    left_tokens = set(tokenize(left))
    right_tokens = set(tokenize(right))
    if not left_tokens or not right_tokens:
        return 0.0
    jaccard = len(left_tokens & right_tokens) / len(left_tokens | right_tokens)
    sequence = SequenceMatcher(None, " ".join(sorted(left_tokens)), " ".join(sorted(right_tokens))).ratio()
    return max(jaccard, sequence)


def dedupe_articles(articles: Iterable[dict], *, threshold: float = 0.88) -> list[dict]:
    """Remove exact and near-duplicate articles, keeping the richest entry."""
    ordered = sorted(
        (article for article in articles if isinstance(article, dict)),
        key=lambda article: (
            bool(article.get("published_at")),
            article.get("published_at") or "",
            len(article.get("description") or ""),
        ),
        reverse=True,
    )

    kept: list[dict] = []
    by_id: dict[str, dict] = {}
    for article in ordered:
        identifier = article.get("id") or article_id(article.get("url"))
        if not identifier:
            continue
        article["id"] = identifier

        existing = by_id.get(identifier)
        if existing is not None:
            if len(article.get("description") or "") > len(existing.get("description") or ""):
                existing.update(article)
            continue

        if any(title_similarity(article.get("title", ""), other.get("title", "")) >= threshold for other in kept):
            continue

        by_id[identifier] = article
        kept.append(article)
    return kept


def merge_article_cache(cached: Iterable[dict], fresh: Iterable[dict], *, now: Optional[datetime] = None) -> list[dict]:
    """Merge fresh articles into the cache, preserving richer descriptions."""
    by_id: dict[str, dict] = {}
    for article in cached:
        if not isinstance(article, dict):
            continue
        identifier = article.get("id") or article_id(article.get("url"))
        if identifier:
            article["id"] = identifier
            by_id[identifier] = dict(article)

    for article in fresh:
        if not isinstance(article, dict):
            continue
        identifier = article.get("id") or article_id(article.get("url"))
        if not identifier:
            continue
        article["id"] = identifier
        existing = by_id.get(identifier)
        if existing is None or len(article.get("description") or "") > len(existing.get("description") or ""):
            by_id[identifier] = dict(article)

    merged = dedupe_articles(by_id.values())
    cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    recent: list[dict] = []
    for article in merged:
        stamp = article.get("published_at") or article.get("fetched_at")
        parsed = parse_published(stamp)
        if parsed:
            try:
                age_days = (cutoff - datetime.fromisoformat(parsed)).days
            except ValueError:
                age_days = 0
            if age_days > 45:
                continue
        recent.append(article)
    recent.sort(key=lambda article: article.get("published_at") or article.get("fetched_at") or "", reverse=True)
    return recent[:500]


def enabled_sources(disabled_ids: Iterable[str]) -> list[NewsSource]:
    disabled = {str(item) for item in disabled_ids}
    return [source for source in DEFAULT_SOURCES if source.id not in disabled]
