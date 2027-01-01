"""Local-model config/service, knowledge scheduling config, CLI and settings."""

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from system_sl.chatbot import local_model_config  # noqa: E402
from system_sl.knowledge import config as knowledge_config  # noqa: E402


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        local_model_config, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )
    monkeypatch.setattr(
        knowledge_config, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )
    return QApplication.instance() or QApplication([])


def _pump(application, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        application.processEvents()
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# Local model config
# ---------------------------------------------------------------------------

def test_local_model_defaults_unconfigured(app):
    cfg = local_model_config.load_local_model_config()
    assert cfg.provider == ""
    assert cfg.configured is False
    assert cfg.model_key == "qwen3-0.6b-q8_0"


def test_local_model_save_load_and_loopback_validation(app):
    cfg = local_model_config.LocalModelConfig(
        provider="lmstudio",
        base_url="http://localhost:1234/v1",
        model="qwen-model",
    )
    local_model_config.save_local_model_config(cfg)
    loaded = local_model_config.load_local_model_config()
    assert loaded.provider == "lmstudio"
    assert loaded.model == "qwen-model"

    bad = local_model_config.LocalModelConfig(
        provider="endpoint",
        base_url="https://openrouter.ai/api/v1",
        model="some-model",
    )
    assert bad.validate()
    with pytest.raises(ValueError):
        local_model_config.save_local_model_config(bad)


def test_managed_config_needs_no_endpoint(app):
    cfg = local_model_config.LocalModelConfig(provider="managed")
    assert cfg.configured is True
    local_model_config.save_local_model_config(cfg)
    assert local_model_config.load_local_model_config().provider == "managed"


def test_detect_local_models_groups_by_server(app, monkeypatch):
    from system_sl.chatbot import config as chat_config
    from system_sl.services import local_model_service

    monkeypatch.setattr(
        chat_config,
        "discover_lm_studio_models",
        lambda base_url: [("🖥️ alpha", "alpha")],
    )
    monkeypatch.setattr(
        chat_config,
        "discover_ollama_models",
        lambda base_url: [("🦙 beta", "beta:latest")],
    )
    found = local_model_service.detect_local_models()
    by_provider = {item["provider"]: item for item in found}
    assert by_provider["lmstudio"]["model"] == "alpha"
    assert by_provider["lmstudio"]["base_url"].endswith(":1234/v1")
    assert by_provider["ollama"]["model"] == "beta:latest"
    assert by_provider["ollama"]["base_url"].endswith(":11434/v1")


def test_probe_rejects_remote_endpoints(app):
    from system_sl.services.local_model_service import probe_endpoint

    assert probe_endpoint("https://openrouter.ai/api/v1") is False


def test_service_without_config_is_unavailable(app):
    from system_sl.services.local_model_service import (
        LocalModelUnavailable,
        LocalModelService,
    )

    with pytest.raises(LocalModelUnavailable):
        LocalModelService().resolve_endpoint()


def test_extract_archive_accepts_part_suffix(tmp_path):
    """ensure_installed() extracts the in-progress "<file>.part" download."""
    import tarfile

    from system_sl.services import llama_server_installer

    inner = tmp_path / "llama-server"
    inner.write_bytes(b"#!/bin/sh\n")
    archive = tmp_path / "llama-bin-ubuntu-x64.tar.gz.part"  # as named during download
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(inner, arcname="llama-server")

    dest = tmp_path / "out"
    llama_server_installer._extract_archive(archive, dest)
    assert (dest / "llama-server").read_bytes() == b"#!/bin/sh\n"


def test_ensure_llama_server_adapts_progress_callback(monkeypatch):
    """The dialog passes a one-arg (message) callback; the installer reports (done, total)."""
    from system_sl.services import llama_server_installer, local_llm

    monkeypatch.setattr(local_llm, "find_llama_server", lambda: None)
    captured = {}

    def fake_ensure_installed(*, progress_cb=None, cancel_event=None, manifest=None):
        captured["cb"] = progress_cb
        if progress_cb:
            progress_cb(2 * 1024 * 1024, 4 * 1024 * 1024)  # bytes-style, as download() does
        return "/fake/llama-server"

    monkeypatch.setattr(
        llama_server_installer, "ensure_installed", fake_ensure_installed
    )

    messages = []
    url = local_llm.ensure_llama_server(progress_cb=messages.append)
    assert url == "/fake/llama-server"
    assert messages == ["Downloading llama-server (2 / 4 MB)…"]


def test_pinned_manifests():
    from system_sl.services import llama_server_installer, model_installer

    asset = model_installer.asset_for()
    assert asset["key"] == "qwen3-0.6b-q8_0"
    assert asset["filename"] == "Qwen3-0.6B-Q8_0.gguf"
    assert asset["size"] == 639446688
    assert len(asset["sha256"]) == 64 and set(asset["sha256"]) <= set("0123456789abcdef")

    assert llama_server_installer.platform_key("Linux", "x86_64") == "linux_x86_64"
    assert llama_server_installer.platform_key("Windows", "AMD64") == "windows_x86_64"
    assert llama_server_installer.platform_key("Linux", "aarch64") is None
    binary = llama_server_installer.asset_for_platform()
    assert binary["sha256"] and binary["download_url"].startswith("https://")


# ---------------------------------------------------------------------------
# Knowledge config / scheduler
# ---------------------------------------------------------------------------

def test_knowledge_config_defaults_off_six_hours(app):
    cfg = knowledge_config.load_knowledge_config()
    assert cfg.enabled is False
    assert cfg.interval_hours == 6
    assert cfg.is_due() is False


def test_knowledge_due_and_window(app):
    cfg = knowledge_config.KnowledgeConfig(enabled=True, interval_hours=6)
    assert cfg.is_due(now_ts=1000) is True
    start, end = cfg.run_window(now_ts=100_000)
    assert end - start == 24 * 3600  # first run lookback

    cfg.record_run(100_000, {"notes_written": 2})
    assert cfg.is_due(now_ts=100_000 + 5 * 3600) is False
    assert cfg.is_due(now_ts=100_000 + 6 * 3600) is True
    start, _end = cfg.run_window(now_ts=100_000 + 6 * 3600)
    assert start == 100_000 - 60  # overlap window


def test_scheduler_runs_once_and_records(app):
    from system_sl.services.knowledge_scheduler import KnowledgeScheduler

    cfg = knowledge_config.load_knowledge_config()
    cfg.enabled = True
    knowledge_config.save_knowledge_config(cfg)

    calls = []

    def fake_process(cancel_event):
        calls.append(1)
        return {
            "considered": 2,
            "notes_written": ["a.md"],
            "skipped": 1,
            "failed": [],
            "index_path": "index.md",
        }

    scheduler = KnowledgeScheduler(process_fn=fake_process)
    finished = []
    scheduler.finished.connect(finished.append)
    try:
        assert scheduler.start_run(manual=True) is True
        _pump(app, 2)
        assert finished, "scheduler never emitted finished"
        assert calls == [1]
        saved = knowledge_config.load_knowledge_config()
        assert saved.last_run_at is not None
        assert saved.last_status["notes_written"] == 1
    finally:
        scheduler.stop()


def test_scheduler_blocks_overlap(app):
    from system_sl.services.knowledge_scheduler import KnowledgeScheduler

    release = threading.Event()

    def blocking(cancel_event):
        release.wait(5)
        return {"considered": 0, "notes_written": [], "skipped": 0, "failed": []}

    scheduler = KnowledgeScheduler(process_fn=blocking)
    try:
        assert scheduler.start_run(manual=True) is True
        assert scheduler.start_run(manual=True) is False
    finally:
        release.set()
        scheduler.stop()


# ---------------------------------------------------------------------------
# CLI + settings pages
# ---------------------------------------------------------------------------

def test_process_links_cli_strips_dispatch_flag(app, monkeypatch):
    from system_sl.knowledge import cli, pipeline

    captured = {}

    def fake_process(**kwargs):
        captured.update(kwargs)
        return {"considered": 0}

    monkeypatch.setattr(pipeline, "process_links", fake_process)
    rc = cli.main(["system-sl", "--process-links", "--hours", "2", "--max-links", "3"])
    assert rc == 0
    assert captured["max_links"] == 3
    assert captured["end_ts"] - captured["start_ts"] == 2 * 3600


def test_knowledge_settings_page_defaults_and_save(app):
    from system_sl.frontend.gui.knowledge_settings import KnowledgeSettingsPage

    page = KnowledgeSettingsPage()
    assert page.enabled_check.isChecked() is False
    assert page.interval_spin.value() == 6
    page.enabled_check.setChecked(True)
    page.interval_spin.setValue(12)
    page._on_save()
    saved = knowledge_config.load_knowledge_config()
    assert saved.enabled is True
    assert saved.interval_hours == 12


def test_local_model_settings_page_shows_unconfigured(app, tmp_path):
    from system_sl.frontend.gui.local_model_settings import LocalModelSettingsPage

    page = LocalModelSettingsPage()
    assert page.status_label.text() == "Checking local model status…"
    _pump(app, 0.5)
    assert "No local model configured yet" in page.status_label.text()


def test_settings_window_has_knowledge_and_local_model_tabs(app):
    from PySide6.QtWidgets import QWidget

    from system_sl.frontend.gui.settings_window import AppSettingsDialog

    dialog = AppSettingsDialog(QWidget())
    labels = [
        dialog.pane.tabs.tabText(i) for i in range(dialog.pane.tabs.count())
    ]
    assert "Knowledge" in labels
    assert "Local Model" in labels
    assert "Notifications" in labels
    assert "News" in labels
    assert "Goals" not in labels
    assert dialog.pane.tabs.count() == 6
