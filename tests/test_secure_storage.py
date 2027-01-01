"""Concurrency guarantees for secure_storage memoization.

The keyring probe and the secret cache are filled under locks: without
them, threads racing at start-up each ran their own probe/read, and on a
locked keyring each one produced its own unlock prompt.
"""

import threading
import time

import pytest

from system_sl.utils import secure_storage


@pytest.fixture(autouse=True)
def _reset_memoization(monkeypatch):
    monkeypatch.setattr(secure_storage, "_keyring_ready", None)
    secure_storage._secret_cache.clear()
    yield
    secure_storage._secret_cache.clear()
    secure_storage._keyring_ready = None


def _run_concurrently(fn, n=8):
    barrier = threading.Barrier(n)
    results = []

    def worker():
        barrier.wait(timeout=10)
        results.append(fn())

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not any(thread.is_alive() for thread in threads)
    return results


def test_keyring_probe_runs_once_under_concurrency(monkeypatch):
    calls = []

    def slow_probe():
        calls.append(1)
        time.sleep(0.05)
        return False

    monkeypatch.setattr(secure_storage, "_probe_keyring", slow_probe)
    results = _run_concurrently(secure_storage._keyring_available)
    assert results == [False] * 8
    assert len(calls) == 1


def test_get_secret_reads_once_under_concurrency(monkeypatch):
    calls = []

    def slow_read(name):
        calls.append(name)
        time.sleep(0.05)
        return "value"

    monkeypatch.setattr(secure_storage, "_read_secret", slow_read)
    results = _run_concurrently(lambda: secure_storage.get_secret("llm-api-key"))
    assert results == ["value"] * 8
    assert calls == ["llm-api-key"]
