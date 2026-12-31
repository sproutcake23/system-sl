"""LangGraph task-description enrichment: routing, branches, storage, guards."""

import json
import threading
from types import SimpleNamespace

import system_sl.core.tasks as tasks
from system_sl.chatbot import task_enrichment as te


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "TASKS_FILE_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(tasks, "TASK_ORDER_FILE_PATH", str(tmp_path / "task_order.json"))
    monkeypatch.setattr(
        tasks, "COMPLETED_TASKS_FILE_PATH", str(tmp_path / "completed_tasks.json")
    )
    monkeypatch.setattr(tasks, "TASKS_LOCK_PATH", str(tmp_path / "tasks.lock"))
    monkeypatch.setattr(te, "get_tasks_file_path", lambda name: str(tmp_path / name))


class FakeLLM:
    def __init__(self, route: str, summary: str):
        self.route = route
        self.summary = summary
        self.prompts: list[str] = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        if "needs_web" in prompt and "Return ONLY a JSON object" in prompt:
            return self.route
        return self.summary


def _add_task(title="Compare Tokio vs async-std for a small HTTP service", description=""):
    tasks.add_tasks("study", title, description=description)
    return tasks.load_tasks()[0]


def test_web_branch_searches_summarizes_and_persists(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task()
    route = '{"needs_web": true, "queries": ["tokio vs async-std benchmark"]}'
    summary = (
        "Tokio and async-std are Rust async runtimes; benchmark pages compare "
        "throughput and p99 latency for small HTTP services."
    )
    llm = FakeLLM(route, summary)
    searches = []

    def fake_search(query):
        searches.append(query)
        return (
            '<search_results query="x">1. Title: Bench\n'
            "URL: https://example.com/tokio-async\nSnippet: Tokio 18k rps</search_results>"
        )

    outcome = te.enrich_task_description(
        task["id"], task["title"], goal_text="Learn Rust async",
        llm=llm, search_fn=fake_search,
    )

    assert outcome.status == "enriched"
    assert outcome.needs_web is True
    assert searches == ["tokio vs async-std benchmark"]
    assert outcome.sources == ["https://example.com/tokio-async"]
    assert outcome.description == summary

    stored = tasks.load_tasks()[0]
    assert stored["description"] == summary

    meta = json.loads((tmp_path / "task_enrichments.json").read_text())
    entry = meta["entries"][task["id"]]
    assert entry["needs_web"] is True
    assert entry["sources"] == ["https://example.com/tokio-async"]
    assert entry["model"] == "injected model"


def test_direct_branch_skips_search(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task("Revise IAM policies from my notes")
    llm = FakeLLM(
        '{"needs_web": false, "queries": []}',
        "Review existing IAM notes and tighten roles before the exam.",
    )

    def boom_search(_q):
        raise AssertionError("search must not run on the direct branch")

    outcome = te.enrich_task_description(
        task["id"], task["title"], llm=llm, search_fn=boom_search
    )
    assert outcome.status == "enriched"
    assert outcome.needs_web is False
    assert outcome.sources == []
    assert tasks.load_tasks()[0]["description"].startswith("Review existing IAM")


def test_malformed_router_falls_back_to_direct(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task("Organize desktop folders")
    llm = FakeLLM("I think maybe no web??", "Tidy files into project and archive folders.")
    outcome = te.enrich_task_description(
        task["id"], task["title"], llm=llm, search_fn=lambda q: ""
    )
    assert outcome.status == "enriched"
    assert outcome.needs_web is False
    assert "Tidy files" in outcome.description


def test_existing_description_is_never_overwritten(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task(description="Player wrote this themselves.")
    llm = FakeLLM('{"needs_web": true, "queries": ["x"]}', "AI text")
    outcome = te.enrich_task_description(
        task["id"], task["title"], llm=llm, search_fn=lambda q: ""
    )
    assert outcome.status == "skipped_has_description"
    assert tasks.load_tasks()[0]["description"] == "Player wrote this themselves."
    assert llm.prompts == []


def test_disabled_config_without_llm_is_noop(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task()
    config = SimpleNamespace(task_enrichment_enabled=False)
    outcome = te.enrich_task_description(
        task["id"], task["title"], config=config
    )
    assert outcome.status == "disabled"
    assert tasks.load_tasks()[0]["description"] == ""


def test_enabled_without_local_model_fails_without_remote_fallback(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    from system_sl.chatbot import local_model_config

    monkeypatch.setattr(
        local_model_config, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )
    task = _add_task()
    config = SimpleNamespace(
        task_enrichment_enabled=True,
        web_search_backend="ddgs",
        searxng_url="",
        system_model="openrouter-model",
        base_url="https://openrouter.ai/api/v1",
        provider="openai",
    )
    outcome = te.enrich_task_description(
        task["id"], task["title"], config=config, search_fn=lambda q: ""
    )
    assert outcome.status == "failed"
    assert "local model" in (outcome.error or "").lower()
    assert tasks.load_tasks()[0]["description"] == ""


def test_cancelled_event_short_circuits(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task()
    event = threading.Event()
    event.set()
    outcome = te.enrich_task_description(
        task["id"], task["title"], llm=FakeLLM("{}", "x"), cancel_event=event
    )
    assert outcome.status == "cancelled"
    assert tasks.load_tasks()[0]["description"] == ""


def test_thin_model_output_is_rejected(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task()
    llm = FakeLLM('{"needs_web": false, "queries": []}', "ok")
    outcome = te.enrich_task_description(
        task["id"], task["title"], llm=llm, search_fn=lambda q: ""
    )
    assert outcome.status == "failed"
    assert "usable description" in outcome.error
    assert tasks.load_tasks()[0]["description"] == ""
    assert not (tmp_path / "task_enrichments.json").exists()


def test_title_echo_is_rejected(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    title = "Organize the downloads folder by project and archive old files"
    task = _add_task(title)
    llm = FakeLLM('{"needs_web": false, "queries": []}', title)
    outcome = te.enrich_task_description(
        task["id"], task["title"], llm=llm, search_fn=lambda q: ""
    )
    assert outcome.status == "failed"
    assert tasks.load_tasks()[0]["description"] == ""


def test_simple_task_route_skips_description(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task("Eat fruits")
    route = '{"needs_web": false, "queries": [], "needs_description": false}'
    llm = FakeLLM(route, "should not be generated")

    outcome = te.enrich_task_description(
        task["id"], task["title"], goal_text="eat healthy food",
        llm=llm, search_fn=lambda q: "",
    )
    assert outcome.status == "not_needed"
    assert outcome.description == ""
    assert len(llm.prompts) == 1
    assert tasks.load_tasks()[0]["description"] == ""
    assert not (tmp_path / "task_enrichments.json").exists()


def test_direct_skip_marker_is_not_saved(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task("Eat fruits")
    llm = FakeLLM(
        '{"needs_web": false, "queries": [], "needs_description": true}',
        "SKIP",
    )
    outcome = te.enrich_task_description(
        task["id"], task["title"], goal_text="eat healthy food",
        llm=llm, search_fn=lambda q: "",
    )
    assert outcome.status == "not_needed"
    assert tasks.load_tasks()[0]["description"] == ""
    assert not (tmp_path / "task_enrichments.json").exists()


def test_tautology_description_is_rejected(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task("Eat fruits")
    llm = FakeLLM(
        '{"needs_web": false, "queries": []}',
        "Eat fruits to eat healthy food.",
    )
    outcome = te.enrich_task_description(
        task["id"], task["title"], goal_text="eat healthy food",
        llm=llm, search_fn=lambda q: "",
    )
    assert outcome.status == "not_needed"
    assert tasks.load_tasks()[0]["description"] == ""
    assert not (tmp_path / "task_enrichments.json").exists()


def test_search_failure_still_uses_direct_fallback_context(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    task = _add_task("Compare Tokio and async-std for a small service")
    route = '{"needs_web": true, "queries": ["tokio async-std"]}'
    summary = "Tokio and async-std are Rust async runtimes suited to small services."
    llm = FakeLLM(route, summary)

    def broken_search(_q):
        raise RuntimeError("network down")

    outcome = te.enrich_task_description(
        task["id"], task["title"], llm=llm, search_fn=broken_search
    )
    assert outcome.status == "enriched"
    assert outcome.needs_web is True
    assert outcome.sources == []
    assert outcome.description == summary
