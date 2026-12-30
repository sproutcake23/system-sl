"""Web search defaults, capability-aware prompts, and leaked tool-markup filtering."""

import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage

sys.path.insert(0, str(Path(__file__).parent))

from fake_chat_model import FakeChatModel  # noqa: E402

from system_sl.chatbot.system_prompts import build_system_prompt  # noqa: E402
from system_sl.chatbot.tool_markup import (  # noqa: E402
    LEAKED_TOOL_MARKUP_NOTICE,
    ToolMarkupFilter,
    sanitize_tool_markup,
)


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """Point chat memory at a throwaway config directory."""
    from system_sl.chatbot import memory as memory_mod

    directory = tmp_path / "system-sl"
    directory.mkdir()
    monkeypatch.setattr(
        memory_mod, "get_tasks_file_path", lambda name: str(directory / name)
    )
    memory_mod.close_checkpointer()
    yield directory
    memory_mod.close_checkpointer()


def test_web_search_is_on_by_default():
    from system_sl.chatbot.config import ChatConfig

    assert ChatConfig().web_search_enabled is True


def test_prompt_only_mentions_enabled_web_tools():
    off = build_system_prompt()
    assert "web_search" not in off
    assert "web_fetch" not in off
    assert "deep_research" not in off
    assert "Web Search" in off  # tells the Player where to turn it on

    search = build_system_prompt(web_search_enabled=True)
    assert "`web_search`" in search
    assert "`web_fetch`" in search
    assert "deep_research" not in search

    research = build_system_prompt(deep_research_enabled=True)
    assert "`web_search`" not in research
    assert "`web_fetch`" in research
    assert "`deep_research`" in research

    both = build_system_prompt(web_search_enabled=True, deep_research_enabled=True)
    assert "`web_search`" in both
    assert "`web_fetch`" in both
    assert "`deep_research`" in both


def test_prompt_keeps_optional_addendum():
    prompt = build_system_prompt(web_search_enabled=True, addendum="  Be terse.  ")
    assert prompt.endswith("--- Additional Instructions ---\nBe terse.")


def test_build_agent_binds_only_enabled_web_tools(tmp_path, monkeypatch):
    from system_sl.chatbot import config as config_mod
    from system_sl.chatbot import system as system_mod

    config_file = tmp_path / config_mod.CONFIG_FILENAME
    config_file.write_text("{}")
    monkeypatch.setattr(
        config_mod, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )

    @dataclass
    class _Config:
        system_model: str = "m"
        system_prompt_addendum: str = ""
        web_search_enabled: bool = True
        deep_research_enabled: bool = False

    captured = {}
    monkeypatch.setattr(system_mod, "load_config", lambda: _Config())
    monkeypatch.setattr(system_mod, "validate_config", lambda _c: [])
    monkeypatch.setattr(system_mod, "create_llm_from_config", lambda _c: object())
    monkeypatch.setattr(
        system_mod,
        "create_agent",
        lambda **kwargs: captured.update(kwargs) or object(),
    )
    monkeypatch.setattr(system_mod, "make_context_middleware", lambda: [])
    monkeypatch.setattr(system_mod, "get_checkpointer", lambda: None)
    system_mod.reset_agent_cache()

    try:
        system_mod.build_agent_for_model("m")
    finally:
        system_mod.reset_agent_cache()

    names = {tool.name for tool in captured["tools"]}
    assert {"web_search", "web_fetch"} <= names
    assert "deep_research" not in names
    assert "`web_search`" in captured["system_prompt"]
    assert "deep_research" not in captured["system_prompt"]


def _run_filter(chunks):
    tool_filter = ToolMarkupFilter()
    out = "".join(tool_filter.feed(chunk) for chunk in chunks)
    out += tool_filter.flush()
    return out


def test_leaked_special_token_markup_is_hidden_across_chunks():
    leaked = (
        "<|tool_call|>\n<|web_search|>\n<|query|>\nAlbert Einstein\n"
        "</|query|>\n</|web_search|>\n</|tool_call|>"
    )
    chunks = [leaked[i : i + 7] for i in range(0, len(leaked), 7)]
    out = _run_filter(chunks)
    assert LEAKED_TOOL_MARKUP_NOTICE in out
    assert "tool_call" not in out
    assert "web_search" not in out
    assert "Albert Einstein" not in out


def test_safe_prefix_is_kept_before_leaked_xml_markup():
    out = sanitize_tool_markup(
        'Sure. <tool_call>{"name": "web_search", "arguments": {}}</tool_call>'
    )
    assert out.startswith("Sure. ")
    assert LEAKED_TOOL_MARKUP_NOTICE in out
    assert "<tool_call>" not in out
    assert "web_search" not in out


def test_normal_text_with_angle_brackets_is_not_filtered():
    text = "1 < 2 and x[0] is fine; brackets [like this] stay."
    chunks = [text[i : i + 3] for i in range(0, len(text), 3)]
    assert _run_filter(chunks) == text


def test_filter_holds_a_trailing_partial_marker_until_flush():
    tool_filter = ToolMarkupFilter()
    assert tool_filter.feed("normal answer <") == "normal answer "
    assert tool_filter.feed(" not a tag") == "< not a tag"
    assert tool_filter.flush() == ""
    assert not tool_filter.leaked


def test_streamed_session_hides_leaked_markup(config_dir):
    """The chat session filters leaked tool syntax before it reaches the UI."""
    from system_sl.chatbot import memory as memory_mod
    from system_sl.chatbot.client import ChatSession
    from system_sl.chatbot.system import SYSTEM_TOOLS

    model = FakeChatModel(
        replies=[
            AIMessage(
                content="<|tool_call|><|web_search|><|query|>Albert Einstein</|query|>"
            )
        ]
    )
    agent = create_agent(
        model=model,
        tools=SYSTEM_TOOLS,
        system_prompt=build_system_prompt(),
        checkpointer=memory_mod.get_checkpointer(),
    )
    session = ChatSession(thread_id="conv-leak", agent=agent)
    text = "".join(
        delta
        for kind, delta in session.stream_turn("So research on albert einstein")
        if kind == "content"
    )
    assert LEAKED_TOOL_MARKUP_NOTICE in text
    assert "<|" not in text
    assert "Albert Einstein" not in text
