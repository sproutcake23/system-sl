"""Developer-visible logging across web tools, model tools and the URL guard."""

import asyncio
import logging

from langchain_core.tools import tool

from system_sl.chatbot import system as system_mod
from system_sl.chatbot import web_search as web_search_mod
from system_sl.research import guard_proxy as guard_proxy_mod


def test_web_search_logs_formatted_results(monkeypatch, caplog):
    monkeypatch.setattr(
        web_search_mod,
        "_config_backend",
        lambda: ("searxng", "http://127.0.0.1:8080"),
    )
    from system_sl.services import searxng

    monkeypatch.setattr(
        searxng,
        "search",
        lambda *a, **k: [
            {"title": "Live Result", "url": "https://example.com", "content": "Snippet"}
        ],
    )

    with caplog.at_level(logging.DEBUG, logger="system_sl.chatbot.web_search"):
        out = web_search_mod.run_web_search("some live query")

    assert "Live Result" in out
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "[web_search] REQ backend=searxng" in logs
    assert "'some live query'" in logs
    assert "[web_search] RESP backend=searxng" in logs
    assert "Live Result" in logs


def test_logged_tool_preserves_metadata_and_logs_call(caplog):
    @tool
    def sample_tool(query: str) -> str:
        """Sample tool docstring."""
        return f"result for {query}"

    wrapped = system_mod._logged_tool(sample_tool)
    assert wrapped.name == "sample_tool"
    assert wrapped.description == sample_tool.description
    assert wrapped.args_schema is sample_tool.args_schema

    with caplog.at_level(logging.DEBUG, logger="system_sl.chatbot.system"):
        assert wrapped.invoke({"query": "hello"}) == "result for hello"

    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert '[tool] CALL sample_tool args={"query": "hello"}' in logs
    assert "[tool] RETURN sample_tool after" in logs
    assert "result for hello" in logs


def test_guard_proxy_logs_blocked_and_allowed(caplog):
    async def scenario():
        async with guard_proxy_mod.GuardProxy(lambda url: url.startswith("https://public")) as proxy:
            writer = type(
                "Writer",
                (),
                {
                    "write": lambda self, data: None,
                    "drain": asyncio.sleep,
                    "close": lambda self: None,
                    "wait_closed": asyncio.sleep,
                },
            )()
            await proxy._reply_blocked(writer, "http://127.0.0.1:secret")
            assert proxy.blocked == ["http://127.0.0.1:secret"]

    with caplog.at_level(logging.DEBUG, logger="system_sl.research.guard_proxy"):
        asyncio.run(scenario())

    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "[guard_proxy] listening on" in logs
    assert "[guard_proxy] BLOCKED http://127.0.0.1:secret" in logs
