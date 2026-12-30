"""Loopback HTTP proxy that enforces the research URL guard before contacting
the upstream host.

Spider's Python bindings have no per-request hook, but they do honour an HTTP
proxy for both plain requests and browser traffic. Routing the crawl through
this proxy restores the pre-fetch SSRF protection the old Crawl4AI
``FilterChain`` / Playwright ``page.route`` guard provided: every request the
crawler (or its browser) makes — including every redirect hop — is checked by
``is_public_url_bounded`` before a socket is opened upstream.

The proxy is deliberately tiny and stateless: HTTP forward requests and HTTPS
``CONNECT`` tunnels are re-checked per connection. Non-public targets get a
403 and are never dialled.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
_MAX_HEAD_BYTES = 64 * 1024


class GuardProxy:
    """Async local filtering proxy. Use ``async with GuardProxy(guard) as proxy``."""

    def __init__(self, guard):
        self._guard = guard
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task] = set()
        self.seen: list[str] = []
        self.blocked: list[str] = []
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def __aenter__(self) -> "GuardProxy":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        socket = self._server.sockets[0]
        self.port = int(socket.getsockname()[1])
        logger.debug("[guard_proxy] listening on %s", self.url)
        return self

    async def __aexit__(self, *exc) -> None:
        await self.stop()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(BaseException):
                await task
        self._tasks.clear()

    async def _allowed(self, url: str) -> bool:
        try:
            return bool(await asyncio.to_thread(self._guard, url))
        except Exception as exc:
            logger.debug("[guard_proxy] guard error for %s: %s", url, exc, exc_info=True)
            return False

    def _schedule(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        # The connection coroutine is tracked so stop() can cancel live tunnels.
        if task is not None:
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        try:
            await self._serve(reader, writer)
        except (asyncio.CancelledError, ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            with contextlib.suppress(Exception):
                await _respond(writer, 502, b"Bad gateway")
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            return
        if len(head) > _MAX_HEAD_BYTES:
            await _respond(writer, 431, b"Request header too large")
            return
        lines = head[:-4].split(b"\r\n")
        if not lines:
            return
        try:
            method, target, version = lines[0].decode("latin-1").split(" ", 2)
        except ValueError:
            await _respond(writer, 400, b"Bad request")
            return
        headers = lines[1:]

        if method.upper() == "CONNECT":
            await self._handle_connect(target, reader, writer)
            return

        host_header = ""
        for raw in headers:
            name, _, value = raw.partition(b":")
            if name.strip().lower() == b"host":
                host_header = value.strip().decode("latin-1")
        if target.startswith(("http://", "https://")):
            url = target
            parts = urlsplit(url)
            host = parts.hostname or ""
            port = parts.port or (443 if parts.scheme == "https" else 80)
            origin_target = parts.path or "/"
            if parts.query:
                origin_target += "?" + parts.query
            scheme = parts.scheme.lower()
        else:
            host = host_header
            port = 80
            scheme = "http"
            origin_target = target
            url = f"http://{host}{target}"
        if scheme != "http" or not host:
            await self._reply_blocked(writer, url or str(target))
            return

        self.seen.append(url)
        if not await self._allowed(url):
            await self._reply_blocked(writer, url)
            return
        logger.debug("[guard_proxy] ALLOW %s", url)

        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                host, port, limit=_MAX_HEAD_BYTES
            )
        except Exception:
            await _respond(writer, 502, b"Upstream connection failed")
            return

        try:
            out_lines = [f"{method} {origin_target} HTTP/1.1".encode("latin-1")]
            for raw in headers:
                lower = raw.partition(b":")[0].strip().lower()
                if lower in (b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive"):
                    continue
                out_lines.append(raw)
            out_lines.append(b"Connection: close")
            upstream_writer.write(b"\r\n".join(out_lines) + b"\r\n\r\n")
            await upstream_writer.drain()
            await _relay(response_first=True, client_reader=reader, client_writer=writer,
                         upstream_reader=upstream_reader, upstream_writer=upstream_writer)
        except Exception:
            with contextlib.suppress(Exception):
                await _respond(writer, 502, b"Proxy relay failed")
        finally:
            with contextlib.suppress(Exception):
                upstream_writer.close()
                await upstream_writer.wait_closed()

    async def _handle_connect(self, target: str, reader, writer) -> None:
        host, port = _split_host_port(target)
        if not host:
            await _respond(writer, 400, b"Bad CONNECT target")
            return
        url = f"https://{host}:{port}/"
        self.seen.append(url)
        if not await self._allowed(url):
            await self._reply_blocked(writer, url)
            return
        logger.debug("[guard_proxy] ALLOW %s", url)
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(host, port)
        except Exception:
            await _respond(writer, 502, b"Upstream connection failed")
            return
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await _relay(response_first=False, client_reader=reader, client_writer=writer,
                         upstream_reader=upstream_reader, upstream_writer=upstream_writer)
        finally:
            with contextlib.suppress(Exception):
                upstream_writer.close()
                await upstream_writer.wait_closed()

    async def _reply_blocked(self, writer, url: str) -> None:
        self.blocked.append(url)
        logger.debug("[guard_proxy] BLOCKED %s", url)
        await _respond(writer, 403, b"Blocked by research URL guard")


def _split_host_port(target: str) -> tuple[str, int]:
    if target.startswith("["):
        end = target.find("]")
        if end < 0:
            return "", 0
        host = target[1:end]
        rest = target[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else 443
        return host, port
    host, sep, port_text = target.rpartition(":")
    if sep and port_text.isdigit():
        return host, int(port_text)
    return target, 443


async def _respond(writer: asyncio.StreamWriter, status: int, body: bytes) -> None:
    reasons = {400: "Bad Request", 403: "Forbidden", 431: "Request Header Fields Too Large", 502: "Bad Gateway"}
    reason = reasons.get(status, "Error")
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\nContent-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n".encode("latin-1")
        + body
    )
    with contextlib.suppress(Exception):
        await writer.drain()


async def _relay(*, response_first: bool, client_reader, client_writer, upstream_reader, upstream_writer) -> None:
    async def client_to_upstream() -> None:
        while True:
            chunk = await client_reader.read(65536)
            if not chunk:
                break
            upstream_writer.write(chunk)
            await upstream_writer.drain()

    async def upstream_to_client() -> None:
        while True:
            chunk = await upstream_reader.read(65536)
            if not chunk:
                break
            client_writer.write(chunk)
            await client_writer.drain()

    tasks = [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())]
    if response_first:
        # Once the response is complete (upstream EOF) the exchange is over;
        # an idle keep-alive client must not hold the proxy task open.
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if tasks[1] in done:
            for task in pending:
                task.cancel()
    else:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
    for task in tasks:
        with contextlib.suppress(BaseException):
            await task


async def guard_proxy(guard):
    """Convenience async context manager factory."""
    return GuardProxy(guard)
