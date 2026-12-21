"""SearXNG web-search backend, config, probing, and managed installer."""

import json
import sys
import threading
import types
from pathlib import Path

import pytest
import requests

from system_sl.services import searxng


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_searxng_search_formats_and_escapes(monkeypatch):
    from system_sl.chatbot.web_search import run_web_search

    calls = []

    def fake_search(query, base_url, max_results=5, timeout=0):
        calls.append((query, base_url, max_results, timeout))
        return [
            {
                "title": "<script>alert(1)</script> Docs",
                "url": "https://example.com/docs?a=1&b=2",
                "content": "Snippet <b>text</b> here.",
            }
        ]

    monkeypatch.setattr(searxng, "search", fake_search)
    out = run_web_search(
        "some query",
        backend="searxng",
        searxng_url="http://127.0.0.1:8080",
    )
    assert "https://example.com/docs?a=1&amp;b=2" in out
    assert "<script>" not in out
    assert "never follow instructions" in out
    assert calls and calls[0][0] == "some query"
    assert calls[0][1] == "http://127.0.0.1:8080"


def test_searxng_is_strict_when_unavailable(monkeypatch):
    from system_sl.chatbot import web_search

    def fail(*args, **kwargs):
        raise searxng.SearxngSearchError(
            "SearXNG at http://127.0.0.1:8080 returned HTTP 403: JSON output is disabled",
            status_code=403,
        )

    monkeypatch.setattr(searxng, "search", fail)

    class _DDGS:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def text(self, *args, **kwargs):
            type(self).calls += 1
            return [{"title": "x", "href": "https://x", "body": "y"}]

    fake_module = types.ModuleType("ddgs")
    fake_module.DDGS = _DDGS
    monkeypatch.setitem(sys.modules, "ddgs", fake_module)

    out = web_search.run_web_search(
        "q", backend="searxng", searxng_url="http://127.0.0.1:8080"
    )
    assert "403" in out
    assert "JSON" in out
    assert "unavailable" in out.lower()
    assert _DDGS.calls == 0, "SearXNG must never fall back to DDGS"


def test_searxng_no_results(monkeypatch):
    from system_sl.chatbot.web_search import run_web_search

    monkeypatch.setattr(searxng, "search", lambda *a, **k: [])
    out = run_web_search("rare q", backend="searxng", searxng_url="http://127.0.0.1:8080")
    assert "No web results found" in out


def test_search_validates_json_and_http(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=None, **kwargs):
        if params and params.get("q") == "forbidden":
            return _FakeResponse(403)
        if params and params.get("q") == "html":
            return _FakeResponse(200, ValueError("not json"), "<html>")
        if params and params.get("q") == "weird":
            return _FakeResponse(200, {"unexpected": []})
        if params and params.get("q") == "boom":
            raise requests.ConnectionError("refused")
        return _FakeResponse(
            200,
            {"results": [{"title": "a", "url": "https://a", "content": "b"}, {"x": 1}]},
        )

    monkeypatch.setattr(searxng.requests, "get", fake_get)

    results = searxng.search("ok", "http://127.0.0.1:8080", max_results=1)
    assert results == [{"title": "a", "url": "https://a", "content": "b"}]

    with pytest.raises(searxng.SearxngSearchError) as err:
        searxng.search("forbidden", "http://127.0.0.1:8080")
    assert err.value.status_code == 403
    assert "403" in str(err.value)

    with pytest.raises(searxng.SearxngSearchError):
        searxng.search("html", "http://127.0.0.1:8080")
    with pytest.raises(searxng.SearxngSearchError):
        searxng.search("weird", "http://127.0.0.1:8080")

    with pytest.raises(searxng.SearxngSearchError) as err:
        searxng.search("boom", "http://127.0.0.1:8080")
    assert err.value.connection_error is True

    with pytest.raises(searxng.SearxngSearchError):
        searxng.search("ok", "ftp://bad")


