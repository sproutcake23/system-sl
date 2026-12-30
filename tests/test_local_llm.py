"""Managed llama-server lifecycle: 503 readiness polling and cleanup."""

import json
import urllib.error

import pytest

from system_sl.services import local_llm


class _FakeResponse:
    def __init__(self, status, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeProcess:
    def __init__(self):
        self.returncode = None
        self.polls = 0
        self.terminated = False

    def poll(self):
        self.polls += 1
        return self.returncode

    def wait(self, timeout=None):
        return 0


def test_find_llama_server_honours_override(tmp_path, monkeypatch):
    fake = tmp_path / "llama-server"
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setenv("SYSTEM_SL_LLAMA_SERVER", str(fake))
    assert local_llm.find_llama_server() == str(fake)
    monkeypatch.setenv("SYSTEM_SL_LLAMA_SERVER", str(tmp_path / "missing"))
    assert local_llm.find_llama_server() is None


def test_wait_ready_ignores_503_until_real_200(tmp_path, monkeypatch):
    model = tmp_path / "model.gguf"
    model.write_bytes(b"gguf")
    fake = _FakeProcess()
    calls = {"n": 0}

    def fake_popen(cmd, **kwargs):
        assert "--reasoning" in cmd and "off" in cmd
        assert "--no-webui" in cmd
        assert str(model) in cmd
        return fake

    def fake_urlopen(url, timeout=1):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.HTTPError(url, 503, "Loading model", {}, None)
        return _FakeResponse(200, json.dumps({"models": []}).encode())

    monkeypatch.setattr(local_llm.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(local_llm.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(local_llm.time, "sleep", lambda _s: None)
    monkeypatch.setattr(local_llm, "_terminate", lambda proc: setattr(proc, "terminated", True))

    server = local_llm.LocalLLMServer(model, executable="/usr/bin/llama-server", port=18099)
    server.start()
    assert server.base_url == "http://127.0.0.1:18099/v1"
    assert calls["n"] == 3
    server.stop()
    assert fake.terminated is True


def test_start_fails_cleanly_when_server_exits(tmp_path, monkeypatch):
    model = tmp_path / "model.gguf"
    model.write_bytes(b"gguf")
    fake = _FakeProcess()
    fake.returncode = 1
    monkeypatch.setattr(local_llm.subprocess, "Popen", lambda *_a, **_k: fake)
    with pytest.raises(local_llm.LocalLLMError, match="exited"):
        local_llm.LocalLLMServer(model, executable="/usr/bin/llama-server").start()


def test_resolve_local_endpoint_adapts_download_progress(tmp_path, monkeypatch):
    from system_sl.services import model_installer

    class Config:
        base_url = None
        system_model = ""

    model = tmp_path / "model.gguf"
    model.write_bytes(b"gguf")
    monkeypatch.setattr(model_installer, "asset_for", lambda *_a, **_k: {"key": "test", "context_size": 4096})

    def fake_ensure(*_a, **kwargs):
        kwargs["progress_cb"](1024 * 1024, 2 * 1024 * 1024)
        return model

    monkeypatch.setattr(model_installer, "ensure_installed", fake_ensure)
    monkeypatch.setattr(local_llm, "find_llama_server", lambda: "/usr/bin/llama-server")
    messages = []

    class FakeServer:
        base_url = "http://127.0.0.1:18099/v1"

        def __init__(self, *args, **kwargs):
            pass

        def start(self, **kwargs):
            return self

        def stop(self):
            pass

    monkeypatch.setattr(local_llm, "LocalLLMServer", FakeServer)
    url, name, server = local_llm.resolve_local_endpoint(
        Config(), allow_download=True, progress_cb=messages.append
    )
    assert url.startswith("http://127.0.0.1:")
    assert name == "test"
    assert isinstance(server, FakeServer)
    assert any("Downloading local LLM" in m and "MB" in m for m in messages)


def test_resolve_local_endpoint_refuses_remote(monkeypatch):
    class Config:
        base_url = "https://api.remote.invalid/v1"
        system_model = "big"

    with pytest.raises(local_llm.LocalLLMError, match="download"):
        local_llm.resolve_local_endpoint(Config(), allow_download=False)

    class LocalConfig:
        base_url = "http://127.0.0.1:11434/v1"
        system_model = "lfm3"

    url, model, owned = local_llm.resolve_local_endpoint(LocalConfig())
    assert (url, model, owned) == ("http://127.0.0.1:11434/v1", "lfm3", None)
