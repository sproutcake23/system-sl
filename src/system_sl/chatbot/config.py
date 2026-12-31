"""Chatbot configuration management.

Supports multiple LLM providers via a unified OpenAI-compatible interface
plus native Google Gemini support.
"""

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from system_sl.utils import get_tasks_file_path, secure_storage
from system_sl.chatbot.presets import (
    Provider,
    ProviderPreset as ProviderPreset,
    list_presets,
)
from system_sl.chatbot.model_fetcher import (
    ModelInfo,
    save_model_cache,
    load_model_cache,
    clear_model_cache,
    CACHE_TTL_SECONDS,
)


CONFIG_FILENAME = "llm_config.json"

DEFAULT_SEARXNG_URL = "http://127.0.0.1:8080"
WEB_SEARCH_BACKENDS = ("ddgs", "searxng")


def _normalize_searxng_url(value: object) -> str:
    """Return a clean http(s) base URL, falling back to the local default.

    Mirrors ``services.searxng.normalize_url``: userinfo, queries, fragments,
    embedded whitespace and malformed ports are rejected, and a pasted
    ``/search`` path suffix is stripped.
    """
    if not isinstance(value, str):
        return DEFAULT_SEARXNG_URL
    raw = value.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return DEFAULT_SEARXNG_URL
    try:
        parsed = urlparse(raw)
    except ValueError:
        return DEFAULT_SEARXNG_URL
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return DEFAULT_SEARXNG_URL
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return DEFAULT_SEARXNG_URL
    if parsed.query or parsed.fragment or "?" in raw or "#" in raw:
        return DEFAULT_SEARXNG_URL
    try:
        parsed.port
    except ValueError:
        return DEFAULT_SEARXNG_URL
    path = parsed.path.rstrip("/")
    if path.endswith("/search"):
        path = path[: -len("/search")].rstrip("/")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{path}"

# Track the config file's stat signature and content hash to detect external
# changes. mtime alone is not enough: two writes in the same timestamp tick
# (or a same-mtime edit) were missed.
_config_mtime: float = 0.0
_config_signature: tuple[int, int, str] | None = None


def _config_signature_for(path: str) -> tuple[int, int, str] | None:
    try:
        with open(path, "rb") as handle:
            stat_result = os.fstat(handle.fileno())
            digest = hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None
    return (stat_result.st_mtime_ns, stat_result.st_size, digest)


def _check_config_mtime() -> bool:
    """Return True if the config file has been modified since last check."""
    global _config_mtime, _config_signature
    path = get_tasks_file_path(CONFIG_FILENAME)
    signature = _config_signature_for(path)
    if signature is None:
        if _config_signature is not None:
            _config_signature = None
            _config_mtime = 0.0
            return True
        return False
    if signature != _config_signature:
        _config_signature = signature
        _config_mtime = signature[0] / 1_000_000_000
        return True
    return False


def reset_config_mtime() -> None:
    """Reset the tracked config signature (call after saving config locally)."""
    global _config_mtime, _config_signature
    path = get_tasks_file_path(CONFIG_FILENAME)
    signature = _config_signature_for(path)
    _config_signature = signature
    if signature is None:
        _config_mtime = 0.0
    else:
        _config_mtime = signature[0] / 1_000_000_000


