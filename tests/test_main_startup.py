"""Startup splash and embedding-model warm-up."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import system_sl.core.vector_converter as vc  # noqa: E402
from system_sl.frontend.gui import main as gui_main  # noqa: E402


def test_make_splash_is_none_offscreen(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert gui_main._make_splash() is None


def test_warmup_worker_reports_success(monkeypatch):
    monkeypatch.setattr(vc, "get_shared_model", lambda: object())
    worker = gui_main._ModelWarmupWorker()
    done = []
    worker.finished.connect(lambda: done.append(True))
    worker.failed.connect(lambda message: done.append(message))

    worker.run()

    assert done == [True]


def test_warmup_worker_reports_failure(monkeypatch):
    def boom():
        raise RuntimeError("no model")

    monkeypatch.setattr(vc, "get_shared_model", boom)
    worker = gui_main._ModelWarmupWorker()
    failures = []
    worker.failed.connect(failures.append)
    worker.finished.connect(lambda: failures.append("finished"))

    worker.run()

    assert failures
    assert "no model" in failures[0]
