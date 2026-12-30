"""Local SearXNG instance for the web_search tool.

SearXNG is an optional self-hosted metasearch engine that replaces the
built-in DDGS client. The app can use one the user already runs or install a
small Docker Compose stack under the per-user data directory:

- templates are bundled in the app (``packaging/searxng/``) and pinned to a
  known image tag, so installs do not depend on upstream master;
- ``install_searxng`` writes the compose file, a generated settings file with
  the JSON output format enabled, pulls the image, starts the stack detached
  (``restart: always``) and waits until the JSON API answers;
- ``start_managed``/``auto_heal`` bring an existing managed stack back up;
- ``probe_instance`` distinguishes a usable instance, a SearXNG whose JSON
  format is disabled, a foreign service on the port, and nothing listening.

Installation is Linux-only and requires Docker with the Compose plugin.
Everything that touches the network or Docker is called from a worker thread
by the GUI; failures raise ``SearxngError`` with an actionable message.
"""

from __future__ import annotations

import logging
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests

from system_sl.utils.logging_setup import bound_payload

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
PROBE_TIMEOUT_SECONDS = 2.0
HEALTH_TIMEOUT_SECONDS = 90.0
HEALTH_POLL_SECONDS = 0.5
SEARCH_TIMEOUT_SECONDS = 12.0

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SECRET_PLACEHOLDER = "__SEARXNG_SECRET__"
_SECRET_RE = re.compile(
    r'^\s*secret_key:\s*["\']?([^"\'\s#]+)["\']?\s*$', re.MULTILINE
)


class SearxngError(RuntimeError):
    """A setup, Docker, or health check failure with a user-facing message."""


