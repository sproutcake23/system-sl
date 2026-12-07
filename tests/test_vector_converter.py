"""Tests for the shared SentenceTransformer loader."""

from __future__ import annotations

import sys
import threading
import types

import pytest

import system_sl.core.vector_converter as vc


def _install_fake(monkeypatch, constructor) -> None:
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=constructor),
    )
    monkeypatch.setattr(vc, "model_source", lambda: "fake-model")
    monkeypatch.setattr(vc.Setup, "_st_model", None)


def test_shared_model_loads_once_across_threads(monkeypatch):
    constructions = []

    class FakeSentenceTransformer:
        def __init__(self, source):
            constructions.append(source)
            # Widen the race window: without the lock every thread gets here.
            threading.Event().wait(0.05)

    _install_fake(monkeypatch, FakeSentenceTransformer)

    results = []

    def load():
        results.append(vc.get_shared_model())

    threads = [threading.Thread(target=load) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(constructions) == 1
    assert len(results) == 4
    assert all(result is results[0] for result in results)


def test_failed_load_leaves_model_unset(monkeypatch):
    class BrokenSentenceTransformer:
        def __init__(self, source):
            raise RuntimeError("no model")

    _install_fake(monkeypatch, BrokenSentenceTransformer)

    with pytest.raises(RuntimeError):
        vc.get_shared_model()
    assert vc.Setup._st_model is None

    # A later call retries instead of returning a half-built model.
    with pytest.raises(RuntimeError):
        vc.get_shared_model()
