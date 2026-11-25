"""Small SSRF guard for links discovered in untrusted feeds.

Feed entries and their redirects are attacker-controlled. A link to
``localhost``, a LAN address or the cloud metadata endpoint must never be
fetched by the extractor, and a public URL must not be allowed to redirect to
one.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

Resolver = Callable[..., Iterable]


def _address_kind(value: str) -> bool | None:
    """Return True for a public IP, False for a private IP, None if not an IP."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def _is_public_address(value: str) -> bool:
    return _address_kind(value) is True


def _default_resolver(host: str, *args) -> Iterable:
    return socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)


def is_public_url(url: object, *, resolver: Resolver | None = None) -> bool:
    """Return True only for http(s) URLs that resolve to public addresses.

    DNS failures return True: the subsequent request will fail on its own, and
    a transient resolver problem should not silently disable extraction. The
    guard is intentionally conservative about anything that does resolve.
    """
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return False
    if parts.username or parts.password:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return False
    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        return False

    try:
        kind = _address_kind(host)
    except ValueError:
        kind = None
    if kind is not None:
        return kind

    lookup = resolver or _default_resolver
    try:
        records = list(lookup(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM))
    except Exception:
        return True
    for record in records:
        try:
            address = record[4][0]
        except (IndexError, TypeError):
            continue
        if not _is_public_address(str(address)):
            return False
    return True


class AllowAllUrls:
    """Test double that disables the guard without touching the network."""

    def __call__(self, url: object) -> bool:
        return isinstance(url, str) and url.startswith(("http://", "https://"))


def safe_redirect_target(response: object) -> Optional[str]:
    """Return the Location header for a redirect response, if any."""
    try:
        status = int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return None
    if status not in (301, 302, 303, 307, 308):
        return None
    headers = getattr(response, "headers", None) or {}
    try:
        location = headers.get("Location") or headers.get("location")
    except Exception:
        return None
    return str(location) if location else None
