"""Dropdown model catalog and per-conversation provider/endpoint switching."""

from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from system_sl.chatbot import config as config_mod  # noqa: E402
from system_sl.chatbot import memory as memory_mod  # noqa: E402
from system_sl.chatbot import system as system_mod  # noqa: E402
from system_sl.chatbot.model_catalog import (  # noqa: E402
    ModelChoice,
    build_dropdown_choices,
    choice_config,
)
from system_sl.chatbot.model_fetcher import ModelInfo  # noqa: E402
from system_sl.utils import secure_storage  # noqa: E402


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Isolated config/keyring with no ambient provider keys."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in (
        "LLM_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "TOGETHER_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    config_path = tmp_path / "llm_config.json"
    monkeypatch.setattr(
        config_mod, "get_tasks_file_path", lambda name: str(tmp_path / name)
    )
    monkeypatch.setattr(config_mod, "reset_config_mtime", lambda: None)
    secrets: dict[str, str] = {}
    monkeypatch.setattr(secure_storage, "get_secret", lambda name: secrets.get(name))
    monkeypatch.setattr(
        secure_storage, "set_secret", lambda name, value: secrets.__setitem__(name, value)
    )
    monkeypatch.setattr(
        secure_storage, "delete_secret", lambda name: secrets.pop(name, None)
    )
    app = QApplication.instance() or QApplication([])
    yield config_path, app, secrets


def _seed_config(config_path, secrets):
    from system_sl.chatbot import ChatConfig, save_config

    save_config(
        ChatConfig(
            provider="openai",
            base_url="https://openrouter.ai/api/v1",
            api_key="or-key",
            system_model="new-openrouter-model",
        ),
        preset_key="openrouter",
    )
    save_config(
        ChatConfig(
            provider="google",
            base_url=None,
            api_key="google-key",
            system_model="gemini-3.5-flash-lite",
        ),
        preset_key="google",
    )
    # Leave the active config as OpenRouter with a distinct key.
    save_config(
        ChatConfig(
            provider="openai",
            base_url="https://openrouter.ai/api/v1",
            api_key="or-key",
            system_model="new-openrouter-model",
        ),
        preset_key="openrouter",
    )
    assert secrets[config_mod.provider_secret_name("google")] == "google-key"
    assert config_path.is_file()


def test_provider_keys_are_scoped_and_choice_config_switches_endpoint(isolated):
    config_path, _app, secrets = isolated
    _seed_config(config_path, secrets)

    from system_sl.chatbot import load_config

    saved = load_config()
    choice = ModelChoice("", "gemini-3.5-flash-lite", preset="google")
    effective = choice_config(choice, saved)
    assert effective is not None
    assert effective.provider == "google"
    assert effective.base_url is None
    assert effective.api_key == "google-key"
    assert effective.system_model == "gemini-3.5-flash-lite"
    # Saved default is unchanged.
    assert load_config().system_model == "new-openrouter-model"
    assert config_mod.resolve_provider_api_key("ollama") == "ollama"


def test_dropdown_includes_all_presets_saved_default_and_cached_models(isolated):
    config_path, _app, secrets = isolated
    _seed_config(config_path, secrets)
    from system_sl.chatbot import load_config, set_model_cache

    set_model_cache(
        "openrouter",
        [
            ModelInfo(
                id="cached/free-model",
                name="Free Model",
                context_length=8192,
                prompt_price=0.0,
                completion_price=0.0,
                is_free=True,
            )
        ],
    )

    groups = build_dropdown_choices(
        load_config(include_secret=False),
        current_model="old-conversation-model",
        active_preset="openrouter",
    )
    models = [choice.model for group in groups for choice in group]
    presets = [choice.preset for group in groups for choice in group]
    assert "old-conversation-model" in models
    assert "new-openrouter-model" in models
    assert "cached/free-model" in models
    assert set(presets) >= {
        "google",
        "ollama",
        "lm_studio",
        "openrouter",
        "groq",
        "together",
    }