@dataclass
class ChatConfig:
    """Runtime configuration for the chatbot LLM.

    Attributes:
        provider: "google" for Gemini, "openai" for OpenAI-compatible APIs
        base_url: Base URL for OpenAI-compatible APIs (required for "openai" provider)
        api_key: API key (required for "google", optional for local "openai" servers)
        system_model: Model name for the system persona
        temperature: Sampling temperature (0.0-2.0, default 0.0). None leaves
            it to the model: some (mostly reasoning) models reject any value.
        max_tokens: Maximum output tokens (optional, model default if not set)
        system_prompt_addendum: Additional instructions appended to the system prompt
        web_search_enabled: Whether the agent may call the live web search tool
        web_search_backend: "ddgs" for the built-in metasearch library, or
            "searxng" for a local SearXNG instance
        searxng_url: Base URL of the SearXNG instance (used when backend is
            "searxng")
        deep_research_enabled: Whether the agent may run recursive deep-research crawls
        research_browser_executable: Optional browser binary override for research
            (empty means auto-detect a system browser)
        task_enrichment_enabled: Whether new tasks added from the task field are
            auto-described by the configured LLM (web-aware LangGraph flow)
        knowledge_folder_enabled: Whether the agent may list/read the knowledge
            folder, and propose writes/edits there (writes always need the
            Player's Yes/No confirmation). Off by default.
    """
    provider: Provider = "google"
    base_url: Optional[str] = None
    api_key: str = ""
    system_model: str = "gemini-3.5-flash-lite"
    temperature: Optional[float] = 0.0
    max_tokens: Optional[int] = None
    system_prompt_addendum: str = ""
    web_search_enabled: bool = True
    web_search_backend: str = "ddgs"
    searxng_url: str = DEFAULT_SEARXNG_URL
    deep_research_enabled: bool = False
    research_browser_executable: str = ""
    task_enrichment_enabled: bool = False
    knowledge_folder_enabled: bool = False


class ChatConfigError(RuntimeError):
    pass


# Dummy keys that local servers accept. If one of these is attached to a
# non-local endpoint it is a leftover from the bug where the key loaded at
# launch was written back over the key the user had just entered.
_DUMMY_API_KEYS = {"lm-studio", "ollama"}
_LOCAL_ENDPOINT_MARKERS = ("localhost", "127.0.0.1", "0.0.0.0", "::1")


def _is_local_endpoint(base_url: Optional[str]) -> bool:
    """Return True when the base URL points at this machine."""
    if not base_url:
        return False
    lowered = base_url.lower()
    return any(marker in lowered for marker in _LOCAL_ENDPOINT_MARKERS)


