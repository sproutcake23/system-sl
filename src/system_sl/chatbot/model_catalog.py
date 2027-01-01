"""Model choices for the chat dropdown and per-conversation provider switching.

Dependency-light by design: the GUI builds this list during first paint, so it
must not import LangChain or any provider SDK. A ``ModelChoice`` carries both
the model id and the provider preset needed to answer with it, which lets a
conversation switch between the 7 configured provider presets without changing
the global saved default.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from system_sl.chatbot.config import get_all_model_caches, resolve_provider_api_key
from system_sl.chatbot.presets import get_preset, list_preset_items

if TYPE_CHECKING:
    from system_sl.chatbot.config import ChatConfig


@dataclass(frozen=True)
class ModelChoice:
    """One selectable entry in the chat panel's model dropdown."""

    display: str
    model: str
    preset: str = ""  # preset key, "custom" = active/saved config
    enabled: bool = True
    action: str = ""  # "configure" opens LLM Settings
    use_active_config: bool = False  # keep the conversation's own provider


def matching_preset_key(provider: str, base_url: str | None) -> str:
    """Find the preset key matching a provider and base URL, or 'custom'."""
    for key, preset in list_preset_items():
        if key == "custom":
            continue
        if preset.provider == provider and preset.base_url == base_url:
            return key
    return "custom"


def preset_choices() -> list[ModelChoice]:
    """Default model of every named provider preset (Google, Ollama, ...)."""
    choices: list[ModelChoice] = []
    for key, preset in list_preset_items():
        if key == "custom" or not preset.default_model:
            continue
        icon = "🦙" if key in ("ollama", "lm_studio") else "☁️"
        choices.append(
            ModelChoice(
                f"{icon} {preset.name}: {preset.default_model}",
                preset.default_model,
                preset=key,
            )
        )
    return choices


def _local_preset(display: str) -> str:
    if display.startswith("🦙"):
        return "ollama"
    if display.startswith("🖥️"):
        return "lm_studio"
    return ""


def build_dropdown_choices(
    config: ChatConfig,
    *,
    current_model: str = "",
    active_preset: str | None = None,
    local_models: list[tuple[str, str]] | None = None,
    discovery_running: bool = False,
) -> list[list[ModelChoice]]:
    """Return grouped, deduplicated ``ModelChoice`` rows for the dropdown.

    Priority: active conversation model > saved default > discovered local
    models > cached provider models > all provider presets > custom hint.
    The saved default is always included even when a past conversation is on a
    different model, so a model just saved in Settings can be selected there.
    """
    model = current_model or config.system_model
    has_config = bool(model and (active_preset or config.provider))
    groups: list[list[ModelChoice]] = []

    if has_config:
        active_key = active_preset or matching_preset_key(
            config.provider, config.base_url
        )
        groups.append(
            [
                ModelChoice(
                    f"✦ {model}",
                    model,
                    preset=active_key,
                    use_active_config=True,
                )
            ]
        )
        if config.system_model and config.system_model != model:
            default_key = matching_preset_key(config.provider, config.base_url)
            groups.append(
                [
                    ModelChoice(
                        f"✦ {config.system_model} (default)",
                        config.system_model,
                        preset=default_key,
                    )
                ]
            )
    else:
        groups.append([ModelChoice("⚙ Configure LLM in Settings…", "", enabled=False)])

    if discovery_running:
        groups.append([ModelChoice("🔍 Discovering local models…", "", enabled=False)])
    else:
        groups.append(
            [
                ModelChoice(display, model_id, preset=_local_preset(display))
                for display, model_id in (local_models or [])
            ]
        )

    for provider, models in get_all_model_caches().items():
        groups.append(
            [
                ModelChoice(
                    f"☁️ {'✨ ' if m.is_free else ''}{m.name} ({m.id})",
                    m.id,
                    preset=provider,
                )
                for m in models
            ]
        )

    groups.append(preset_choices())
    groups.append(
        [ModelChoice("⚙ Custom / Configure LLM in Settings…", "", action="configure")]
    )
    return _dedupe_groups(groups)


def _dedupe_groups(groups: list[list[ModelChoice]]) -> list[list[ModelChoice]]:
    """Drop later rows with the same (preset, model); skip empty-model rows."""
    seen: set[tuple[str, str]] = set()
    result: list[list[ModelChoice]] = []
    for group in groups:
        rows: list[ModelChoice] = []
        for choice in group:
            if choice.model:
                key = (choice.preset or "custom", choice.model)
                if key in seen:
                    continue
                seen.add(key)
            rows.append(choice)
        if rows:
            result.append(rows)
    return result


def choice_config(
    choice: ModelChoice,
    base_config: ChatConfig,
    *,
    active_override: ChatConfig | None = None,
) -> ChatConfig | None:
    """Build the effective config for ``choice``, or None if an API key is needed.

    ``active_override`` is the conversation's current provider/endpoint, used
    by the active-model row so a per-conversation choice survives dropdown
    refreshes. Selecting a named preset switches provider, base URL and key.
    """
    if choice.use_active_config or choice.preset in ("", "custom"):
        config = base_config
        if active_override is not None:
            config = replace(
                config,
                provider=active_override.provider,
                base_url=active_override.base_url,
                api_key=active_override.api_key,
            )
        return replace(config, system_model=choice.model)

    preset = get_preset(choice.preset)
    if preset is None:
        return None
    api_key = resolve_provider_api_key(choice.preset, base_config)
    if not api_key:
        return None
    return replace(
        base_config,
        provider=preset.provider,
        base_url=preset.base_url or None,
        api_key=api_key,
        system_model=choice.model,
    )
