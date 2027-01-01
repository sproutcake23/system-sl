"""Managed ``llama-server`` lifecycle for on-demand local GGUF inference.

A downloaded GGUF is weights only; this module starts ``llama-server`` against
it on a loopback throwaway port with thinking disabled, waits for a genuine
200 from ``/v1/models`` (503 means the model is still loading), and kills the
child process group when the job finishes or is cancelled. Users who already
run Ollama, LM Studio, or another local OpenAI-compatible endpoint are left
alone: the pipeline uses their configured endpoint instead.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from system_sl.services import model_installer

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_CONTEXT_SIZE = 8192
DEFAULT_STARTUP_TIMEOUT = 120.0


class LocalLLMError(RuntimeError):
    """Raised when no usable local inference endpoint can be started."""


def find_llama_server() -> str | None:
    """Return the path to ``llama-server``, or None when unavailable."""
    override = os.environ.get("SYSTEM_SL_LLAMA_SERVER", "").strip()
    if override:
        return override if Path(override).is_file() else None
    on_path = shutil.which("llama-server")
    if on_path:
        return on_path
    try:
        from system_sl.services import llama_server_installer

        return llama_server_installer.find_installed_executable()
    except Exception:
        return None


def ensure_llama_server(progress_cb=None, cancel_event=None) -> str:
    """Return a usable ``llama-server``, downloading the pinned binary if needed."""
    found = find_llama_server()
    if found:
        return found
    from system_sl.services import llama_server_installer

    def _dl_progress(done: int, total: int | None) -> None:
        if progress_cb is None:
            return
        try:
            detail = f" ({done // (1024 * 1024)} / {total // (1024 * 1024)} MB)" if total else ""
            progress_cb(f"Downloading llama-server{detail}…")
        except Exception:
            logger.debug("llama-server progress callback failed", exc_info=True)

    return llama_server_installer.ensure_installed(
        progress_cb=_dl_progress, cancel_event=cancel_event
    )


def pick_free_port(host: str = DEFAULT_HOST) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _terminate(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        else:
            process.terminate()
    except Exception:
        try:
            process.terminate()
        except Exception:
            pass
    try:
        process.wait(timeout=5)
    except Exception:
        try:
            process.kill()
            process.wait(timeout=3)
        except Exception:
            pass


class LocalLLMServer:
    """A single managed ``llama-server`` child process."""

    def __init__(
        self,
        model_path: str | Path,
        *,
        executable: str | None = None,
        host: str = DEFAULT_HOST,
        port: int | None = None,
        context_size: int = DEFAULT_CONTEXT_SIZE,
        threads: int | None = None,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    ) -> None:
        self.model_path = Path(model_path)
        self.executable = executable or find_llama_server()
        self.host = host
        self.port = port or pick_free_port(host)
        self.context_size = int(context_size)
        self.threads = threads
        self.startup_timeout = float(startup_timeout)
        self._process: subprocess.Popen | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def start(
        self,
        *,
        cancel_event: threading.Event | None = None,
        progress_cb=None,
    ) -> "LocalLLMServer":
        if not self.executable:
            raise LocalLLMError(
                "llama-server was not found on PATH and no downloaded copy is "
                "available. Use Settings -> Local Model to download it, or "
                "configure LM Studio/Ollama/a manual local endpoint."
            )
        if not self.model_path.is_file():
            raise LocalLLMError(f"Local LLM weights not found: {self.model_path}")

        cmd = [
            self.executable,
            "-m",
            str(self.model_path),
            "--host",
            self.host,
            "--port",
            str(self.port),
            "-c",
            str(self.context_size),
            "--reasoning",
            "off",
            "--no-webui",
        ]
        if self.threads:
            cmd.extend(["-t", str(self.threads)])
        logger.info("Starting local LLM server on %s", self.base_url)
        try:
            self._process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise LocalLLMError(f"Could not start llama-server: {exc}") from exc

        if progress_cb:
            progress_cb("Starting local LLM server…")
        deadline = time.monotonic() + self.startup_timeout
        probe = f"http://{self.host}:{self.port}/v1/models"
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                self.stop()
                raise LocalLLMError("Local LLM startup cancelled")
            if self._process.poll() is not None:
                status = self._process.returncode
                self.stop()
                raise LocalLLMError(f"llama-server exited with status {status}")
            try:
                with urllib.request.urlopen(probe, timeout=1) as response:
                    if response.status == 200:
                        json.loads(response.read().decode("utf-8"))
                        logger.info("Local LLM server ready at %s", self.base_url)
                        return self
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                pass  # 503 "Loading model" is expected until weights are mapped
            time.sleep(0.3)
        self.stop()
        raise LocalLLMError("llama-server did not become ready in time")

    def stop(self) -> None:
        if self._process is not None:
            _terminate(self._process)
            self._process = None

    def __enter__(self) -> "LocalLLMServer":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()


def is_local_base_url(base_url: str | None) -> bool:
    """Reuse the project's local endpoint notion without importing the chat stack."""
    from system_sl.chatbot.config import _is_local_endpoint

    return bool(_is_local_endpoint(base_url))


def resolve_local_endpoint(
    config=None,
    *,
    allow_download: bool = False,
    model_key: str | None = None,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, str, LocalLLMServer | None]:
    """Return ``(base_url, model_name, owned_server)`` for a local-only pipeline.

    A configured local provider wins (Ollama / LM Studio / vLLM / custom).
    Otherwise, when ``allow_download`` is True, the pinned GGUF is installed
    on demand and served by a managed ``llama-server``. Remote endpoints are
    never selected: goals and tasks must stay on this machine.
    """
    base_url = getattr(config, "base_url", "") or ""
    model_name = getattr(config, "system_model", "") or model_installer.DEFAULT_MODEL_KEY
    if is_local_base_url(base_url):
        return base_url.rstrip("/"), model_name, None
    if not allow_download:
        raise LocalLLMError(
            "A local LLM endpoint is required. Configure one in "
            "Settings -> Local Model, or allow the app to download the pinned local model."
        )
    asset = model_installer.asset_for(model_key)
    if progress_cb:
        progress_cb("Preparing local LLM model…")

    def _download_progress(done: int, total: int | None) -> None:
        if progress_cb is None:
            return
        try:
            detail = f" ({done // (1024 * 1024)} / {total // (1024 * 1024)} MB)" if total else ""
            progress_cb(f"Downloading local LLM{detail}…")
        except Exception:
            logger.debug("local LLM progress callback failed", exc_info=True)

    model_path = model_installer.ensure_installed(
        asset["key"], progress_cb=_download_progress, cancel_event=cancel_event
    )
    try:
        executable = ensure_llama_server(
            progress_cb=lambda msg: progress_cb(msg) if progress_cb else None,
            cancel_event=cancel_event,
        )
    except Exception as exc:
        raise LocalLLMError(str(exc)) from exc
    server = LocalLLMServer(
        model_path,
        executable=executable,
        context_size=int(asset.get("context_size") or DEFAULT_CONTEXT_SIZE),
    )
    server.start(cancel_event=cancel_event, progress_cb=progress_cb)
    return server.base_url, asset["key"], server