def load_config(*, include_secret: bool = True) -> ChatConfig:
    """Load configuration from file, environment, and defaults.

    Priority (highest first):
    1. ``LLM_API_KEY`` for the API key — an explicit, app-specific override.
    2. The API key in the system keyring (what the GUI saves).
    3. ``~/.config/system-sl/llm_config.json`` for the other fields.
    4. ``LLM_PROVIDER`` / ``LLM_BASE_URL`` / ``LLM_MODEL`` environment variables.
    5. ``GOOGLE_API_KEY`` (Google provider) or ``OPENAI_API_KEY`` (OpenAI-compatible
       provider) — a fallback for headless/CLI use.
    6. Hardcoded defaults (Google Gemini).

    The keyring deliberately outranks the provider environment variables. Those
    variables are frequently stale (set at launch, or inherited from the shell),
    and if they won here a key entered later in the settings dialog would be
    ignored for the rest of the process and could be saved back over the real
    one. ``LLM_API_KEY`` remains the explicit, highest-priority override.

    Args:
        include_secret: When False, do not touch the keyring or the encrypted
            fallback. The GUI uses this for display-only reads (the model
            dropdown, the default-model button), which never need the key.
            Avoiding the read keeps the first window paint off the keyring
            backend probe.

    Returns:
        ChatConfig with resolved values.
    """
    path = get_tasks_file_path(CONFIG_FILENAME)
    data: dict = {}

    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read().strip()
            if text:
                data = json.loads(text)
        except OSError as e:
            raise ChatConfigError(f"Failed to read {path}: {e}") from e
        except json.JSONDecodeError as e:
            raise ChatConfigError(f"{path} is not valid JSON: {e}") from e

    # Provider
    provider = (
        data.get("provider")
        or os.environ.get("LLM_PROVIDER")
        or "google"
    )

    # Base URL (only used for openai provider)
    base_url = (
        data.get("base_url")
        or os.environ.get("LLM_BASE_URL")
    )

    # API Key
    # Stored securely in the system keyring (KDE Wallet / GNOME Keyring /
    # macOS Keychain / Windows Credential Manager) with an encrypted-file
    # fallback for headless environments.
    #
    # LLM_API_KEY is an explicit override and still wins. The keyring beats the
    # provider-specific variables because they are usually just what the GUI
    # exported at launch; letting them win means a key entered later in the
    # settings dialog is never seen again in this process. Only the variable
    # that matches the configured provider is consulted, so a leftover
    # GOOGLE_API_KEY cannot replace an OpenRouter key.
    provider_key_var = "GOOGLE_API_KEY" if provider == "google" else "OPENAI_API_KEY"
    if include_secret:
        api_key = (
            os.environ.get("LLM_API_KEY")
            or secure_storage.get_secret(secure_storage.SECRET_LLM_API_KEY)
            or os.environ.get(provider_key_var)
            or data.get("api_key", "")  # backward compat with existing installs
            or ""
        )
    else:
        # Display-only reads must not expose the legacy plaintext key either.
        api_key = ""

    # A local server's dummy key must not be presented as a real key for a
    # remote endpoint. Treat it as unset so the settings dialog asks for the
    # real one instead of failing later with 401.
    if api_key in _DUMMY_API_KEYS and not _is_local_endpoint(base_url):
        api_key = ""

    # Model
    system_model = (
        data.get("system_model")
        or os.environ.get("LLM_MODEL")
        or _default_model_for_provider(provider)
    )

    # Temperature
    # A saved null means "model default": the request omits temperature.
    temperature = data.get("temperature", 0.0)
    if isinstance(temperature, str):
        try:
            temperature = float(temperature)
        except ValueError:
            temperature = 0.0
    elif temperature is not None and not isinstance(temperature, (int, float)):
        temperature = 0.0

    # Max tokens
    max_tokens = data.get("max_tokens")
    if isinstance(max_tokens, str):
        try:
            max_tokens = int(max_tokens)
        except ValueError:
            max_tokens = None
    elif max_tokens is not None and not isinstance(max_tokens, int):
        max_tokens = None

    # System prompt addendum
    system_prompt_addendum = data.get("system_prompt_addendum", "")

    # Live web search is on by default. It can still be turned off in
    # Settings → Web Search for offline/privacy use; an explicit saved false
    # is respected. Malformed values stay off.
    web_search_enabled = data.get("web_search_enabled", True) is True
    raw_backend = data.get("web_search_backend", "ddgs")
    web_search_backend = raw_backend if raw_backend in WEB_SEARCH_BACKENDS else "ddgs"
    raw_searxng_url = (
        data.get("searxng_url")
        or os.environ.get("SEARXNG_URL")
        or DEFAULT_SEARXNG_URL
    )
    searxng_url = _normalize_searxng_url(raw_searxng_url)
    deep_research_enabled = data.get("deep_research_enabled", False) is True
    research_browser_executable = data.get("research_browser_executable", "")
    if not isinstance(research_browser_executable, str):
        research_browser_executable = ""
    task_enrichment_enabled = data.get("task_enrichment_enabled", False) is True
    knowledge_folder_enabled = data.get("knowledge_folder_enabled", False) is True

    return ChatConfig(
        provider=provider,  # type: ignore[arg-type]
        base_url=base_url,
        api_key=api_key,
        system_model=system_model,
        temperature=temperature,
        max_tokens=max_tokens,
        system_prompt_addendum=system_prompt_addendum,
        web_search_enabled=web_search_enabled,
        web_search_backend=web_search_backend,
        searxng_url=searxng_url,
        deep_research_enabled=deep_research_enabled,
        research_browser_executable=research_browser_executable.strip(),
        task_enrichment_enabled=task_enrichment_enabled,
        knowledge_folder_enabled=knowledge_folder_enabled,
    )


def _default_model_for_provider(provider: str) -> str:
    """Get default model for a provider."""
    if provider == "google":
        return "gemini-3.5-flash-lite"
    # openai-compatible defaults
    return "llama3.1"


# Environment variables that may hold an API key for a specific preset.
_PROVIDER_KEY_ENV = {
    "google": "GOOGLE_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "together": "TOGETHER_API_KEY",
    "custom": "OPENAI_API_KEY",
}


