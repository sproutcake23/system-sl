"""System-SL Chatbot Package.

Names are loaded on first use. Importing this package used to import the
LangGraph agent, both LangChain provider SDKs, the document extractors and the
model fetcher eagerly, which cost about three seconds on the GUI start-up path
(the chat panel only wanted ``load_config``). Keeping the exports lazy means a
caller pays only for the submodule it actually touches; ``from
system_sl.chatbot import load_config`` now imports just ``config``.
"""

from importlib import import_module

_EXPORTS = {
    # Prompt / agent
    "SYSTEM_MENTOR_PROMPT": "system_sl.chatbot.system_prompts",
    "get_system_agent": "system_sl.chatbot.system",
    "get_system_agent_for_model": "system_sl.chatbot.system",
    "reset_agent_cache": "system_sl.chatbot.system",
    # Session
    "ChatSession": "system_sl.chatbot.client",
    "reload_agent": "system_sl.chatbot.client",
    # Config
    "ChatConfig": "system_sl.chatbot.config",
    "ChatConfigError": "system_sl.chatbot.config",
    "load_config": "system_sl.chatbot.config",
    "save_config": "system_sl.chatbot.config",
    "validate_config": "system_sl.chatbot.config",
    "discover_local_models": "system_sl.chatbot.config",
    "get_preset_models": "system_sl.chatbot.config",
    "get_config_path": "system_sl.chatbot.config",
    "get_model_cache": "system_sl.chatbot.config",
    "set_model_cache": "system_sl.chatbot.config",
    "invalidate_model_cache": "system_sl.chatbot.config",
    # Provider presets (dependency-free module)
    "ProviderPreset": "system_sl.chatbot.presets",
    "list_presets": "system_sl.chatbot.presets",
    "list_preset_items": "system_sl.chatbot.presets",
    "get_preset": "system_sl.chatbot.presets",
    # Model fetching (network-capable; only used by the fetch worker)
    "ModelInfo": "system_sl.chatbot.model_fetcher",
    "ModelFetcherError": "system_sl.chatbot.model_fetcher",
    "fetch_models_for_provider": "system_sl.chatbot.model_fetcher",
    # Documents (pypdf / OCR dependencies)
    "extract_document": "system_sl.chatbot.documents",
    "format_for_chat": "system_sl.chatbot.documents",
    "DocumentText": "system_sl.chatbot.documents",
    "UnsupportedFileError": "system_sl.chatbot.documents",
    "ExtractionError": "system_sl.chatbot.documents",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value  # later lookups skip __getattr__
    return value


def __dir__():
    return sorted(set(globals()) | set(_EXPORTS))
