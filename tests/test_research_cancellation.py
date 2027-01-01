"""Deep Research cancellation/progress wiring: turn context -> tool -> runner."""

import os
import sys
import threading
import time
from dataclasses import dataclass

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@dataclass
class _Config:
    deep_research_enabled: bool = True
    research_browser_executable: str = ""
    web_search_enabled: bool = False


def test_turn_cancellation_roundtrip():
    from system_sl.chatbot.system import (
        clear_turn_cancellation,
        get_turn_cancellation,
        set_turn_cancellation,
    )

    event = threading.Event()
    progress = lambda payload: None
    try:
        set_turn_cancellation(event, progress)
        got_event, got_progress = get_turn_cancellation()
        assert got_event is event
        assert got_progress is progress
    finally:
        clear_turn_cancellation()
    assert get_turn_cancellation() == (None, None)


def test_deep_research_tool_passes_cancel_and_progress(monkeypatch):
    from system_sl.chatbot import system as system_mod

    captured = {}

    def fake_run(target, **kwargs):
        captured["target"] = target
        captured.update(kwargs)
        return "pack"

    monkeypatch.setattr(system_mod, "run_deep_research", fake_run)
    monkeypatch.setattr(system_mod, "load_config", lambda: _Config())

    event = threading.Event()
    progress = lambda payload: None
    system_mod.set_turn_cancellation(event, progress)
    try:
        out = system_mod.deep_research.invoke({"query_or_url": "https://example.com/"})
    finally:
        system_mod.clear_turn_cancellation()

    assert out == "pack"
    assert captured["cancel_event"] is event
    assert captured["progress_cb"] is progress


def test_runner_honours_preset_cancel_event(monkeypatch):
    from system_sl.chatbot import deep_research as runner

    monkeypatch.setattr(
        runner,
        "worker_argv",
        lambda: [sys.executable, "-m", "system_sl.research.worker"],
    )
    event = threading.Event()
    event.set()
    started = time.monotonic()
    out = runner.run_deep_research(
        "https://example.com/", timeout_s=60, cancel_event=event, config=_Config()
    )
    assert "cancelled" in out
    assert time.monotonic() - started < 30


class _Usage:
    def as_dict(self):
        return {}


class _StubSession:
    llm = None
    last_context_tokens = 0

    def __init__(self):
        self.last_usage = _Usage()
        self.captured = {}

    def stream_turn(self, msg, **kwargs):
        self.captured = kwargs
        yield from ()
        return


def test_chat_worker_wires_cancel_event():
    from PySide6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])
    from system_sl.frontend.gui.chat_panel import _ChatWorker

    session = _StubSession()
    worker = _ChatWorker(session, "hello")
    worker.run()
    assert session.captured["cancel_event"] is worker._cancel_event
    assert callable(session.captured["progress_cb"])
    assert not worker._cancel_event.is_set()
    worker.cancel()
    assert worker._cancel_event.is_set()