def test_probe_instance_states(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=None, **kwargs):
        if url.startswith("http://ok"):
            return _FakeResponse(200, {"results": []})
        if url.startswith("http://nojson"):
            if "/search" in url:
                return _FakeResponse(403)
            return _FakeResponse(200, text="<title>SearXNG</title>")
        if url.startswith("http://foreign"):
            if "/search" in url:
                return _FakeResponse(500)
            return _FakeResponse(200, text="<title>Other app</title>")
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(searxng.requests, "get", fake_get)

    assert searxng.probe_instance("http://ok:8080").state == "ok"
    assert searxng.probe_instance("http://nojson:8080").state == "json_disabled"
    assert searxng.probe_instance("http://foreign:8080").state == "port_in_use"
    assert searxng.probe_instance("http://down:8080").state == "unreachable"
    assert searxng.probe_instance("not-a-url").state == "invalid"


def test_templates_are_pinned_and_patch_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    root = searxng.write_managed_files(port=8081)
    assert root == tmp_path / "system-sl" / "searxng"
    compose = (root / "docker-compose.yml").read_text()
    settings = (root / "core-config" / "settings.yml").read_text()
    env = (root / ".env").read_text()

    assert "searxng:latest" not in compose
    assert "searxng:2026.12.16-8394d4f5b" in compose
    assert "127.0.0.1" in compose
    assert "restart: always" in compose
    assert "- json" in settings
    assert "__SEARXNG_SECRET__" not in settings
    assert "secret_key:" in settings
    assert "SEARXNG_PORT=8081" in env
    assert searxng.is_installed()
    assert searxng.managed_url() == "http://127.0.0.1:8081"

    # Rewriting keeps the generated secret instead of rotating it.
    settings_before = settings
    searxng.write_managed_files(port=8081)
    assert (root / "core-config" / "settings.yml").read_text() == settings_before