def provider_secret_name(preset_key: str) -> str:
    """Keyring secret name holding the API key for one provider preset."""
    return f"{secure_storage.SECRET_LLM_API_KEY}:{preset_key}"


def resolve_provider_api_key(
    preset_key: str, base_config: "ChatConfig | None" = None
) -> str:
    """Resolve the API key to use when a conversation switches to ``preset_key``.

    Local presets use their dummy key. Cloud presets look for a key stored for
    that provider (saved by ``save_config``), then the matching provider's
    environment variable; ``LLM_API_KEY`` is an explicit global override. The
    active key is only reused when ``base_config`` already targets the same
    provider and endpoint, so an OpenRouter key is never sent to Google.
    """
    from system_sl.chatbot.presets import get_preset

    preset = get_preset(preset_key)
    if preset is None:
        return ""
    if preset_key in ("ollama", "lm_studio"):
        return preset.api_key
    explicit = os.environ.get("LLM_API_KEY")
    if explicit:
        return explicit
    scoped = secure_storage.get_secret(provider_secret_name(preset_key))
    if scoped:
        return scoped
    env_var = _PROVIDER_KEY_ENV.get(preset_key, "")
    env_key = os.environ.get(env_var, "") if env_var else ""
    if env_key:
        return env_key
    if (
        base_config is not None
        and base_config.provider == preset.provider
        and base_config.base_url == preset.base_url
    ):
        return base_config.api_key
    return ""


