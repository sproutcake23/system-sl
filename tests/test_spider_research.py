"""Spider crawler, guard proxy, browser launch, and optional browser install."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import os
import shutil
import socketserver
import threading
import zipfile

import pytest

from system_sl.research import browser_detect, browser_install, browser_launch, worker
from system_sl.research.guard_proxy import GuardProxy


class _Server:
    def __init__(self, routes: dict[str, bytes]):
        self.routes = routes
        self.hits: list[str] = []
        hits = self.hits
        routes_ref = routes

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path == "/robots.txt":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                body = routes_ref.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


SITE = {
    "/": b'<html><title>Home</title><body>home text <a href="/a">A</a><a href="/b">B</a>'
    b'<a href="http://169.254.169.254/latest/meta-data/">meta</a></body></html>',
    "/a": b'<html><title>A</title><body>page A <a href="/deep">Deep</a></body></html>',
    "/b": b'<html><title>B</title><body><div id="js"></div>'
    b'<script>document.getElementById("js").textContent="javascript rendered";</script></body></html>',
    "/deep": b"<html><title>Deep</title><body>deep page</body></html>",
}


async def _proxy_request(proxy: GuardProxy, raw: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    try:
        writer.write(raw)
        await writer.drain()
        return await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


def test_guard_proxy_forwards_allowed_and_blocks_private_before_dial():
    site = _Server({"/ok": b"hello"})
    try:

        async def scenario():
            allowed = await GuardProxy(lambda url: True).__aenter__()
            try:
                response = await _proxy_request(
                    allowed, f"GET {site.base}/ok HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode()
                )
            finally:
                await allowed.__aexit__(None, None, None)

            blocked = await GuardProxy(lambda url: "blocked.test" not in url).__aenter__()
            try:
                denied = await _proxy_request(
                    blocked, b"GET http://blocked.test/secret HTTP/1.1\r\nHost: blocked.test\r\n\r\n"
                )
                connect_denied = await _proxy_request(
                    blocked, b"CONNECT blocked.test:443 HTTP/1.1\r\nHost: blocked.test:443\r\n\r\n"
                )
            finally:
                await blocked.__aexit__(None, None, None)
            return response, denied, connect_denied, list(blocked.blocked)

        response, denied, connect_denied, blocked_urls = asyncio.run(scenario())
        assert b"200" in response and response.endswith(b"hello")
        assert b"403" in denied
        assert b"403" in connect_denied
        assert any("blocked.test" in url for url in blocked_urls)
        assert site.hits == ["/ok"], "blocked targets must never be dialled"
    finally:
        site.close()


def test_guard_proxy_real_guard_rejects_loopback():
    site = _Server(SITE)
    try:
        async def scenario():
            async with GuardProxy(worker.is_public_url_bounded) as proxy:
                response = await _proxy_request(
                    proxy, f"GET {site.base}/ HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode()
                )
                return response, proxy.blocked

        response, blocked = asyncio.run(scenario())
        assert b"403" in response
        assert blocked and "127.0.0.1" in blocked[0]
        assert site.hits == []
    finally:
        site.close()


def test_spider_engine_fetches_http_without_browser(monkeypatch):
    pytest.importorskip("spider_rs")
    site = _Server(SITE)
    monkeypatch.setattr(worker, "is_public_url_bounded", lambda url: True)
    try:
        job = {
            "seeds": [site.base + "/"],
            "engine": "spider",
            "max_depth": 1,
            "max_pages": 10,
            "timeout_s": 30,
            "browser": {"kind": "bundled", "channel": "chromium", "label": "none"},
        }
        result = asyncio.run(worker.run_job(job, progress=lambda _p: None))
    finally:
        site.close()
    assert result["engine"] == "spider"
    assert result["errors"] == []
    urls = [page["url"] for page in result["pages"]]
    assert urls == [site.base + "/", site.base + "/a", site.base + "/b"] or set(urls) == {
        site.base + "/",
        site.base + "/a",
        site.base + "/b",
    }
    # max_depth=1 must not follow /a -> /deep.
    assert site.base + "/deep" not in urls
    by_title = {page["title"]: page["text"] for page in result["pages"]}
    assert "home text" in by_title["Home"]


def test_spider_engine_blocks_private_seed_without_network(monkeypatch):
    pytest.importorskip("spider_rs")
    site = _Server(SITE)
    try:
        job = {
            "seeds": [site.base + "/"],
            "engine": "spider",
            "max_depth": 1,
            "max_pages": 5,
            "timeout_s": 20,
            "browser": {"kind": "bundled", "channel": "chromium", "label": "none"},
        }
        result = asyncio.run(worker.run_job(job, progress=lambda _p: None))
    finally:
        site.close()
    assert result["pages"] == []
    assert site.hits == [], "SSRF guard must block before any upstream connection"


def _system_chromium() -> str | None:
    path = browser_launch.resolve_browser_executable(browser_detect.detect_system_browser())
    return str(path) if path is not None else None


@pytest.mark.skipif(shutil.which("chromium") is None and _system_chromium() is None, reason="no Chromium browser")
def test_spider_engine_renders_javascript_with_system_browser(monkeypatch):
    pytest.importorskip("spider_rs")
    executable = _system_chromium() or shutil.which("chromium")
    site = _Server(SITE)
    monkeypatch.setattr(worker, "is_public_url_bounded", lambda url: True)
    try:
        job = {
            "seeds": [site.base + "/b"],
            "engine": "spider",
            "max_depth": 0,
            "max_pages": 3,
            "timeout_s": 30,
            "browser": {"kind": "executable", "executable_path": executable, "label": "chromium"},
        }
        result = asyncio.run(worker.run_job(job, progress=lambda _p: None))
    finally:
        site.close()
    assert result["engine"] == "spider", result["errors"]
    assert len(result["pages"]) == 1
    assert "javascript rendered" in result["pages"][0]["text"]


def test_browser_executable_resolution(monkeypatch):
    monkeypatch.setattr(
        browser_launch.Path,
        "is_file",
        lambda self: str(self) == "/usr/bin/chromium",
    )
    executable = browser_launch.resolve_browser_executable(
        browser_detect.BrowserChoice(kind="executable", executable_path="/usr/bin/chromium", label="c")
    )
    assert executable is not None and executable.name == "chromium"

    monkeypatch.setattr(browser_detect.shutil, "which", lambda name: "/usr/bin/google-chrome" if name == "google-chrome" else None)
    channel = browser_launch.resolve_browser_executable(
        browser_detect.BrowserChoice(kind="channel", channel="chrome", label="chrome")
    )
    assert str(channel) == "/usr/bin/google-chrome"

    monkeypatch.setattr(browser_install, "installed_browser_path", lambda manifest=None: None)
    assert browser_launch.resolve_browser_executable(browser_detect.bundled_choice()) is None

    fake = "/tmp/does-not-exist/chrome-headless-shell"
    monkeypatch.setattr(browser_install, "installed_browser_path", lambda manifest=None: __import__("pathlib").Path(fake))
    # browser_launch imports installed_browser_path lazily from browser_install,
    # so the monkeypatch resolves through the same module attribute.
    assert str(browser_launch.resolve_browser_executable(browser_detect.bundled_choice())) == fake


def test_browser_install_verifies_extracts_and_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    binary_name = browser_install.browser_binary_name()
    archive = tmp_path / "browser.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(f"chrome-headless-shell-linux64/{binary_name}", b"#!/bin/sh\nexit 0\n")
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = {
        "browser_version": "1.0.0",
        "release": {
            "assets": {
                browser_install.platform_key(): {
                    "url": "https://example.invalid/browser.zip",
                    "sha256": sha,
                    "size": archive.stat().st_size,
                }
            }
        },
    }

    from system_sl.services import research_installer

    def fake_download(url, dest, progress_cb=None, cancel_event=None, **kwargs):
        dest.write_bytes(archive.read_bytes())
        if progress_cb:
            progress_cb(archive.stat().st_size, archive.stat().st_size)
        return dest

    monkeypatch.setattr(research_installer, "download", fake_download)
    progress = []
    installed = browser_install.ensure_browser_installed(
        progress_cb=lambda done, total: progress.append((done, total)), manifest=manifest
    )
    assert installed.is_file()
    assert installed.name == binary_name
    assert os.access(installed, os.X_OK)
    assert progress == [(archive.stat().st_size, archive.stat().st_size)]
    assert browser_install.installed_browser_path(manifest) == installed

    # Tampered file fails closed and leaves nothing installed.
    monkeypatch.setattr(browser_install, "remove_installed_browser", browser_install.remove_installed_browser)
    browser_install.remove_installed_browser()
    bad_manifest = {
        "browser_version": "1.0.0",
        "release": {
            "assets": {
                browser_install.platform_key(): {
                    "url": "https://example.invalid/browser.zip",
                    "sha256": "f" * 64,
                    "size": archive.stat().st_size,
                }
            }
        },
    }
    with pytest.raises(browser_install.BrowserInstallError, match="checksum"):
        browser_install.ensure_browser_installed(manifest=bad_manifest)
    assert browser_install.installed_browser_path(bad_manifest) is None
    assert browser_install.browser_status()["configured"] is True


def test_browser_manifest_fails_closed_on_placeholder_and_bad_url():
    good = {
        "browser_version": "1.0.0",
        "release": {"assets": {browser_install.platform_key(): {"url": "https://example.invalid/b.zip", "sha256": "a" * 64}}},
    }
    assert browser_install.asset_for(good)["url"].startswith("https://")
    placeholder = {"release": {"assets": {browser_install.platform_key(): {"url": "https://example.invalid/b.zip", "sha256": "0" * 64}}}}
    with pytest.raises(browser_install.BrowserInstallError, match="checksum"):
        browser_install.asset_for(placeholder)
    http = {"release": {"assets": {browser_install.platform_key(): {"url": "http://example.invalid/b.zip", "sha256": "a" * 64}}}}
    with pytest.raises(browser_install.BrowserInstallError, match="download URL"):
        browser_install.asset_for(http)