class SearxngSearchError(SearxngError):
    """A failed query against a SearXNG JSON endpoint."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        connection_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.connection_error = connection_error


@dataclass(frozen=True)
class ProbeResult:
    """What a URL looks like right now."""

    url: str
    #: one of ok, json_disabled, unreachable, port_in_use, invalid
    state: str
    detail: str = ""


@dataclass(frozen=True)
class SetupStatus:
    """Snapshot for the Settings picker."""

    url: str
    state: str
    detail: str = ""
    docker: bool = False
    managed_installed: bool = False
    managed_url: str = ""


def normalize_url(value: object) -> str:
    """Return a clean http(s) base URL, or "" when it is not usable.

    Userinfo, queries, fragments and embedded whitespace are rejected (they
    are never part of a base URL and would be fed back into API paths).
    A pasted ``/search`` suffix is stripped so ``search()`` does not append a
    second one.
    """
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    if parsed.query or parsed.fragment or "?" in raw or "#" in raw:
        return ""
    try:
        parsed.port  # raises ValueError for a malformed port
    except ValueError:
        return ""
    path = parsed.path.rstrip("/")
    if path.endswith("/search"):
        path = path[: -len("/search")].rstrip("/")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{path}"


def data_dir() -> Path:
    """Per-user directory for the managed SearXNG stack."""
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "system-sl" / "searxng"


def compose_path() -> Path:
    return data_dir() / "docker-compose.yml"


def env_path() -> Path:
    return data_dir() / ".env"


def core_config_dir() -> Path:
    return data_dir() / "core-config"


def settings_path() -> Path:
    return core_config_dir() / "settings.yml"


def is_installed() -> bool:
    """True when the managed compose stack and its config are present."""
    return compose_path().is_file() and settings_path().is_file()


def _template_candidates(name: str) -> list[Path]:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        candidates += [base / "searxng" / name, base / "_internal" / "searxng" / name]
    # Source checkout: src/system_sl/services/searxng.py -> repo root.
    repo = Path(__file__).resolve().parents[3] / "packaging" / "searxng" / name
    candidates.append(repo)
    return candidates


def template_text(name: str) -> str:
    """Read one bundled template, failing with a clear message if missing."""
    for candidate in _template_candidates(name):
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8")
            except OSError as exc:
                raise SearxngError(f"Could not read SearXNG template {name}: {exc}") from exc
    raise SearxngError(f"SearXNG template {name} is missing from this build")


def _read_env_port(text: str, default: int = DEFAULT_PORT) -> int:
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "SEARXNG_PORT":
            raw = value.strip()
            if not re.fullmatch(r"[0-9]+", raw):
                return default
            port = int(raw)
            return port if 0 < port < 65536 else default
    return default


def managed_url() -> str:
    """URL the managed stack listens on, from its generated .env."""
    port = DEFAULT_PORT
    for path in (env_path(),):
        try:
            port = _read_env_port(path.read_text(encoding="utf-8"))
        except OSError:
            pass
    return f"http://{DEFAULT_HOST}:{port}"


def _existing_secret() -> str:
    try:
        text = settings_path().read_text(encoding="utf-8")
    except OSError:
        return ""
    match = _SECRET_RE.search(text)
    return match.group(1) if match else ""


def _write_atomic(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staging = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(staging, mode)
        os.replace(staging, path)
    except BaseException:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(staging)
        except OSError:
            pass
        raise


def write_managed_files(port: int = DEFAULT_PORT) -> Path:
    """Write compose, env and settings files for the managed stack."""
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise SearxngError(f"Invalid SearXNG port: {port!r}")
    if not sys.platform.startswith("linux"):
        raise SearxngError("SearXNG installation is only supported on Linux.")

    compose_text = template_text("docker-compose.yml")
    settings_template = template_text("settings.yml")
    secret = _existing_secret() or secrets.token_hex(24)
    settings_text = settings_template.replace(_SECRET_PLACEHOLDER, secret)
    if _SECRET_PLACEHOLDER in settings_text:
        raise SearxngError("The bundled SearXNG settings template is malformed.")

    root = data_dir()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    core_config_dir().mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(core_config_dir(), 0o755)
    except OSError:
        pass

    _write_atomic(compose_path(), compose_text, 0o644)
    _write_atomic(
        env_path(),
        f"SEARXNG_HOST={DEFAULT_HOST}\nSEARXNG_PORT={port}\n",
        0o644,
    )
    _write_atomic(settings_path(), settings_text, 0o600)
    return root


def docker_available() -> bool:
    """True when this is Linux and ``docker compose`` answers."""
    if not sys.platform.startswith("linux"):
        return False
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "compose", "version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def search(
    query: str,
    base_url: str,
    max_results: int = 5,
    timeout: float = SEARCH_TIMEOUT_SECONDS,
) -> list[dict]:
    """Query SearXNG's JSON API and return its raw result dicts."""
    base = normalize_url(base_url)
    if not base:
        log.debug("[searxng] REQ invalid base_url=%r", base_url)
        raise SearxngSearchError(
            f"Invalid SearXNG URL: {base_url!r}",
        )
    params = {"q": query, "format": "json"}
    log.debug(
        "[searxng] REQ GET %s/search params=%s max_results=%s timeout=%s",
        base,
        params,
        max_results,
        timeout,
    )
    started = time.monotonic()
    try:
        response = requests.get(
            f"{base}/search",
            params=params,
            headers={"User-Agent": "system-sl/web-search"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        log.debug(
            "[searxng] ERROR %s after %.0f ms (%s: %s)",
            base,
            (time.monotonic() - started) * 1000,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        raise SearxngSearchError(
            f"SearXNG at {base} is not reachable ({type(exc).__name__}: {exc}). "
            "Start it from Settings → General → Web Search, or check searxng_url.",
            connection_error=True,
        ) from exc

    elapsed_ms = (time.monotonic() - started) * 1000
    log.debug(
        "[searxng] RESP %s status=%s after %.0f ms",
        base,
        response.status_code,
        elapsed_ms,
    )

    if response.status_code == 403:
        log.debug("[searxng] BODY %s", bound_payload(getattr(response, "text", "")))
        raise SearxngSearchError(
            f"SearXNG at {base} returned HTTP 403: JSON output is disabled "
            "(add 'json' to search.formats in settings.yml and restart it)",
            status_code=403,
        )
    if response.status_code != 200:
        log.debug("[searxng] BODY %s", bound_payload(getattr(response, "text", "")))
        raise SearxngSearchError(
            f"SearXNG at {base} returned HTTP {response.status_code}",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        log.debug("[searxng] BODY %s", bound_payload(getattr(response, "text", "")))
        raise SearxngSearchError(
            f"SearXNG at {base} did not return JSON",
            status_code=response.status_code,
        ) from exc
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        log.debug("[searxng] BODY %s", bound_payload(payload))
        raise SearxngSearchError(
            f"SearXNG at {base} returned an unexpected response",
            status_code=response.status_code,
        )
    if max_results > 0:
        results = results[:max_results]
    kept = [item for item in results if isinstance(item, dict)]
    log.debug(
        "[searxng] RESULTS q=%r count=%d body=%s",
        query,
        len(kept),
        bound_payload(payload),
    )
    return kept


def _root_looks_like_searxng(base: str, timeout: float) -> bool:
    try:
        response = requests.get(f"{base}/", timeout=timeout)
    except requests.RequestException:
        return False
    if response.status_code != 200:
        return False
    return "searxng" in (response.text or "").lower()


def probe_instance(url: str, timeout: float = PROBE_TIMEOUT_SECONDS) -> ProbeResult:
    """Classify what is listening at ``url`` without changing anything."""
    base = normalize_url(url)
    if not base:
        log.debug("[searxng] PROBE %r -> invalid", url)
        return ProbeResult(str(url or ""), "invalid", "URL must start with http:// or https://")
    try:
        search("python", base, max_results=1, timeout=timeout)
        log.debug("[searxng] PROBE %s -> ok", base)
        return ProbeResult(base, "ok")
    except SearxngSearchError as exc:
        if exc.connection_error:
            log.debug("[searxng] PROBE %s -> unreachable: %s", base, exc)
            return ProbeResult(base, "unreachable", str(exc))
        # Only an actual JSON-disabled response (403) from a SearXNG page is
        # "json_disabled". A foreign service that happens to mention SearXNG
        # in its error page is still just occupying the port.
        json_disabled = exc.status_code == 403 or (
            exc.status_code == 200 and "did not return JSON" in str(exc)
        )
        if json_disabled and _root_looks_like_searxng(base, timeout):
            log.debug("[searxng] PROBE %s -> json_disabled", base)
            return ProbeResult(
                base,
                "json_disabled",
                f"SearXNG at {base} is running but its JSON output format is disabled.",
            )
        log.debug("[searxng] PROBE %s -> port_in_use: %s", base, exc)
        return ProbeResult(
            base,
            "port_in_use",
            f"{base} answered but does not look like a usable SearXNG instance.",
        )


def setup_status(url: str = DEFAULT_URL) -> SetupStatus:
    """Probe ``url`` and gather the facts the Settings picker needs."""
    base = normalize_url(url) or str(url or "")
    probe = probe_instance(base) if base else ProbeResult(str(url or ""), "invalid", "Invalid URL")
    installed = is_installed()
    return SetupStatus(
        url=base,
        state=probe.state,
        detail=probe.detail,
        docker=docker_available(),
        managed_installed=installed,
        managed_url=managed_url() if installed else "",
    )


def _emit(progress_cb: Callable[[str], None] | None, message: str) -> None:
    if progress_cb is None or not message:
        return
    try:
        progress_cb(message)
    except Exception:  # a UI callback must never break an install
        log.debug("SearXNG progress callback failed", exc_info=True)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise SearxngError("SearXNG operation cancelled")


def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, AttributeError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, AttributeError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _run_command(
    args: list[str],
    cwd: Path,
    progress_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 600.0,
) -> str:
    """Run ``docker compose <args>`` in ``cwd``, streaming output to progress."""
    cmd = ["docker", "compose", *args]
    log.debug("[searxng] CMD %s (cwd=%s)", " ".join(cmd), cwd)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
    except OSError as exc:
        raise SearxngError(f"Could not run {' '.join(cmd)}: {exc}") from exc

    lines: deque[str] = deque(maxlen=25)
    chunks: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                chunks.put(raw)
        finally:
            chunks.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    started = time.monotonic()
    last_emit = 0.0
    try:
        while True:
            _check_cancelled(cancel_event)
            if time.monotonic() - started > timeout:
                _terminate_process(proc)
                raise SearxngError(
                    f"SearXNG setup timed out after {int(timeout)} seconds "
                    f"({' '.join(cmd)})"
                )
            try:
                raw = chunks.get(timeout=0.1)
            except queue.Empty:
                continue
            if raw is None:
                break
            for part in _record_line(raw, lines):
                log.debug("[searxng] docker: %s", part[:500])
                now = time.monotonic()
                if now - last_emit >= 0.2:
                    last_emit = now
                    _emit(progress_cb, part[:240])
        returncode = proc.wait(timeout=5)
    except SearxngError:
        _terminate_process(proc)
        raise
    except Exception as exc:
        _terminate_process(proc)
        raise SearxngError(f"SearXNG setup command failed: {exc}") from exc

    if returncode != 0:
        tail = " | ".join(list(lines)[-6:])
        detail = f": {tail}" if tail else ""
        raise SearxngError(
            f"Docker Compose failed (exit {returncode}, {' '.join(cmd)}){detail}"
        )
    return "\n".join(lines)


def _record_line(raw: str, lines: deque[str]) -> list[str]:
    cleaned = _ANSI_RE.sub("", raw)
    parts = [part.strip() for part in cleaned.replace("\r", "\n").splitlines()]
    kept = []
    for part in parts:
        if not part:
            continue
        lines.append(part)
        kept.append(part)
    return kept


def _compose_down(cwd: Path) -> None:
    """Best-effort stop/remove of containers after a failed attempt."""
    try:
        subprocess.run(
            ["docker", "compose", "down"],
            cwd=str(cwd),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _healthy_url(
    url: str,
    progress_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> str:
    deadline = time.monotonic() + timeout
    detail = ""
    while time.monotonic() < deadline:
        _check_cancelled(cancel_event)
        remaining = deadline - time.monotonic()
        probe = probe_instance(url, timeout=min(PROBE_TIMEOUT_SECONDS, max(0.5, remaining)))
        if probe.state == "ok":
            return probe.url
        if probe.state == "json_disabled":
            raise SearxngError(
                f"SearXNG at {probe.url} started, but its JSON output format is disabled. "
                "Enable 'json' under search.formats in its settings.yml and restart it."
            )
        if probe.state in ("port_in_use", "invalid"):
            raise SearxngError(probe.detail or f"SearXNG at {probe.url} is not usable.")
        detail = probe.detail
        wait = HEALTH_POLL_SECONDS
        if cancel_event is not None:
            if cancel_event.wait(wait):
                raise SearxngError("SearXNG operation cancelled")
        else:
            time.sleep(wait)
    suffix = f" ({detail})" if detail else ""
    raise SearxngError(
        f"SearXNG did not become ready at {url} within {int(timeout)} seconds{suffix}"
    )


def install_searxng(
    port: int = DEFAULT_PORT,
    progress_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Write the managed stack, pull/start it, and wait until JSON answers."""
    if not sys.platform.startswith("linux"):
        raise SearxngError("SearXNG installation is only supported on Linux.")
    if not docker_available():
        raise SearxngError(
            "Docker with the Compose plugin is required to install SearXNG. "
            "Install Docker and try again."
        )

    root = data_dir()
    existed = root.exists()
    started_here = False
    try:
        _emit(progress_cb, "Writing SearXNG configuration...")
        write_managed_files(port)
        _check_cancelled(cancel_event)
        _emit(
            progress_cb,
            "Downloading the SearXNG Docker image (first install can take a few minutes)...",
        )
        _run_command(
            ["pull"],
            root,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            timeout=900.0,
        )
        _check_cancelled(cancel_event)
        _emit(progress_cb, "Starting SearXNG in the background...")
        started_here = True
        _run_command(
            ["up", "-d"],
            root,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            timeout=180.0,
        )
        url = managed_url()
        _emit(progress_cb, "Waiting for SearXNG to answer...")
        _healthy_url(url, progress_cb=progress_cb, cancel_event=cancel_event)
        return url
    except Exception:
        # A pre-existing stack that this run never started (cancelled during
        # the pull) must not be torn down; a fresh install directory that this
        # run created is cleaned up completely.
        if started_here or not existed:
            _compose_down(root)
        if not existed:
            shutil.rmtree(root, ignore_errors=True)
        raise


def start_managed(
    progress_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Start an already-installed managed stack and wait until it answers."""
    if not is_installed():
        raise SearxngError("SearXNG is not installed yet.")
    if not docker_available():
        raise SearxngError(
            "Docker with the Compose plugin is required to run SearXNG. "
            "Install Docker and try again."
        )
    root = data_dir()
    started_here = False
    try:
        _check_cancelled(cancel_event)
        _emit(progress_cb, "Starting SearXNG in the background...")
        started_here = True
        _run_command(
            ["up", "-d"],
            root,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            timeout=180.0,
        )
        url = managed_url()
        _emit(progress_cb, "Waiting for SearXNG to answer...")
        _healthy_url(url, progress_cb=progress_cb, cancel_event=cancel_event)
        return url
    except Exception:
        if started_here:
            _compose_down(root)
        raise


def auto_heal(url: str = DEFAULT_URL) -> bool:
    """Bring the managed stack up when the selected URL is down; never raises."""
    base = normalize_url(url)
    if not base:
        return False
    log.debug("[searxng] AUTO_HEAL checking %s", base)
    try:
        if probe_instance(base, timeout=PROBE_TIMEOUT_SECONDS).state == "ok":
            return True
        if not is_installed() or managed_url() != base:
            return False
        if not docker_available():
            return False
        start_managed()
        return True
    except Exception:
        log.warning("Could not auto-start managed SearXNG at %s", base, exc_info=True)
        return False
