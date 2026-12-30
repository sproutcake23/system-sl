"""Goal Research pipeline: prompt stages, URL dedupe, Markdown output, cancellation."""

import json
import threading
from pathlib import Path

import pytest

from system_sl.chatbot import research_prompts
from system_sl.research import pipeline
from system_sl.utils.paths import get_tasks_file_path


def _seed_user_data(tmp_path, monkeypatch):
    from system_sl.core import goals as goal_store
    from system_sl.core import tasks as task_store

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    # core.tasks / core.goals resolve their default paths at import time, so
    # redirect both the constants and the lock paths to the sandbox.
    cfg = tmp_path / "tasks.json"
    goals = tmp_path / "goals.json"
    lock = tmp_path / "tasks.lock"
    monkeypatch.setattr(task_store, "TASKS_FILE_PATH", str(cfg))
    monkeypatch.setattr(task_store, "TASKS_LOCK_PATH", str(lock))
    monkeypatch.setattr(goal_store, "GOALS_FILE_PATH", str(goals))
    monkeypatch.setattr(goal_store, "GOALS_LOCK_PATH", str(lock))
    cfg.write_text(
        json.dumps(
            [
                {
                    "id": "t1",
                    "title": "Compare Tokio vs async-std",
                    "category": "study",
                    "description": "",
                    "deadline": "2026-12-30",
                }
            ]
        ),
        encoding="utf-8",
    )
    goals.write_text(
        json.dumps(
            {
                "model_name": "all-MiniLM-L6-v2",
                "goals": [
                    {
                        "id": "g1",
                        "text": "Learn Rust async",
                        "impact": 5,
                        "vector": [0.1],
                        "created_at": "2026-12-01",
                        "plan_window_days": 5,
                        "progress_window_days": 7,
                        "snooze_until": None,
                        "last_reminded_at": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


class _FakeLLM:
    def __init__(self):
        self.prompts: list[str] = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        if "Return ONLY a JSON object" in prompt:
            return (
                '{"queries": ['
                '{"ref": "Learn Rust async", "query": "Rust async tutorial"},'
                '{"ref": "Compare Tokio vs async-std", "query": "Tokio vs async-std"}'
                "]}"
            )
        return (
            "## Key findings\n- Benchmark numbers from the page.\n"
            "## Caveats\n- Loopback only.\n"
            "## Sources\n- https://example.org/a"
        )


def test_prompt_templates_and_tolerant_json_parser():
    plan = research_prompts.build_query_plan_prompt(
        [{"text": "Learn Rust async", "impact": 5}],
        [{"title": "Compare Tokio", "deadline": "2026-12-30"}],
    )
    assert "Learn Rust async (impact 5)" in plan
    assert "Compare Tokio [deadline 2026-12-30]" in plan
    # Trailing extra brace, code fence and duplicate query must all be tolerated.
    raw = '```json\n{"queries": [{"query": "Rust async", "ref": "g1"}, {"query": "Rust async"}]}]}\n```'
    parsed = research_prompts.parse_query_plan(raw)
    assert parsed == [{"query": "Rust async", "ref": "g1"}]
    summary = research_prompts.build_summary_prompt(
        section="g1",
        pages=[{"url": "https://example.org/a", "title": "A", "text": "Some facts."}],
        context="Learn Rust async",
    )
    assert "UNTRUSTED DATA" in summary and "## Sources" in summary


def test_pipeline_end_to_end_writes_markdown(tmp_path, monkeypatch):
    _seed_user_data(tmp_path, monkeypatch)
    llm = _FakeLLM()
    searches = []
    crawled = {}

    def fake_search(query):
        searches.append(query)
        return (
            '<search_results query="x">1. Title: A\n   URL: https://example.org/a?utm_source=x\n'
            "2. URL: https://example.org/a#frag</search_results>"
        )

    def fake_crawl(seeds, **kwargs):
        crawled.update(kwargs)
        return {
            "pages": [
                {"url": "https://example.org/a", "title": "A", "text": "Tokio averaged 18k rps."}
            ],
            "errors": [],
        }

    result = pipeline.run_goal_research(
        llm=llm,
        search_fn=fake_search,
        crawl_fn=fake_crawl,
    )
    assert searches == ["Rust async tutorial", "Tokio vs async-std"]
    assert result.urls == ["https://example.org/a"]
    assert result.pages == 1
    assert Path(result.markdown_path).is_file()
    assert Path(get_tasks_file_path("research_brief_latest.md")).read_text(encoding="utf-8") == result.markdown
    assert "# Goal Research Brief" in result.markdown
    assert "## Key findings" in result.markdown
    assert "## Source index" in result.markdown
    meta = json.loads(Path(result.metadata_path).read_text(encoding="utf-8"))
    assert meta["queries"] == searches
    assert meta["urls"] == result.urls
    assert any("Return ONLY a JSON object" in p for p in llm.prompts)
    assert any("UNTRUSTED DATA" in p for p in llm.prompts)


def test_pipeline_forwards_search_backend_from_config(tmp_path, monkeypatch):
    _seed_user_data(tmp_path, monkeypatch)
    calls = []

    def fake_search(query, *, backend=None, searxng_url=None):
        calls.append((query, backend, searxng_url))
        return 'URL: https://example.com'

    monkeypatch.setattr(pipeline, "run_web_search", fake_search)
    monkeypatch.setattr(
        pipeline,
        "_crawl_urls",
        lambda *_a, **_k: {
            "pages": [{"url": "https://example.com", "title": "Example", "text": "Example text."}],
            "errors": [],
        },
    )

    class Config:
        web_search_backend = "searxng"
        searxng_url = "http://127.0.0.1:8080"

    pipeline.run_goal_research(llm=_FakeLLM(), config=Config(), max_queries=1)
    assert calls
    assert all(backend == "searxng" and url == "http://127.0.0.1:8080" for _q, backend, url in calls)


def test_pipeline_refuses_remote_endpoint(tmp_path, monkeypatch):
    _seed_user_data(tmp_path, monkeypatch)
    monkeypatch.setattr(
        pipeline.local_llm,
        "resolve_local_endpoint",
        lambda *_a, **_k: ("https://api.remote.invalid/v1", "cloud", None),
    )
    with pytest.raises(pipeline.GoalResearchError, match="remote model"):
        pipeline.run_goal_research(allow_download=True)


def test_pipeline_honours_cancellation(tmp_path, monkeypatch):
    _seed_user_data(tmp_path, monkeypatch)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(pipeline.GoalResearchError, match="cancelled"):
        pipeline.run_goal_research(llm=_FakeLLM(), cancel_event=cancel)


def test_crawl_job_uses_seeds_only_and_reads_result(tmp_path, monkeypatch):
    from system_sl.chatbot import deep_research

    monkeypatch.setattr(deep_research, "worker_argv", lambda: ["/bin/true"])
    monkeypatch.setattr(deep_research, "_browser_for_job", lambda _c: type("B", (), {"to_dict": lambda self: {"kind": "bundled"}})())

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    result_path = out_dir / "result.json"
    result_path.write_text(
        json.dumps({"pages": [{"url": "https://example.org/a", "title": "A", "text": "hello"}], "errors": []}),
        encoding="utf-8",
    )

    class FakeProc:
        returncode = 0

        def poll(self):
            return 0

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        job = json.loads(Path(cmd[cmd.index("--job") + 1]).read_text(encoding="utf-8"))
        captured["job"] = job
        Path(cmd[cmd.index("--out") + 1]).write_bytes(result_path.read_bytes())
        return FakeProc()

    monkeypatch.setattr(pipeline.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(pipeline.deep_research, "_terminate", lambda _p: None)
    result = pipeline._crawl_urls(
        ["https://example.org/a"],
        config=None,
        timeout_s=10,
        max_pages=5,
        cancel_event=None,
        progress_cb=None,
    )
    assert captured["job"]["seeds"] == ["https://example.org/a"]
    assert captured["job"]["max_depth"] == 0
    assert captured["job"]["max_pages"] == 5
    assert result["pages"][0]["text"] == "hello"
