"""Provider-agnostic LLM factory for System-SL chatbot.

Supports:
- Google Gemini (ChatGoogleGenerativeAI)
- OpenAI-compatible APIs (ChatOpenAI): Ollama, LM Studio, vLLM, OpenRouter, Groq, Together, custom endpoints
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

logger = logging.getLogger(__name__)

import httpx

from system_sl.chatbot.presets import (
    PRESETS,
    Provider,
    ProviderPreset,
    get_preset,
    list_preset_items,
    list_presets,
)

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
    from system_sl.chatbot.config import ChatConfig

# Provider SDKs are imported on first use, not at module import. Importing both
# langchain-openai and langchain-google-genai took ~3 s, and this module sits on
# the chat panel's startup path. ``ChatOpenAI``/``ChatGoogleGenerativeAI`` stay
# module attributes (None until resolved) so callers and tests can still patch
# them, but resolving them is deferred to ``create_llm``.
ChatGoogleGenerativeAI = None
ChatOpenAI = None
ReasoningChatOpenAI = None

# HTTP clients and LLM instances are tracked per conversation id. Browser-style
# tabs can stream replies in parallel, so Stop in one tab must close only that
# tab's clients; the old single global registry would cancel another tab's reply.
# The empty key is the legacy/default session used by callers without a tab.
_current_llm_clients: dict[str, tuple[Any, Any]] = {}
_cached_llms: dict[str, BaseChatModel] = {}


def _session_key(session_id: str | None) -> str:
    return session_id or ""


def _set_current_llm_clients(
    session_id: str = "", sync_client: Any = None, async_client: Any = None
) -> None:
    """Register the HTTP client(s) of the LLM answering ``session_id``."""
    _current_llm_clients[_session_key(session_id)] = (sync_client, async_client)


def _clear_current_llm_clients(session_id: str = "") -> None:
    """Forget the tracked clients of one session (or all of them)."""
    if session_id is None:
        _current_llm_clients.clear()
    else:
        _current_llm_clients.pop(_session_key(session_id), None)


def _register_cached_llm(session_id: str, llm: BaseChatModel) -> None:
    """Remember the LLM instance used by ``session_id`` for client access."""
    _cached_llms[_session_key(session_id)] = llm


def register_active_llm(
    session_id: str = "", llm: BaseChatModel | None = None
) -> None:
    """Point one session's registry at the LLM about to answer it.

    Every tab builds its own LLM (with its own HTTP clients). Registering it
    before a turn starts makes ``get_cached_llm_clients(session_id)`` return
    the right clients, so Stop cancels only the stream in that tab.
    """
    if llm is not None:
        _register_cached_llm(session_id, llm)


def get_cached_llm_clients(session_id: str = "") -> tuple[Any, Any]:
    """Get the HTTP client(s) of the LLM answering ``session_id``.

    Returns (sync_client, async_client) or (None, None) if not available.
    For OpenAI-compatible LLMs, returns the httpx.Client / httpx.AsyncClient.
    For Google GenAI, returns the google.genai.Client / its aio attribute.
    """
    llm = _cached_llms.get(_session_key(session_id))
    if llm is None:
        return None, None

    # OpenAI-compatible (ChatOpenAI / ReasoningChatOpenAI) - uses http_client/http_async_client
    if hasattr(llm, "http_client") and hasattr(llm, "http_async_client"):
        return getattr(llm, "http_client", None), getattr(llm, "http_async_client", None)
    # Google GenAI (ChatGoogleGenerativeAI)
    if hasattr(llm, "client"):
        client = getattr(llm, "client", None)
        if client is not None:
            return client, getattr(client, "aio", None)
    return None, None


def cancel_current_stream(session_id: str = "") -> bool:
    """Cancel one session's in-flight stream by closing its HTTP client(s).

    Returns True if a client was closed, False if no stream was tracked for
    that session. Callers should follow up with ``reset_agent_cache`` for the
    same session so its next turn builds a fresh LLM and fresh clients.
    """
    sync_client, async_client = _current_llm_clients.pop(
        _session_key(session_id), (None, None)
    )
    closed = False
    if sync_client is not None:
        try:
            # OpenAI-compatible: httpx.Client has close()
            # Google GenAI: google.genai.Client has close()
            sync_client.close()
            closed = True
        except Exception:
            logger.debug("could not close the LLM client", exc_info=True)
    if async_client is not None:
        try:
            # OpenAI-compatible: httpx.AsyncClient has aclose()
            # Google GenAI: client.aio has aclose()
            import asyncio

            asyncio.run(async_client.aclose())
            closed = True
        except Exception:
            logger.debug("could not close the async LLM client", exc_info=True)
    return closed


def clear_cached_llm(session_id: str | None = None) -> None:
    """Forget cached LLM(s), so the next request creates a fresh one.

    With a session id only that conversation is affected; with ``None`` every
    session is cleared (global config change / explicit settings reload).
    """
    if session_id is None:
        _cached_llms.clear()
        _current_llm_clients.clear()
    else:
        _cached_llms.pop(_session_key(session_id), None)
        _clear_current_llm_clients(session_id)


def _make_reasoning_openai(base: Any) -> Any:
    """Build the ChatOpenAI subclass that keeps provider reasoning text.

    Defined lazily because it must subclass the real ``langchain_openai``
    class, which is only imported on first LLM creation.
    """

    class ReasoningChatOpenAI(base):  # type: ignore[misc,valid-type]
        """ChatOpenAI that keeps provider-specific reasoning text.

        langchain-openai targets the official OpenAI schema and deliberately
        drops non-standard fields such as ``reasoning_content``. Servers like
        LM Studio, vLLM, DeepSeek and Ollama send their thinking there, so we
        lift it into ``additional_kwargs`` where the chat panel can render it.
        """

        def _convert_chunk_to_generation_chunk(
            self, chunk, default_chunk_class, base_generation_info
        ):
            generation_chunk = super()._convert_chunk_to_generation_chunk(
                chunk, default_chunk_class, base_generation_info
            )
            if generation_chunk is None:
                return None

            choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
            if not choices:
                return generation_chunk

            delta = choices[0].get("delta") or {}
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                generation_chunk.message.additional_kwargs["reasoning_content"] = reasoning
            return generation_chunk

    return ReasoningChatOpenAI


def _resolve_provider_classes(provider: str) -> None:
    """Import the provider SDK and define ``ReasoningChatOpenAI`` on first use.

    This is the whole reason importing this module is cheap: the ~1–2 s of
    langchain provider imports happen here, on the first actual LLM build,
    instead of at import time on the GUI startup path. Only the SDK for the
    chosen provider is imported — an OpenAI-compatible setup never pays for
    ``langchain-google-genai``. Module attributes are updated in place so
    callers and tests that replace them keep working.
    """
    global ChatOpenAI, ChatGoogleGenerativeAI, ReasoningChatOpenAI

    if provider == "google":
        if ChatGoogleGenerativeAI is None:
            try:
                from langchain_google_genai import (
                    ChatGoogleGenerativeAI as _ChatGoogle,
                )
            except ImportError:  # pragma: no cover - optional dependency
                _ChatGoogle = None
            ChatGoogleGenerativeAI = _ChatGoogle
        return

    if provider == "openai":
        if ChatOpenAI is None:
            try:
                from langchain_openai import ChatOpenAI as _ChatOpenAI
            except ImportError:  # pragma: no cover - optional dependency
                _ChatOpenAI = None
            ChatOpenAI = _ChatOpenAI
        # Respect a patched ``ReasoningChatOpenAI`` (tests and custom builds).
        if ReasoningChatOpenAI is None and ChatOpenAI is not None:
            ReasoningChatOpenAI = _make_reasoning_openai(ChatOpenAI)


# =============================================================================
# LLM FACTORY
# =============================================================================

class LLMFactoryError(RuntimeError):
    """Raised when LLM creation fails."""


def create_llm(
    provider: Provider,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
    temperature: float | None = 0.0,
    max_tokens: int | None = None,
    session_id: str = "",
    **kwargs,
) -> BaseChatModel:
    """Create a LangChain chat model for the given provider.

    Args:
        provider: "google" or "openai"
        model: Model name (e.g., "gemini-3.5-flash-lite", "llama3.1")
        base_url: Base URL for OpenAI-compatible APIs (required for "openai" provider)
        api_key: API key (required for "google", optional for "openai" if server doesn't need it)
        temperature: Sampling temperature (default 0.0 for deterministic output).
            None omits it from the request, for models that reject it.
        max_tokens: Maximum output tokens (optional, model default if not set)
        session_id: Conversation id the clients belong to, so one tab's Stop
            cannot cancel another tab's stream.
        **kwargs: Additional arguments passed to the model constructor

    Returns:
        A BaseChatModel instance ready for use with LangChain/LangGraph.

    Raises:
        LLMFactoryError: If provider is unknown, required dependencies missing,
            or required parameters are not provided.
    """
    _resolve_provider_classes(provider)

    if provider == "google":
        if ChatGoogleGenerativeAI is None:
            raise LLMFactoryError(
                "langchain-google-genai not installed. Run: pip install langchain-google-genai"
            )
        if not api_key:
            raise LLMFactoryError("Google provider requires an API key (GOOGLE_API_KEY)")
        # Unset options are left out entirely, not sent as null/0: some models
        # refuse a request that names a temperature at all.
        options = {}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens:
            options["max_output_tokens"] = max_tokens
        return ChatGoogleGenerativeAI(
            model=model,
            google_api_key=api_key,
            **options,
            **kwargs,
        )

    elif provider == "openai":
        if ChatOpenAI is None:
            raise LLMFactoryError(
                "langchain-openai not installed. Run: pip install langchain-openai"
            )
        if not base_url:
            raise LLMFactoryError("OpenAI-compatible provider requires base_url")
        # Create dedicated HTTP clients for this LLM instance so we can cancel
        # the in-flight request by closing them.
        http_client = httpx.Client()
        http_async_client = httpx.AsyncClient()
        _set_current_llm_clients(
            session_id, sync_client=http_client, async_client=http_async_client
        )

        options = {}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens:
            options["max_tokens"] = max_tokens
        # langchain_openai only requests usage on streamed replies for the
        # default OpenAI URL; with a custom base_url (OpenRouter, local
        # servers) streams carried no usage, so no tokens or cost were shown.
        options.setdefault("stream_usage", True)
        if "stream_usage" in kwargs:
            options.pop("stream_usage")
        return ReasoningChatOpenAI(
            model=model,
            **options,
            base_url=base_url,
            api_key=api_key or "dummy",
            http_client=http_client,
            http_async_client=http_async_client,
            **kwargs,
        )

    else:
        raise LLMFactoryError(f"Unknown provider: {provider}")


def create_llm_from_config(
    config: "ChatConfig", session_id: str = ""
) -> BaseChatModel:
    """Convenience: create LLM from a ChatConfig object for one session."""
    llm = create_llm(
        provider=config.provider,
        model=config.system_model,
        base_url=config.base_url,
        api_key=config.api_key,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
        session_id=session_id,
    )
    _register_cached_llm(session_id, llm)
    return llm