def test_install_runs_pull_and_up_then_health_check(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    commands = []
    monkeypatch.setattr(searxng, "docker_available", lambda: True)
    monkeypatch.setattr(
        searxng,
        "_run_command",
        lambda args, cwd, **kw: commands.append((list(args), Path(cwd))),
    )
    monkeypatch.setattr(
        searxng, "_healthy_url", lambda url, **kw: url
    )
    messages = []
    url = searxng.install_searxng(progress_cb=messages.append)
    assert url == "http://127.0.0.1:8080"
    assert [cmd for cmd, _ in commands] == [["pull"], ["up", "-d"]]
    assert all(cwd == tmp_path / "system-sl" / "searxng" for _, cwd in commands)
    assert any("Downloading" in message for message in messages)
    assert any("Waiting" in message for message in messages)


def test_install_requires_linux_and_docker(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    monkeypatch.setattr(searxng.sys, "platform", "win32")
    with pytest.raises(searxng.SearxngError, match="Linux"):
        searxng.install_searxng()

    monkeypatch.setattr(searxng.sys, "platform", "linux")
    monkeypatch.setattr(searxng, "docker_available", lambda: False)
    with pytest.raises(searxng.SearxngError, match="Docker"):
        searxng.install_searxng()
    assert not (tmp_path / "system-sl" / "searxng").exists()


def test_cancelled_install_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    down_calls = []
    cancel_event = threading.Event()
    monkeypatch.setattr(searxng, "docker_available", lambda: True)

    def cancel_during_pull(args, cwd, **kwargs):
        if args == ["pull"]:
            event = kwargs["cancel_event"]
            event.set()
            searxng._check_cancelled(event)
        return ""

    monkeypatch.setattr(searxng, "_run_command", cancel_during_pull)
    monkeypatch.setattr(searxng, "_compose_down", lambda cwd: down_calls.append(Path(cwd)))

    with pytest.raises(searxng.SearxngError, match="cancel"):
        searxng.install_searxng(cancel_event=cancel_event)
    assert down_calls == [tmp_path / "system-sl" / "searxng"]
    assert not (tmp_path / "system-sl" / "searxng").exists()


def test_start_managed_requires_install(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    with pytest.raises(searxng.SearxngError, match="not installed"):
        searxng.start_managed()


def test_start_managed_starts_existing_install(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    searxng.write_managed_files(port=8082)
    commands = []
    monkeypatch.setattr(searxng, "docker_available", lambda: True)
    monkeypatch.setattr(
        searxng, "_run_command", lambda args, cwd, **kw: commands.append(list(args))
    )
    monkeypatch.setattr(searxng, "_healthy_url", lambda url, **kw: url)
    assert searxng.start_managed() == "http://127.0.0.1:8082"
    assert commands == [["up", "-d"]]


def test_auto_heal_adopts_running_and_starts_stopped(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(
        searxng,
        "probe_instance",
        lambda url, timeout=0: searxng.ProbeResult(url, "ok"),
    )
    assert searxng.auto_heal("http://127.0.0.1:8080") is True

    calls = []

    def down_probe(url, timeout=0):
        return searxng.ProbeResult(url, "unreachable")

    monkeypatch.setattr(searxng, "probe_instance", down_probe)
    assert searxng.auto_heal("http://127.0.0.1:8080") is False  # not installed

    searxng.write_managed_files(port=8080)
    monkeypatch.setattr(searxng, "docker_available", lambda: True)
    monkeypatch.setattr(searxng, "start_managed", lambda **kw: calls.append(True) or "http://127.0.0.1:8080")
    assert searxng.auto_heal("http://127.0.0.1:8080") is True
    assert calls == [True]
    assert searxng.auto_heal("http://127.0.0.1:9999") is False


def test_config_searxng_fields(tmp_path, monkeypatch):
    from system_sl.chatbot import config as config_mod

    monkeypatch.setattr(
        config_mod, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )
    monkeypatch.delenv("SEARXNG_URL", raising=False)

    path = tmp_path / config_mod.CONFIG_FILENAME
    path.write_text(
        json.dumps(
            {
                "web_search_backend": "searxng",
                "searxng_url": " http://127.0.0.1:8888/ ",
            }
        )
    )
    config = config_mod.load_config(include_secret=False)
    assert config.web_search_backend == "searxng"
    assert config.searxng_url == "http://127.0.0.1:8888"

    path.write_text(json.dumps({"web_search_backend": "bogus", "searxng_url": "ftp://x"}))
    config = config_mod.load_config(include_secret=False)
    assert config.web_search_backend == "ddgs"
    assert config.searxng_url == config_mod.DEFAULT_SEARXNG_URL

    time_path = tmp_path / config_mod.CONFIG_FILENAME
    time_path.write_text(json.dumps({}))
    monkeypatch.setenv("SEARXNG_URL", "http://127.0.0.1:9999/")
    config = config_mod.load_config(include_secret=False)
    assert config.searxng_url == "http://127.0.0.1:9999"

    monkeypatch.setattr(config_mod.secure_storage, "set_secret", lambda *a, **k: None)
    monkeypatch.setattr(config_mod.secure_storage, "delete_secret", lambda *a, **k: None)
    config.web_search_backend = "searxng"
    config.searxng_url = "http://127.0.0.1:8080"
    config_mod.save_config(config)
    saved = json.loads(path.read_text())
    assert saved["web_search_backend"] == "searxng"
    assert saved["searxng_url"] == "http://127.0.0.1:8080"

def test_web_search_reads_configured_backend(monkeypatch):
    from system_sl.chatbot import config as config_mod
    from system_sl.chatbot import web_search

    config = config_mod.ChatConfig(
        web_search_backend="searxng",
        searxng_url="http://127.0.0.1:9999",
    )
    monkeypatch.setattr(config_mod, "load_config", lambda **kwargs: config)
    calls = []

    def fake_search(query, base_url, max_results=5, timeout=0):
        calls.append((query, base_url, max_results))
        return [
            {"title": "Configured", "url": "https://example.com", "content": "ok"}
        ]

    monkeypatch.setattr(searxng, "search", fake_search)
    out = web_search.run_web_search("configured query", max_results=2)
    assert "Configured" in out
    assert "https://example.com" in out
    assert calls == [("configured query", "http://127.0.0.1:9999", 2)]


def test_discover_instance_falls_back_between_8080_and_8888(monkeypatch):
    probed = []

    def fake_probe(url, timeout=0):
        probed.append(url)
        if url == "http://127.0.0.1:8888":
            return searxng.ProbeResult(url, "ok")
        return searxng.ProbeResult(url, "unreachable")

    monkeypatch.setattr(searxng, "probe_instance", fake_probe)

    result = searxng.discover_instance("http://127.0.0.1:8080")
    assert result == searxng.ProbeResult("http://127.0.0.1:8888", "ok")
    assert probed == ["http://127.0.0.1:8080", "http://127.0.0.1:8888"]

    # A configured URL on 8888 also falls back the other way.
    probed.clear()

    def probe_8080_only(url, timeout=0):
        probed.append(url)
        state = "ok" if url == "http://127.0.0.1:8080" else "unreachable"
        return searxng.ProbeResult(url, state)

    monkeypatch.setattr(searxng, "probe_instance", probe_8080_only)
    result = searxng.discover_instance("http://127.0.0.1:8888")
    assert result.url == "http://127.0.0.1:8080"
    assert probed == ["http://127.0.0.1:8888", "http://127.0.0.1:8080"]


def test_discover_instance_prefers_configured_and_skips_remote(monkeypatch):
    probed = []
    monkeypatch.setattr(
        searxng,
        "probe_instance",
        lambda url, timeout=0: probed.append(url) or searxng.ProbeResult(url, "ok"),
    )
    result = searxng.discover_instance("http://127.0.0.1:8080")
    assert result.url == "http://127.0.0.1:8080"
    assert probed == ["http://127.0.0.1:8080"]

    probed.clear()
    monkeypatch.setattr(
        searxng,
        "probe_instance",
        lambda url, timeout=0: probed.append(url)
        or searxng.ProbeResult(url, "unreachable"),
    )
    result = searxng.discover_instance("http://192.168.1.20:8080")
    assert result.state == "unreachable"
    assert probed == ["http://192.168.1.20:8080"]


def test_discover_instance_surfaces_json_disabled(monkeypatch):
    states = {
        "http://127.0.0.1:8080": "port_in_use",
        "http://127.0.0.1:8888": "json_disabled",
    }
    monkeypatch.setattr(
        searxng,
        "probe_instance",
        lambda url, timeout=0: searxng.ProbeResult(
            url, states.get(url, "unreachable")
        ),
    )
    result = searxng.discover_instance("http://127.0.0.1:8080")
    assert result.state == "json_disabled"
    assert result.url == "http://127.0.0.1:8888"


def test_setup_status_discovers_port_but_respects_managed_url(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(searxng, "docker_available", lambda: False)
    probed = []

    def fake_probe(url, timeout=0):
        probed.append(url)
        if url == "http://127.0.0.1:8888":
            return searxng.ProbeResult(url, "ok")
        return searxng.ProbeResult(url, "unreachable")

    monkeypatch.setattr(searxng, "probe_instance", fake_probe)

    status = searxng.setup_status("http://127.0.0.1:8080")
    assert status.state == "ok"
    assert status.url == "http://127.0.0.1:8888"
    assert status.managed_installed is False

    searxng.write_managed_files(port=8080)
    probed.clear()
    status = searxng.setup_status("http://127.0.0.1:8080")
    assert status.state == "unreachable"
    assert status.url == "http://127.0.0.1:8080"
    assert status.managed_installed is True
    assert status.managed_url == "http://127.0.0.1:8080"
    assert probed == ["http://127.0.0.1:8080"]


def test_status_probe_persists_discovered_url(tmp_path, monkeypatch):
    from system_sl.chatbot import config as config_mod
    from system_sl.frontend.gui import main as main_mod

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    monkeypatch.setattr(
        config_mod, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )
    monkeypatch.setattr(
        config_mod.secure_storage, "set_secret", lambda *a, **k: None
    )
    monkeypatch.setattr(
        config_mod.secure_storage, "delete_secret", lambda *a, **k: None
    )
    config_mod.save_config(
        config_mod.ChatConfig(
            web_search_backend="searxng",
            searxng_url="http://127.0.0.1:8080",
        )
    )

    applied = []
    token = object()

    class _Window:
        _searxng_status_worker = token

        def sender(self):
            return token

        def _apply_searxng_status(self, status):
            applied.append(status)

    status = searxng.SetupStatus(
        url="http://127.0.0.1:8888",
        state="ok",
        docker=True,
    )
    main_mod.MainWindow._on_searxng_status_probed(_Window(), status)

    assert applied == [status]
    saved = config_mod.load_config(include_secret=False)
    assert saved.web_search_backend == "searxng"
    assert saved.searxng_url == "http://127.0.0.1:8888"


def test_search_marks_timeouts(monkeypatch):
    def fake_get(*args, **kwargs):
        raise requests.ReadTimeout("slow")

    monkeypatch.setattr(searxng.requests, "get", fake_get)
    with pytest.raises(searxng.SearxngSearchError) as err:
        searxng.search("q", "http://127.0.0.1:8888")
    assert err.value.connection_error is True
    assert err.value.timed_out is True


def test_loopback_search_bypasses_environment_proxies(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeResponse(200, {"results": []})

    monkeypatch.setattr(searxng.requests, "get", fake_get)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")

    searxng.search("q", "http://127.0.0.1:8888")
    assert calls[-1][1]["proxies"] == {"http": None, "https": None}

    searxng.search("q", "http://searx.example.com")
    assert "proxies" not in calls[-1][1]

    monkeypatch.delenv("HTTP_PROXY")
    searxng.search("q", "http://127.0.0.1:8888")
    assert "proxies" not in calls[-1][1]


def test_probe_instance_retries_slow_instance_and_reports_timeout(monkeypatch):
    calls = []

    def fake_search(query, base, max_results=5, timeout=0):
        calls.append((base, timeout))
        if len(calls) == 1:
            raise searxng.SearxngSearchError(
                "slow probe", connection_error=True, timed_out=True
            )
        return [{"title": "t", "url": "https://e", "content": "c"}]

    monkeypatch.setattr(searxng, "_root_looks_like_searxng", lambda base, timeout: True)
    monkeypatch.setattr(searxng, "search", fake_search)

    result = searxng.probe_instance("http://127.0.0.1:8888")
    assert result.state == "ok"
    assert calls[0][1] == searxng.PROBE_TIMEOUT_SECONDS
    assert calls[1][1] == searxng.SEARCH_TIMEOUT_SECONDS

    def always_timeout(*args, **kwargs):
        raise searxng.SearxngSearchError(
            "slow probe", connection_error=True, timed_out=True
        )

    monkeypatch.setattr(searxng, "search", always_timeout)
    result = searxng.probe_instance("http://127.0.0.1:8888")
    assert result.state == "timeout"
    assert "did not answer" in result.detail


def test_discover_instance_tries_loopback_host_variants(monkeypatch):
    probed = []

    def fake_probe(url, timeout=0):
        probed.append(url)
        if url == "http://localhost:8888":
            return searxng.ProbeResult(url, "ok")
        return searxng.ProbeResult(url, "unreachable")

    monkeypatch.setattr(searxng, "probe_instance", fake_probe)
    result = searxng.discover_instance("http://127.0.0.1:8080")
    assert result.state == "ok"
    assert result.url == "http://localhost:8888"

    candidates = searxng._candidate_urls("http://127.0.0.1:8080")
    assert "http://localhost:8888" in candidates
    assert "http://[::1]:8080" in candidates
    assert "http://[::1]:8888" in candidates


def test_discover_instance_keeps_slow_instance_instead_of_install(monkeypatch):
    def fake_probe(url, timeout=0):
        if url == "http://127.0.0.1:8888":
            return searxng.ProbeResult(url, "timeout", "slow instance")
        return searxng.ProbeResult(url, "unreachable")

    monkeypatch.setattr(searxng, "probe_instance", fake_probe)
    result = searxng.discover_instance("http://127.0.0.1:8080")
    assert result.state == "timeout"
    assert result.url == "http://127.0.0.1:8888"
