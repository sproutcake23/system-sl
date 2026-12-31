"""Resolves the separately configured local model into a chat model.

Never falls back to the chat provider. Managed mode owns a loopback
``llama-server`` child (idle-stopped); external modes just use the chosen
LM Studio / Ollama / manual loopback endpoint.
"""

from __future__ import annotations

import atexit
import json
import logging
import threading
import urllib.error
import urllib.request
from typing import Callable

from system_sl.chatbot.local_model_config import (
    LocalModelConfig,
    is_loopback_url,
    load_local_model_config,
)
from system_sl.services import local_llm, model_installer

logger = logging.getLogger(__name__)

LM_STUDIO_BASE_URL = "http://localhost:1234/v1"
OLLAMA_BASE_URL = "http://localhost:11434/v1"
OLLAMA_RAW_BASE_URL = "http://localhost:11434"


class LocalModelUnavailable(RuntimeError):
    """No usable local model is configured/running. Callers skip gracefully."""


def detect_local_models() -> list[dict]:
    """Return detected models as dicts with provider/base_url/model/display."""
    from system_sl.chatbot.config import (
        discover_lm_studio_models,
        discover_ollama_models,
    )

    found: list[dict] = []
    try:
        for display, model_id in discover_lm_studio_models(LM_STUDIO_BASE_URL):
            found.append(
                {
                    "provider": "lmstudio",
                    "base_url": LM_STUDIO_BASE_URL,
                    "model": model_id,
                    "display": f"LM Studio — {display}",
                }
            )
    except Exception:
        logger.debug("LM Studio discovery failed", exc_info=True)
    try:
        for display, model_id in discover_ollama_models(OLLAMA_RAW_BASE_URL):
            found.append(
                {
                    "provider": "ollama",
                    "base_url": OLLAMA_BASE_URL,
                    "model": model_id,
                    "display": f"Ollama — {display}",
                }
            )
    except Exception:
        logger.debug("Ollama discovery failed", exc_info=True)
    saved = load_local_model_config()
    if saved.configured and saved.provider not in ("managed",):
        display = f"Saved — {saved.provider}: {saved.model}"
        if not any(
            f["base_url"] == saved.base_url and f["model"] == saved.model for f in found
        ):
            found.insert(
                0,
                {
                    "provider": saved.provider,
                    "base_url": saved.base_url,
                    "model": saved.model,
                    "display": display,
                },
            )
    return found


def probe_endpoint(base_url: str, *, timeout: float = 3.0) -> bool:
    """True when an OpenAI-compatible ``/models`` answers on a loopback URL."""
    if not is_loopback_url(base_url):
        return False
    base = base_url.rstrip("/")
    candidates = [f"{base}/models"]
    if base.endswith("/v1"):
        candidates.append(f"{base.rsplit('/v1', 1)[0]}/v1/models")
    for url in candidates:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                if response.status == 200:
                    json.loads(response.read().decode("utf-8", errors="ignore") or "{}")
                    return True
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            continue
    return False


