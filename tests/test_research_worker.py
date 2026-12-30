"""Research worker: static BFS engine, engine selection, capability report."""

import asyncio

from system_sl.research import worker
from system_sl.research.page_fetch import FetchedPage

ROUTES = {
    "https://example.com/": FetchedPage(
        url="https://example.com/",
        final_url="https://example.com/",
        title="Home",
        text="home page text",
        links=(
            "https://example.com/docs",
            "https://example.com/docs",  # duplicate must be de-duplicated
            "https://other.example/elsewhere",  # external must be excluded
        ),
    ),
    "https://example.com/docs": FetchedPage(
        url="https://example.com/docs",
        final_url="https://example.com/docs",
        title="Docs",
        text="docs page text",
        links=("https://example.com/deep",),
    ),
    "https://example.com/deep": FetchedPage(
        url="https://example.com/deep",
        final_url="https://example.com/deep",
        title="Deep",
        text="deep page text that depth limits should exclude at depth 1",
    ),
}


def _fake_fetch(url, **kwargs):
    return ROUTES[url]


def test_static_bfs_same_domain_depth_and_dedupe(monkeypatch):
    monkeypatch.setattr(worker, "fetch_page", _fake_fetch)
    monkeypatch.setattr(worker, "is_public_url_bounded", lambda url: True)
    job = {
        "seeds": ["https://example.com/"],
        "engine": "static",
        "max_depth": 1,
        "max_pages": 10,
        "timeout_s": 30,
    }
    result = asyncio.run(worker.run_job(job, progress=lambda payload: None))
    urls = [page["url"] for page in result["pages"]]
    assert result["engine"] == "static"
    assert urls == ["https://example.com/", "https://example.com/docs"]


def test_static_bfs_respects_max_pages(monkeypatch):
    monkeypatch.setattr(worker, "fetch_page", _fake_fetch)
    monkeypatch.setattr(worker, "is_public_url_bounded", lambda url: True)
    job = {
        "seeds": ["https://example.com/"],
        "engine": "static",
        "max_depth": 3,
        "max_pages": 2,
        "timeout_s": 30,
    }
    result = asyncio.run(worker.run_job(job, progress=lambda payload: None))
    assert len(result["pages"]) == 2


def test_private_seed_is_skipped(monkeypatch):
    monkeypatch.setattr(worker, "fetch_page", _fake_fetch)
    monkeypatch.setattr(
        worker, "is_public_url_bounded", lambda url: "127.0.0.1" not in url
    )
    job = {
        "seeds": ["http://127.0.0.1/secret"],
        "engine": "static",
        "max_depth": 1,
        "max_pages": 5,
        "timeout_s": 30,
    }
    result = asyncio.run(worker.run_job(job, progress=lambda payload: None))
    assert result["pages"] == []


def test_engine_selection_uses_spider_when_available(monkeypatch):
    monkeypatch.setattr(worker.importlib.util, "find_spec", lambda name: object() if name == "spider_rs" else None)
    job = {
        "engine": "auto",
        "browser": {"kind": "executable", "executable_path": "/usr/bin/chromium", "label": "x"},
    }
    assert worker.select_engine(job) == "spider"
    assert worker.select_engine({"engine": "static"}) == "static"
    # Legacy job files that still name the retired engines fall back to auto.
    assert worker.select_engine({"engine": "crawl4ai"}) == "spider"
    assert worker.select_engine({"engine": "playwright"}) == "spider"


def test_engine_selection_falls_back_to_static_without_spider(monkeypatch):
    monkeypatch.setattr(worker.importlib.util, "find_spec", lambda name: None)
    assert worker.select_engine({"engine": "auto"}) == "static"
    assert worker.select_engine({"engine": "spider"}) == "static"


def test_capability_report_shape():
    report = worker.capability_report()
    assert set(report) >= {"python", "spider_rs", "browser", "browser_executable"}
    assert report["python"]

def test_clear_loader_path_env_removes_library_paths(monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/bundle/_internal")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/bundle/_internal")
    worker._clear_loader_path_env()
    import os

    assert "LD_LIBRARY_PATH" not in os.environ
    assert "DYLD_LIBRARY_PATH" not in os.environ