@pytest.fixture
def chat_panel(isolated, monkeypatch):
    _config_path, app, _secrets = isolated
    from system_sl.frontend.gui import chat_panel as chat_panel_mod

    calls: list[tuple] = []

    def build_agent_for_model(name, session_id="", config_override=None):
        calls.append((name, session_id, config_override))
        return object(), None

    monkeypatch.setattr(system_mod, "build_agent_for_model", build_agent_for_model)
    monkeypatch.setattr(
        chat_panel_mod.ChatPanel, "_start_discovery", lambda self: None
    )
    monkeypatch.setattr(
        chat_panel_mod.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: _fail_if_prompted()),
    )
    memory_mod.close_checkpointer()
    widget = chat_panel_mod.ChatPanel()
    widget._current_model = "old-conversation-model"
    yield widget, app, calls
    widget.deleteLater()
    app.processEvents()
    memory_mod.close_checkpointer()


def _fail_if_prompted():
    raise AssertionError("unexpected API key prompt during test")


def _index_of_choice(widget, *, preset: str, model: str) -> int:
    combo = widget.model_combo
    for i in range(combo.count()):
        choice = combo.itemData(i)
        if (
            isinstance(choice, ModelChoice)
            and choice.preset == preset
            and choice.model == model
        ):
            return i
    raise AssertionError(f"choice {preset}/{model} not in dropdown")


def test_dropdown_switch_changes_provider_for_conversation_only(
    chat_panel, isolated, monkeypatch
):
    widget, app, calls = chat_panel
    config_path, _app, _secrets = isolated
    _seed_config(config_path, isolated[2])
    from system_sl.chatbot import memory

    monkeypatch.setattr(
        widget, "_append_note", lambda text: None
    )
    widget._populate_model_list()
    idx = _index_of_choice(
        widget, preset="google", model="gemini-3.5-flash-lite"
    )
    widget.model_combo.setCurrentIndex(idx)
    app.processEvents()

    assert widget._current_model == "gemini-3.5-flash-lite"
    assert widget._override_preset == "google"
    assert widget._provider_override is not None
    assert widget._provider_override.provider == "google"
    assert widget._provider_override.api_key == "google-key"
    assert widget._effective_config().provider == "google"

    # Saved default was never overwritten.
    saved = json.loads(config_path.read_text())
    assert saved["provider"] == "openai"
    assert saved["system_model"] == "new-openrouter-model"

    # The provider choice is remembered with the conversation, without a key.
    entry = memory.get_conversation(widget._thread_id) or memory.update_conversation(
        widget._thread_id,
        last_model=widget._current_model,
        last_preset=widget._override_preset,
        last_provider=widget._provider_override.provider,
        last_base_url=widget._provider_override.base_url,
    )
    assert entry is not None

    # Agent builds for this conversation receive the provider override.
    session = widget._make_session(widget._current_model)
    assert session is not None
    assert calls[-1][0] == "gemini-3.5-flash-lite"
    assert calls[-1][2] is widget._provider_override


def test_reopening_past_chat_restores_provider_and_offers_new_default(
    chat_panel, isolated
):
    widget, _app, _calls = chat_panel
    config_path, _app2, _secrets = isolated
    _seed_config(config_path, isolated[2])
    from system_sl.chatbot import memory

    thread_id = memory.create_conversation(model_name="old-conversation-model")["id"]
    memory.update_conversation(
        thread_id,
        last_model="gemini-3.5-flash-lite",
        last_preset="google",
        last_provider="google",
        last_base_url=None,
        touch=False,
    )

    widget._populate_model_list()
    widget._open_conversation(thread_id)

    assert widget._current_model == "gemini-3.5-flash-lite"
    assert widget._override_preset == "google"
    assert widget._effective_config().provider == "google"
    assert widget._effective_config().api_key == "google-key"
    # The newly saved Settings default is selectable in the past chat.
    assert _index_of_choice(
        widget, preset="openrouter", model="new-openrouter-model"
    ) >= 0
