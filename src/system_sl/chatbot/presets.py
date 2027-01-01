"""Provider presets and the small, dependency-free half of the LLM factory.

This module deliberately imports nothing heavy. ``config.py`` needs the preset
table (and the ``Provider`` type) on every ``load_config()`` call, so importing
``llm_factory`` here would drag ``langchain_openai`` and
``langchain_google_genai`` — about three seconds of imports — into the GUI
startup path just to read a JSON file. The provider SDKs stay in
``llm_factory`` and are imported on first use.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


Provider = Literal["google", "openai"]


@dataclass(frozen=True)
class ProviderPreset:
    """Pre-filled configuration for a known provider."""

    name: str
    provider: Provider
    base_url: str | None
    api_key: str
    default_model: str
    description: str


# =============================================================================
# PRESET CONFIGURATIONS
# =============================================================================

PRESETS: dict[str, ProviderPreset] = {
    "google": ProviderPreset(
        name="Google Gemini",
        provider="google",
        base_url=None,
        api_key="",  # User must provide
        default_model="gemini-3.5-flash-lite",
        description="Google's Gemini models (requires API key)",
    ),
    "ollama": ProviderPreset(
        name="Ollama (Local)",
        provider="openai",
        base_url="http://localhost:11434/v1",
        api_key="ollama",  # Dummy key, Ollama ignores it
        default_model="llama3.1",
        description="Local models via Ollama server",
    ),
    "lm_studio": ProviderPreset(
        name="LM Studio (Local)",
        provider="openai",
        base_url="http://localhost:1234/v1",
        api_key="lm-studio",  # Dummy key
        default_model="llama3.2-1b-instruct",
        description="Local models via LM Studio server",
    ),
    "openrouter": ProviderPreset(
        name="OpenRouter",
        provider="openai",
        base_url="https://openrouter.ai/api/v1",
        api_key="",  # User must provide
        default_model="anthropic/claude-3.5-sonnet",
        description="100+ models via OpenRouter (requires API key)",
    ),
    "groq": ProviderPreset(
        name="Groq",
        provider="openai",
        base_url="https://api.groq.com/openai/v1",
        api_key="",  # User must provide
        default_model="llama-3.1-70b-versatile",
        description="Fast inference for open models (requires API key)",
    ),
    "together": ProviderPreset(
        name="Together AI",
        provider="openai",
        base_url="https://api.together.xyz/v1",
        api_key="",  # User must provide
        default_model="meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo",
        description="Open-source model hosting (requires API key)",
    ),
    "custom": ProviderPreset(
        name="Custom OpenAI-Compatible",
        provider="openai",
        base_url="",  # User must provide
        api_key="",  # User must provide
        default_model="",
        description="Any OpenAI-compatible endpoint",
    ),
}


def get_preset(key: str) -> ProviderPreset | None:
    """Get a preset by key (case-insensitive)."""
    return PRESETS.get(key.lower())


def list_preset_items() -> list[tuple[str, ProviderPreset]]:
    """Return ``(key, preset)`` pairs in a consistent order.

    The UI needs the key, not just the display name: ``get_preset`` looks
    presets up by key, so storing ``preset.name.lower()`` in a combo box made
    lookups fail for every preset whose name differs from its key.
    """
    order = ["google", "ollama", "lm_studio", "openrouter", "groq", "together", "custom"]
    return [(key, PRESETS[key]) for key in order if key in PRESETS]


def list_presets() -> list[ProviderPreset]:
    """Return all presets in a consistent order."""
    return [preset for _, preset in list_preset_items()]