class LocalModelService:
    """Singleton-ish owner of the managed server + local chat-model factory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._server: local_llm.LocalLLMServer | None = None
        self._idle_timer: threading.Timer | None = None
        self._config_snapshot: LocalModelConfig | None = None

    # -- managed server lifecycle -------------------------------------
    def _touch_idle(self, idle_seconds: int) -> None:
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            if idle_seconds and idle_seconds > 0:
                timer = threading.Timer(idle_seconds, self.stop_managed)
                timer.daemon = True
                timer.start()
                self._idle_timer = timer

    def stop_managed(self) -> None:
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            server, self._server = self._server, None
            self._config_snapshot = None
        if server is not None:
            server.stop()

    def is_managed_running(self) -> bool:
        return self._server is not None and self._server._process is not None and self._server._process.poll() is None

    def _ensure_managed_server(
        self,
        config: LocalModelConfig,
        *,
        allow_download: bool = False,
        progress_cb=None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str]:
        with self._lock:
            if (
                self._server is not None
                and self._config_snapshot is not None
                and self._config_snapshot.model_key == config.model_key
                and self.is_managed_running()
            ):
                server = self._server
                snapshot = self._config_snapshot
            else:
                server = None
                snapshot = None
        if server is not None:
            self._touch_idle(config.managed_idle_seconds)
            return server.base_url, snapshot.model_key if snapshot else config.model_key

        asset = model_installer.asset_for(config.model_key)

        def _dl_progress(done: int, total: int | None) -> None:
            if progress_cb is None:
                return
            try:
                detail = f" ({done // (1024 * 1024)} / {total // (1024 * 1024)} MB)" if total else ""
                progress_cb(f"Downloading local LLM{detail}…")
            except Exception:
                logger.debug("local model progress callback failed", exc_info=True)

        installed = model_installer.installed_model_path(config.model_key)
        if installed is None and not allow_download:
            raise LocalModelUnavailable(
                "Managed local model is not downloaded yet. Open Settings -> "
                "Local Model and choose Download Qwen3-0.6B (Q8_0)."
            )
        model_path = model_installer.ensure_installed(
            config.model_key, progress_cb=_dl_progress, cancel_event=cancel_event
        )
        try:
            executable = local_llm.ensure_llama_server(
                progress_cb=progress_cb, cancel_event=cancel_event
            )
        except Exception as exc:
            raise LocalModelUnavailable(str(exc)) from exc
        new_server = local_llm.LocalLLMServer(
            model_path,
            executable=executable,
            context_size=int(asset.get("context_size") or local_llm.DEFAULT_CONTEXT_SIZE),
        )
        new_server.start(cancel_event=cancel_event, progress_cb=progress_cb)
        with self._lock:
            # Another thread may have won the race; stop ours if so.
            if self._server is not None and self.is_managed_running():
                winner = self._server
                new_server.stop()
                self._touch_idle(config.managed_idle_seconds)
                return winner.base_url, config.model_key
            self._server = new_server
            self._config_snapshot = LocalModelConfig(
                provider="managed", model_key=config.model_key
            )
        self._touch_idle(config.managed_idle_seconds)
        return new_server.base_url, config.model_key

    # -- public resolution --------------------------------------------
    def resolve_endpoint(
        self,
        config: LocalModelConfig | None = None,
        *,
        allow_download: bool = False,
        progress_cb=None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str]:
        """Return ``(base_url, model_name)`` for the configured local model."""
        cfg = config or load_local_model_config()
        if not cfg.configured:
            raise LocalModelUnavailable(
                "No local model is configured for AI descriptions / link notes. "
                "Open Settings -> Local Model to choose a model."
            )
        errors = cfg.validate()
        if errors:
            raise LocalModelUnavailable("; ".join(errors))
        if cfg.provider == "managed":
            return self._ensure_managed_server(
                cfg,
                allow_download=allow_download,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
        return cfg.base_url.rstrip("/"), cfg.model

    def create_chat_model(
        self,
        *,
        session_id: str = "",
        allow_download: bool = False,
        progress_cb=None,
        cancel_event: threading.Event | None = None,
        _endpoint: tuple[str, str] | None = None,
    ):
        from system_sl.chatbot.llm_factory import create_llm

        base_url, model_name = _endpoint or self.resolve_endpoint(
            allow_download=allow_download,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
        return create_llm(
            provider="openai",
            model=model_name,
            base_url=base_url,
            api_key="local",
            temperature=0.2,
            timeout=120,
            session_id=session_id,
        )

    def get_llm_invoke(
        self,
        *,
        allow_download: bool = False,
        progress_cb=None,
        cancel_event: threading.Event | None = None,
    ) -> Callable[[str], str] | None:
        """Return a prompt->text callable, or None when no local model works."""
        try:
            llm = self.create_chat_model(
                allow_download=allow_download,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
        except Exception:
            logger.debug("local LLM unavailable", exc_info=True)
            return None

        def _invoke(prompt: str) -> str:
            from system_sl.intel.source_planner import _message_text

            return _message_text(llm.invoke(prompt))

        return _invoke

    def ensure_managed_model(
        self,
        model_key: str | None = None,
        *,
        progress_cb=None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Download model + binary if needed and start the managed server."""
        key = model_key or model_installer.DEFAULT_MODEL_KEY
        cfg = LocalModelConfig(provider="managed", model_key=key)
        base_url, _name = self._ensure_managed_server(
            cfg, allow_download=True, progress_cb=progress_cb, cancel_event=cancel_event
        )
        return base_url

    def status(self) -> dict:
        cfg = load_local_model_config()
        info: dict = {
            "configured": cfg.configured,
            "provider": cfg.provider,
            "base_url": cfg.base_url,
            "model": cfg.model,
            "model_key": cfg.model_key,
            "managed_running": self.is_managed_running(),
            "managed_installed": False,
            "managed_path": "",
            "llama_server": local_llm.find_llama_server() or "",
        }
        try:
            st = model_installer.model_status(cfg.model_key)
            info["managed_installed"] = bool(st.get("installed"))
            info["managed_path"] = str(st.get("path") or "")
        except Exception:
            pass
        return info


_service: LocalModelService | None = None
_service_lock = threading.Lock()


def get_local_model_service() -> LocalModelService:
    global _service
    with _service_lock:
        if _service is None:
            _service = LocalModelService()
            atexit.register(_service.stop_managed)
        return _service