def save_config(config: ChatConfig, *, preset_key: str | None = None) -> None:
    """Save configuration to ~/.config/system-sl/llm_config.json.

    Non-secret fields (provider, base_url, system_model) are written to the
    config file. The API key is stored separately in the system keyring so it
    is never written to disk in plaintext. When ``preset_key`` is given, the
    key is also stored under a provider-scoped secret so switching presets in
    the chat dropdown can reuse it later.
    """
    path = get_tasks_file_path(CONFIG_FILENAME)
    try:
        non_secret = {
            "provider": config.provider,
            "base_url": config.base_url,
            "system_model": config.system_model,
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "system_prompt_addendum": config.system_prompt_addendum,
            "web_search_enabled": bool(config.web_search_enabled),
            "web_search_backend": (
                config.web_search_backend
                if config.web_search_backend in WEB_SEARCH_BACKENDS
                else "ddgs"
            ),
            "searxng_url": _normalize_searxng_url(config.searxng_url),
            "deep_research_enabled": bool(config.deep_research_enabled),
            "research_browser_executable": str(config.research_browser_executable or ""),
            "task_enrichment_enabled": bool(config.task_enrichment_enabled),
            "knowledge_folder_enabled": bool(
                getattr(config, "knowledge_folder_enabled", False)
            ),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(non_secret, f, indent=2)
    except OSError as e:
        raise ChatConfigError(f"Failed to write {path}: {e}") from e

    # Persist the API key securely, never in plaintext on disk.
    if config.api_key:
        secure_storage.set_secret(secure_storage.SECRET_LLM_API_KEY, config.api_key)
    else:
        # Clearing the key must actually clear it, otherwise switching to an
        # endpoint that needs no key keeps the previous provider's secret.
        secure_storage.delete_secret(secure_storage.SECRET_LLM_API_KEY)
    if preset_key and preset_key != "custom" and preset_key not in ("ollama", "lm_studio"):
        scoped = provider_secret_name(preset_key)
        if config.api_key:
            secure_storage.set_secret(scoped, config.api_key)
        else:
            secure_storage.delete_secret(scoped)

    # Update the tracked mtime so our own write doesn't trigger a false
    # "external change" detection.
    reset_config_mtime()


def validate_config(config: ChatConfig) -> list[str]:
    """Validate configuration and return list of errors (empty if valid)."""
    errors = []

    if config.provider not in ("google", "openai"):
        errors.append(f"Invalid provider: {config.provider}. Must be 'google' or 'openai'")

    if config.provider == "google":
        if not config.api_key:
            errors.append("Google provider requires an API key (set LLM_API_KEY or GOOGLE_API_KEY)")
    elif config.provider == "openai":
        if not config.base_url:
            errors.append("OpenAI-compatible provider requires base_url")

    if not config.system_model:
        errors.append("system_model cannot be empty")

    return errors


def get_config_path() -> str:
    """Get the path to the LLM config file."""
    return get_tasks_file_path(CONFIG_FILENAME)


def get_model_cache(provider: str, max_age_seconds: int = CACHE_TTL_SECONDS) -> list[ModelInfo] | None:
    """Load cached models for a provider if not expired."""
    path = get_config_path()
    return load_model_cache(path, provider, max_age_seconds)


def get_all_model_caches(
    max_age_seconds: int = CACHE_TTL_SECONDS,
) -> dict[str, list[ModelInfo]]:
    """Load every non-expired cached model list, keyed by provider."""
    path = get_config_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    caches = data.get("model_cache")
    if not isinstance(caches, dict):
        return {}
    result: dict[str, list[ModelInfo]] = {}
    for provider, cache in caches.items():
        if not isinstance(provider, str) or not isinstance(cache, dict):
            continue
        models = load_model_cache(path, provider, max_age_seconds)
        if models:
            result[provider] = models
    return result


def set_model_cache(provider: str, models: list[ModelInfo]) -> None:
    """Save fetched models to cache."""
    path = get_config_path()
    save_model_cache(path, provider, models)


def invalidate_model_cache(provider: str | None = None) -> None:
    """Clear model cache for a provider or all providers."""
    path = get_config_path()
    clear_model_cache(path, provider)


# =============================================================================
# MODEL DISCOVERY
# =============================================================================

DiscoveredModel = tuple[str, str]  # (display_name, model_id)


def discover_ollama_models(base_url: str = "http://localhost:11434") -> list[DiscoveredModel]:
    """Discover models from a running Ollama instance.

    Args:
        base_url: Ollama API base URL (default: http://localhost:11434)

    Returns:
        List of (display_name, model_id) tuples.
    """
    import requests

    models = []

    # Try ollama CLI first (more reliable)
    try:
        result = subprocess.run(
            ["ollama", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            import json as json_mod
            data = json_mod.loads(result.stdout)
            for item in data:
                name = item.get("name", "")
                if name:
                    models.append((f"🦙 {name}", name))
            return models
    except (subprocess.SubprocessError, FileNotFoundError, json.JSONDecodeError):
        pass

    # Fallback to HTTP API
    try:
        resp = requests.get(f"{base_url}/api/tags", timeout=3)
        if resp.status_code == 200:
            data = resp.json()
            for item in data.get("models", []):
                name = item.get("name", "")
                if name:
                    models.append((f"🦙 {name}", name))
    except requests.RequestException:
        pass

    return models


def discover_lm_studio_models(base_url: str = "http://localhost:1234/v1") -> list[DiscoveredModel]:
    """Discover models from a running LM Studio instance.

    Args:
        base_url: LM Studio OpenAI-compatible API base URL

    Returns:
        List of (display_name, model_id) tuples.
    """
    import requests

    try:
        resp = requests.get(f"{base_url}/models", timeout=3)
        if resp.status_code == 200:
            data = resp.json()
            models = []
            for item in data.get("data", []):
                model_id = item.get("id", "")
                if model_id:
                    models.append((f"🖥️ {model_id}", model_id))
            return models
    except requests.RequestException:
        pass
    return []


def discover_local_models() -> list[DiscoveredModel]:
    """Discover all locally available models from known servers.

    Returns:
        Combined list of discovered models with source indicators.
    """
    models = []
    models.extend(discover_ollama_models())
    models.extend(discover_lm_studio_models())
    return models


def get_preset_models() -> list[DiscoveredModel]:
    """Get well-known cloud models from presets (for dropdown suggestions)."""
    models = []
    for preset in list_presets():
        if preset.provider == "openai" and preset.default_model and preset.base_url:
            # Only add cloud presets (not local ones)
            if "localhost" not in preset.base_url and "127.0.0.1" not in preset.base_url:
                models.append((f"☁️ {preset.name}: {preset.default_model}", preset.default_model))
    return models