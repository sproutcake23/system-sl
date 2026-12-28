"""Regression tests for privacy/security, lifecycle, and data/protocol fixes."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import threading
import time
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ---------------------------------------------------------------------------
# Section 1: privacy / security
# ---------------------------------------------------------------------------


def test_activity_store_external_url_validation_and_implied_ports(monkeypatch):
    from system_sl.services import activity_store, aw_provider

    monkeypatch.setattr(aw_provider, "resolve_mode", lambda s: "external")

    for bad in (
        "ftp://aw.example:5600",
        "http://user:pass@aw.example:5600",
        "http://aw.example:5600?x=1",
        "http://aw.example:5600#frag",
        "http://aw.example:5600/ bad",
        "http://aw.example:999999",
        "http://aw.example:notaport",
        "http://[::1",
    ):
        monkeypatch.setattr(activity_store, "_aw_settings", lambda u=bad: {"external_url": u})
        assert activity_store._external_base_url() == "", bad

    monkeypatch.setattr(activity_store, "_aw_settings", lambda: {"external_url": "https://aw.example/"})
    assert activity_store._external_base_url() == "https://aw.example"
    assert activity_store.server_port() == 443

    monkeypatch.setattr(activity_store, "_aw_settings", lambda: {"external_url": "http://aw.example"})
    assert activity_store.server_port() == 80

    monkeypatch.setattr(activity_store, "_aw_settings", lambda: {"external_url": "http://aw.example:5610/"})
    assert activity_store.server_port() == 5610


def test_delete_all_data_removes_default_and_custom_sidecars(tmp_path, monkeypatch):
    from system_sl.services import activity_store, aw_daemon

    aw_dir = tmp_path / "aw"
    aw_dir.mkdir()
    for name in ("sqlite.db", "sqlite.db-wal", "sqlite.db-shm", "sqlite.db-journal"):
        (aw_dir / name).write_bytes(b"data")

    custom_db = tmp_path / "custom" / "activity.db"
    custom_db.parent.mkdir()
    custom_files = [
        custom_db,
        custom_db.with_name(custom_db.name + "-wal"),
        custom_db.with_name(custom_db.name + "-shm"),
        custom_db.with_name(custom_db.name + "-journal"),
    ]
    for path in custom_files:
        path.write_bytes(b"data")

    monkeypatch.setattr(activity_store, "activitywatch_dir", lambda: aw_dir)
    monkeypatch.setattr(activity_store, "derived_dir", lambda: tmp_path / "derived")
    monkeypatch.setattr(aw_daemon, "disable_activitywatch", lambda: None)
    monkeypatch.setattr(aw_daemon, "load_aw_settings", lambda: {"db_path": str(custom_db)})

    activity_store.delete_all_data()

    for name in ("sqlite.db", "sqlite.db-wal", "sqlite.db-shm", "sqlite.db-journal"):
        assert not (aw_dir / name).exists()
    for path in custom_files:
        assert not path.exists()


def test_private_paths_protects_and_hardens_custom_db_and_journal(tmp_path, monkeypatch):
    from system_sl.services import aw_daemon
    from system_sl.utils import private_paths

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    custom_db = tmp_path / "elsewhere" / "aw.sqlite"
    custom_db.parent.mkdir()
    sidecars = [
        custom_db,
        custom_db.with_name(custom_db.name + "-wal"),
        custom_db.with_name(custom_db.name + "-shm"),
        custom_db.with_name(custom_db.name + "-journal"),
    ]
    for path in sidecars:
        path.write_bytes(b"secret")
        os.chmod(path, 0o644)

    monkeypatch.setattr(aw_daemon, "load_aw_settings", lambda: {"db_path": str(custom_db)})

    for path in sidecars:
        assert private_paths.is_activity_path(path)

    private_paths.harden_permissions()
    for path in sidecars:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_theme_checkmark_cache_security_and_svg_file_fallback(tmp_path, monkeypatch):
    from system_sl.frontend.gui import theme

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(theme, "_render_tick_png", lambda color: b"fakepng")

    uri = theme._checkmark_uri("#abcdef")
    assert uri.startswith("url(") and uri.endswith(")")
    path = Path(uri[4:-1])
    assert path.suffix == ".png"
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    assert path.parent.name == f"system-sl-checkboxes-{uid}"
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # When PNG rendering returns None, fall back to a cached SVG file (not data: URI).
    monkeypatch.setattr(theme, "_render_tick_png", lambda color: None)
    svg_uri = theme._checkmark_uri("#123456")
    assert "data:" not in svg_uri
    svg_path = Path(svg_uri[4:-1])
    assert svg_path.suffix == ".svg"
    assert svg_path.is_file()
    assert stat.S_IMODE(svg_path.stat().st_mode) == 0o600

    # Symlink cache directory is rejected and falls back cleanly.
    bad_tmp = tmp_path / "badtmp"
    bad_tmp.mkdir()
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    (bad_tmp / f"system-sl-checkboxes-{uid}").symlink_to(real_dir)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(bad_tmp))
    assert theme._checkmark_uri("#123456").startswith("url(data:image/svg+xml;base64,")


def test_secure_storage_fallback_atomic_and_raises_on_write_error(tmp_path, monkeypatch):
    from system_sl.utils import secure_storage

    from cryptography.fernet import Fernet

    fallback_file = tmp_path / "secrets.enc"
    key = Fernet.generate_key()
    monkeypatch.setattr(secure_storage, "_FALLBACK_FILE", fallback_file)
    monkeypatch.setattr(secure_storage, "_fernet_key", lambda: key)
    monkeypatch.setattr(secure_storage, "_notify_fallback_used", lambda: None)

    secure_storage._fallback_set("k1", "v1")
    assert secure_storage._fallback_get("k1") == "v1"
    assert stat.S_IMODE(fallback_file.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []

    secure_storage._fallback_delete("k1")
    assert secure_storage._fallback_get("k1") is None

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(secure_storage, "_write_fallback_data", boom)
    with pytest.raises(OSError, match="disk full"):
        secure_storage._fallback_set("k2", "v2")
    with pytest.raises(OSError, match="disk full"):
        secure_storage._fallback_delete("k2")


def test_research_worker_ssrf_engine_and_deadline_guards(monkeypatch):
    from system_sl.research import worker
    from system_sl.research.page_fetch import FetchedPage

    # Non-public result is dropped.
    monkeypatch.setattr(worker, "is_public_url_bounded", lambda url: "127.0.0.1" not in url)
    bad_result = SimpleNamespace(success=True, url="http://127.0.0.1/admin", markdown="secret", metadata={})
    assert worker._result_page(bad_result, 500) is None

    # Redirect to non-public final_url is dropped in _bfs.
    async def fake_redirect_fetch(url):
        return FetchedPage(url=url, final_url="http://127.0.0.1/internal", title="x", text="secret")

    pages = asyncio.run(
        worker._bfs(
            {"seeds": ["https://example.com/"], "max_depth": 0, "max_pages": 5},
            time.monotonic() + 10,
            lambda _p: None,
            fake_redirect_fetch,
        )
    )
    assert pages == []

    # Invalid engine name falls back to auto selection.
    auto_engine = worker.select_engine({"engine": "auto", "browser": {"kind": "none"}})
    assert worker.select_engine({"engine": "not-an-engine", "browser": {"kind": "none"}}) == auto_engine

    # Static fallback receives remaining deadline rather than a fresh +60s budget.
    captured = {}

    async def fail_playwright(_job, _deadline, _progress):
        raise RuntimeError("pw down")

    async def capture_static(_job, dl, _progress):
        captured["deadline"] = dl
        return []

    monkeypatch.setattr(worker, "_crawl_playwright", fail_playwright)
    monkeypatch.setattr(worker, "_crawl_static", capture_static)
    start = time.monotonic()
    asyncio.run(worker.run_job({"engine": "playwright", "timeout_s": 12, "seeds": []}))
    assert captured["deadline"] <= start + 15

    # Crawl4AI pre-fetch filter chain blocks non-public URLs.
    class FakeURLFilter:
        pass

    class FakeFilterChain:
        def __init__(self, filters):
            self.filters = filters

    fake_filters_mod = types.ModuleType("crawl4ai.deep_crawling.filters")
    fake_filters_mod.URLFilter = FakeURLFilter
    fake_filters_mod.FilterChain = FakeFilterChain
    monkeypatch.setitem(sys.modules, "crawl4ai.deep_crawling.filters", fake_filters_mod)
    chain = worker._build_crawl4ai_filter_chain()
    assert chain is not None
    assert chain.filters[0].apply("https://example.com/") is True
    assert chain.filters[0].apply("http://127.0.0.1/") is False


def test_research_installer_safe_join_skip_and_restore(tmp_path, monkeypatch):
    from system_sl.services import research_installer as installer

    dest = tmp_path / "dest"
    dest.mkdir()
    for bad in ("../evil", "a/../../evil", r"a\..\..\evil", "C:\\Windows\\system32", "/etc/passwd", "a\x00b", ""):
        with pytest.raises(installer.ResearchInstallError):
            installer._safe_join(dest, bad)

    # Unsafe zip entry is skipped while safe entry is extracted.
    zip_path = tmp_path / "worker.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../escape.txt", b"bad")
        zf.writestr("safe/ok.txt", b"good")
    out_zip = tmp_path / "out_zip"
    installer._safe_extract(zip_path, out_zip)
    assert (out_zip / "safe" / "ok.txt").read_bytes() == b"good"
    assert not (tmp_path / "escape.txt").exists()

    # Unsafe tar entry is skipped while safe entry is extracted.
    tar_path = tmp_path / "worker.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        bad_info = tarfile.TarInfo(name=r"sub\..\..\escape.txt")
        bad_info.size = 3
        tar.addfile(bad_info, io.BytesIO(b"bad"))
        ok_info = tarfile.TarInfo(name="safe/ok.txt")
        ok_info.size = 4
        tar.addfile(ok_info, io.BytesIO(b"good"))
    out_tar = tmp_path / "out_tar"
    installer._safe_extract(tar_path, out_tar)
    assert (out_tar / "safe" / "ok.txt").read_bytes() == b"good"
    assert not (tmp_path / "escape.txt").exists()

    # Existing destination is backed up and restored if the final os.replace fails.
    root = tmp_path / "worker_root"
    existing = root / "1.0.0"
    existing.mkdir(parents=True)
    marker = existing / "marker.txt"
    marker.write_text("old")

    archive_bytes = b"dummy"
    import hashlib

    sha = hashlib.sha256(archive_bytes).hexdigest()
    manifest = {
        "worker_version": "1.0.0",
        "release": {"linux-x86_64": {"url": "https://example.invalid/w.tar.gz", "sha256": sha}},
    }

    monkeypatch.setattr(installer, "worker_root", lambda: root)
    monkeypatch.setattr(installer, "installed_worker_path", lambda m: None)
    monkeypatch.setattr(installer, "asset_for", lambda m: {"url": "https://example.invalid/w.tar.gz", "sha256": sha})
    monkeypatch.setattr(installer, "worker_binary_name", lambda: "research-worker")

    def fake_download(_url, dest_file, _cb=None, cancel_event=None):
        dest_file.write_bytes(archive_bytes)

    def fake_extract(_archive, extract_dir):
        extract_dir.mkdir(parents=True, exist_ok=True)
        (extract_dir / "research-worker").write_bytes(b"new")

    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src, dst):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("replace failed")
        return real_replace(src, dst)

    monkeypatch.setattr(installer, "download", fake_download)
    monkeypatch.setattr(installer, "_safe_extract", fake_extract)
    monkeypatch.setattr(os, "replace", flaky_replace)

    with pytest.raises(OSError, match="replace failed"):
        installer.ensure_installed(manifest=manifest)
    assert marker.read_text() == "old"
    assert list(root.glob(".backup-*")) == []


# ---------------------------------------------------------------------------
# Section 2: crashes / lifecycle
# ---------------------------------------------------------------------------


def test_tab_workspace_retains_surviving_agent_and_deduplicates_shutdown():
    from PySide6.QtWidgets import QApplication, QWidget

    from system_sl.frontend.gui.tab_workspace import AGENT, TASKS, TabWorkspace

    _app = QApplication.instance() or QApplication([])

    class FakeAgent(QWidget):
        def __init__(self, thread_id=""):
            super().__init__()
            self.shutdown_calls = 0

        def worker_stopped(self):
            return False

        def shutdown(self):
            self.shutdown_calls += 1

    class FakePage(QWidget):
        def __init__(self):
            super().__init__()
            self.shutdown_calls = 0

        def shutdown(self):
            self.shutdown_calls += 1

    def factory(kind, thread_id=""):
        return FakeAgent(thread_id) if kind == AGENT else FakePage()

    ws = TabWorkspace(factory)
    agent = ws.new_agent_tab("t1", "Chat")
    ws.detach_tab(ws._index_of_widget(agent))
    window = next(iter(ws._detached))
    window.close()
    QApplication.processEvents()

    assert agent in ws._retired_widgets
    assert agent.parent() is ws.tabs
    assert not agent.isVisible()

    # Shared feature page appears in both _pages and tab records; shutdown runs once.
    page = ws.open_or_focus(TASKS)
    ws.shutdown_all()
    assert page.shutdown_calls == 1


def test_activity_window_shutdown_guard_and_uncached_tracking(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from system_sl.frontend.gui.activity_window import ActivityWindow
    from system_sl.services import activity_store

    _app = QApplication.instance() or QApplication([])
    win = ActivityWindow()
    win._last_error = "old"
    win.shutdown()

    started = []
    monkeypatch.setattr(win, "_load_data", lambda: started.append("load"))
    monkeypatch.setattr(win, "_update_banner", lambda: started.append("banner"))
    win._start_sync(force=True)
    win._on_sync_finished(False, "late failure")
    assert win._last_error == "old"
    assert started == []

    # Exception in is_tracking_enabled() yields False and is not cached.
    states = iter([True, RuntimeError("boom"), False])

    def fake_enabled():
        nxt = next(states)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(activity_store, "is_tracking_enabled", fake_enabled)
    assert win._tracking_enabled() is True
    assert win._tracking_enabled() is False
    assert win._tracking_enabled() is False


def test_aw_daemon_write_settings_atomic_locked_and_private(tmp_path, monkeypatch):
    from system_sl.services import aw_daemon

    settings_file = tmp_path / "aw_settings.json"
    monkeypatch.setattr(aw_daemon, "SETTINGS_FILE", settings_file)
    monkeypatch.setattr(aw_daemon, "CONFIG_DIR", tmp_path)

    aw_daemon._write_settings({"port": 5600})
    aw_daemon._write_settings({"mode": "managed"})

    assert json.loads(settings_file.read_text(encoding="utf-8")) == {"port": 5600, "mode": "managed"}
    assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600
    assert (tmp_path / "aw_settings.json.lock").exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_worker_threads_shutdown_never_calls_terminate(monkeypatch):
    from system_sl.utils import worker_threads

    terminated = []
    interrupted = []

    class StuckThread:
        def isRunning(self):
            return True

        def requestInterruption(self):
            interrupted.append(True)

        def terminate(self):
            terminated.append(True)

    stuck = StuckThread()
    monkeypatch.setattr(worker_threads, "_live", {stuck})
    monkeypatch.setattr(worker_threads, "wait_for_workers", lambda _ms: False)

    worker_threads.shutdown_workers(grace_ms=1, hard_ms=1)
    assert interrupted == [True]
    assert terminated == []
    assert stuck in worker_threads._live


def test_chat_panel_history_finished_ignores_stale_sender():
    from PySide6.QtCore import QThread

    from system_sl.frontend.gui.chat_panel import ChatPanel

    current_thread = QThread()
    stale_thread = QThread()
    deleted = []
    stale_thread.deleteLater = lambda: deleted.append("stale")  # type: ignore[method-assign]
    current_thread.deleteLater = lambda: deleted.append("current")  # type: ignore[method-assign]

    panel = SimpleNamespace(
        _history_thread=current_thread,
        _history_worker=object(),
        sender=lambda: stale_thread,
    )
    ChatPanel._on_history_thread_finished(panel)  # type: ignore[arg-type]
    assert panel._history_thread is current_thread
    assert panel._history_worker is not None
    assert deleted == ["stale"]


# ---------------------------------------------------------------------------
# Section 3: data / protocol
# ---------------------------------------------------------------------------


def test_searxng_strict_validation_probe_and_no_teardown(tmp_path, monkeypatch):
    from system_sl.services import searxng

    for bad in (
        "http://user:pass@127.0.0.1:8888",
        "http://127.0.0.1:8888?q=1",
        "http://127.0.0.1:8888#x",
        "http://127.0.0.1:8888/ path",
        "http://127.0.0.1:notaport",
    ):
        assert searxng.normalize_url(bad) == "", bad
    assert searxng.normalize_url("http://127.0.0.1:8888/search/") == "http://127.0.0.1:8888"

    assert searxng._read_env_port("SEARXNG_PORT=8080\n") == 8080
    assert searxng._read_env_port("SEARXNG_PORT=+8080\n") == searxng.DEFAULT_PORT
    assert searxng._read_env_port("SEARXNG_PORT=80_80\n") == searxng.DEFAULT_PORT

    with pytest.raises(searxng.SearxngError):
        searxng.write_managed_files(port=True)

    # Foreign HTTP 500 mentioning SearXNG must be port_in_use, not json_disabled.
    monkeypatch.setattr(
        searxng,
        "search",
        lambda *a, **k: (_ for _ in ()).throw(
            searxng.SearxngSearchError("HTTP 500", status_code=500)
        ),
    )
    monkeypatch.setattr(searxng, "_root_looks_like_searxng", lambda *a, **k: True)
    assert searxng.probe_instance("http://foreign:8080").state == "port_in_use"

    # Failed install on a pre-existing stack that was not started here must not tear it down.
    root = tmp_path / "searxng"
    root.mkdir()
    (root / "docker-compose.yml").write_text("services: {}\n")
    torn_down = []
    monkeypatch.setattr(searxng, "data_dir", lambda: root)
    monkeypatch.setattr(searxng, "docker_available", lambda: True)
    monkeypatch.setattr(searxng, "write_managed_files", lambda port=searxng.DEFAULT_PORT: root)
    monkeypatch.setattr(searxng, "_compose_down", lambda _r: torn_down.append("down"))
    monkeypatch.setattr(
        searxng,
        "_run_command",
        lambda *a, **k: (_ for _ in ()).throw(searxng.SearxngError("cancelled")),
    )
    with pytest.raises(searxng.SearxngError, match="cancelled"):
        searxng.install_searxng()
    assert torn_down == []


def test_config_normalization_signature_deletion_and_secret_masking(tmp_path, monkeypatch):
    from system_sl.chatbot import config as config_mod

    monkeypatch.setattr(config_mod, "get_tasks_file_path", lambda name: str(tmp_path / name))
    monkeypatch.setattr(config_mod, "_config_signature", None)
    monkeypatch.setattr(config_mod, "_config_mtime", 0.0)

    assert config_mod._normalize_searxng_url("http://u:p@127.0.0.1:8888") == config_mod.DEFAULT_SEARXNG_URL
    assert config_mod._normalize_searxng_url("http://127.0.0.1:8888/search") == "http://127.0.0.1:8888"

    cfg_path = tmp_path / config_mod.CONFIG_FILENAME
    cfg_path.write_text('{"api_key": "legacy-secret"}', encoding="utf-8")
    ts = os.stat(cfg_path).st_mtime_ns
    assert config_mod._check_config_mtime() is True
    assert config_mod._check_config_mtime() is False

    # Same mtime, different content must still be detected.
    cfg_path.write_text('{"api_key": "other-secrets"}', encoding="utf-8")
    os.utime(cfg_path, ns=(ts, ts))
    assert config_mod._check_config_mtime() is True

    # External deletion invalidates cached signature once.
    cfg_path.unlink()
    assert config_mod._check_config_mtime() is True
    assert config_mod._check_config_mtime() is False

    # include_secret=False must not leak env or legacy plaintext keys.
    cfg_path.write_text('{"provider": "google", "api_key": "legacy-secret"}', encoding="utf-8")
    monkeypatch.setenv("LLM_API_KEY", "env-override")
    monkeypatch.setenv("GOOGLE_API_KEY", "google-env")
    assert config_mod.load_config(include_secret=False).api_key == ""


def test_deep_research_cancel_and_progress_utf8_buffering(tmp_path, monkeypatch):
    from system_sl.chatbot import deep_research

    monkeypatch.setattr(deep_research, "worker_argv", lambda: [str(tmp_path / "worker")])
    cancel = threading.Event()
    cancel.set()
    out = deep_research.run_deep_research("https://example.com", cancel_event=cancel)
    assert "cancelled" in out.lower()

    # Cancel triggered inside seed resolution stops before launching worker.
    cancel2 = threading.Event()

    def fake_seeds(_target):
        cancel2.set()
        return ["https://example.com"]

    monkeypatch.setattr(deep_research, "seeds_from_target", fake_seeds)
    monkeypatch.setattr(
        deep_research.subprocess,
        "Popen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not spawn")),
    )
    out2 = deep_research.run_deep_research("https://example.com", cancel_event=cancel2)
    assert "cancelled" in out2.lower()

    # Multi-byte UTF-8 progress chunk split across polls + trailing line without newline.
    monkeypatch.setattr(deep_research, "seeds_from_target", lambda _t: ["https://example.com"])
    payload1 = (
        json.dumps({"progress": {"url": "https://example.com/café"}}, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    payload2 = json.dumps(
        {"progress": {"url": "https://example.com/final"}}, ensure_ascii=False
    ).encode("utf-8")
    split_at = payload1.index(b"\xc3") + 1  # right in the middle of 'é'

    class FakeProc:
        def __init__(self, log_path: Path, out_path: Path):
            self.log_path = log_path
            self.out_path = out_path
            self.step = 0
            self.returncode = 0

        def poll(self):
            self.step += 1
            if self.step == 1:
                self.log_path.write_bytes(payload1[:split_at])
                return None
            if self.step == 2:
                self.log_path.write_bytes(payload1 + payload2)
                return None
            self.out_path.write_text(json.dumps({"pages": [], "engine": "static"}), encoding="utf-8")
            return 0

    def fake_popen(cmd, **_kwargs):
        job_path = Path(cmd[cmd.index("--job") + 1])
        out_path = Path(cmd[cmd.index("--out") + 1])
        return FakeProc(job_path.parent / "progress.log", out_path)

    monkeypatch.setattr(deep_research.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(deep_research.time, "sleep", lambda _s: None)
    seen = []
    deep_research.run_deep_research("https://example.com", progress_cb=seen.append)
    assert seen == [
        {"url": "https://example.com/café"},
        {"url": "https://example.com/final"},
    ]


def test_page_fetch_max_links_and_custom_robots_policy(monkeypatch):
    from system_sl.research import page_fetch

    html_doc = '<a href="https://example.com/a">a</a><a href="https://example.com/b">b</a>'
    assert page_fetch.extract_links(html_doc, "https://example.com", max_links=0) == ()
    assert page_fetch.extract_links(html_doc, "https://example.com", max_links=-3) == ()

    requested = []

    class FakeResp:
        def __init__(self, url, text="", content_type="text/html"):
            self.url = url
            self.status_code = 200
            self.headers = {"Content-Type": content_type}
            self.text = text
            self.encoding = "utf-8"

        def iter_content(self, chunk_size=1):
            yield self.text.encode("utf-8")

        def close(self):
            pass

    class FakeSession:
        def get(self, url, **_kwargs):
            requested.append(url)
            if url.endswith("/robots.txt"):
                return FakeResp(url, text="", content_type="text/plain")
            return FakeResp(url, text="<html><title>Hi</title><body>Hello world</body></html>")

    page = page_fetch.fetch_page(
        "https://example.com/page",
        session=FakeSession(),
        url_guard=lambda _url: True,
    )
    assert page.error == ""
    assert any(u.endswith("/robots.txt") for u in requested)
    assert "https://example.com/page" in requested


def test_tab_session_rejects_non_list_tabs_and_bool_active(tmp_path, monkeypatch):
    from system_sl.utils import tab_session

    path = tmp_path / "tab_session.json"
    monkeypatch.setattr(tab_session, "get_tasks_file_path", lambda _name: str(path))

    path.write_text(json.dumps({"version": tab_session.SESSION_VERSION, "tabs": "oops", "active": 0}))
    assert tab_session.load_tab_session() == {
        "version": tab_session.SESSION_VERSION,
        "tabs": [],
        "active": 0,
    }

    path.write_text(
        json.dumps(
            {
                "version": tab_session.SESSION_VERSION,
                "tabs": [{"kind": "agent"}, {"kind": "tasks"}],
                "active": True,
            }
        )
    )
    loaded = tab_session.load_tab_session()
    assert loaded["active"] == 0
    assert len(loaded["tabs"]) == 2
