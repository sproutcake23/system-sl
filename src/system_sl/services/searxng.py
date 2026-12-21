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
  format is disabled, a foreign service on the port, and nothing listening;
- ``discover_instance`` falls back to the common local SearXNG ports (8080
  for Docker Compose, 8888 for a manual install) when the configured loopback
  URL does not answer.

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
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
# Common local SearXNG ports: 8080 (Docker Compose / managed stack) and 8888
# (SearXNG's bare-metal default). Discovery only falls back to these when the
# configured loopback URL does not answer.
COMMON_PORTS = (DEFAULT_PORT, 8888)
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
PROBE_TIMEOUT_SECONDS = 3.0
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
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.connection_error = connection_error
        self.timed_out = timed_out


@dataclass(frozen=True)
class ProbeResult:
    """What a URL looks like right now."""

    url: str
    #: one of ok, json_disabled, timeout, unreachable, port_in_use, invalid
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
    """Return a clean http(s) base URL, or "" when it is not usable."""
    if not isinstance(value, str):
        return ""
    url = value.strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return url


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
            try:
                port = int(value.strip())
            except ValueError:
                return default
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
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def write_managed_files(port: int = DEFAULT_PORT) -> Path:
    """Write compose, env and settings files for the managed stack."""
    if not isinstance(port, int) or not 0 < port < 65536:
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


_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)


def _http_get(url: str, **kwargs):
    """GET a URL, keeping environment proxies away from loopback instances."""
    if _is_loopback_url(url) and any(os.environ.get(k) for k in _PROXY_ENV_VARS):
        kwargs["proxies"] = {"http": None, "https": None}
    return requests.get(url, **kwargs)


def search(
    query: str,
    base_url: str,
    max_results: int = 5,
    timeout: float = SEARCH_TIMEOUT_SECONDS,
) -> list[dict]:
    """Query SearXNG's JSON API and return its raw result dicts."""
    base = normalize_url(base_url)
    if not base:
        raise SearxngSearchError(
            f"Invalid SearXNG URL: {base_url!r}",
        )
    try:
        response = _http_get(
            f"{base}/search",
            params={"q": query, "format": "json"},
            headers={"User-Agent": "system-sl/web-search"},
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise SearxngSearchError(
            f"SearXNG at {base} did not answer within {timeout:g} seconds "
            f"({type(exc).__name__}: {exc}). Start it from Settings → General → "
            "Web Search, or check searxng_url.",
            connection_error=True,
            timed_out=True,
        ) from exc
    except requests.RequestException as exc:
        raise SearxngSearchError(
            f"SearXNG at {base} is not reachable ({type(exc).__name__}: {exc}). "
            "Start it from Settings → General → Web Search, or check searxng_url.",
            connection_error=True,
        ) from exc

    if response.status_code == 403:
        raise SearxngSearchError(
            f"SearXNG at {base} returned HTTP 403: JSON output is disabled "
            "(add 'json' to search.formats in settings.yml and restart it)",
            status_code=403,
        )
    if response.status_code != 200:
        raise SearxngSearchError(
            f"SearXNG at {base} returned HTTP {response.status_code}",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise SearxngSearchError(
            f"SearXNG at {base} did not return JSON",
            status_code=response.status_code,
        ) from exc
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise SearxngSearchError(
            f"SearXNG at {base} returned an unexpected response",
            status_code=response.status_code,
        )
    if max_results > 0:
        results = results[:max_results]
    return [item for item in results if isinstance(item, dict)]


def _root_looks_like_searxng(base: str, timeout: float) -> bool:
    try:
        response = _http_get(f"{base}/", timeout=timeout)
    except requests.RequestException:
        return False
    if response.status_code != 200:
        return False
    return "searxng" in (response.text or "").lower()


def probe_instance(url: str, timeout: float = PROBE_TIMEOUT_SECONDS) -> ProbeResult:
    """Classify what is listening at ``url`` without changing anything."""
    base = normalize_url(url)
    if not base:
        return ProbeResult(str(url or ""), "invalid", "URL must start with http:// or https://")
    try:
        search("python", base, max_results=1, timeout=timeout)
        return ProbeResult(base, "ok")
    except SearxngSearchError as exc:
        if exc.connection_error and not exc.timed_out:
            return ProbeResult(base, "unreachable", str(exc))
        if exc.connection_error and exc.timed_out:
            # A live SearXNG can take longer than a short probe timeout to
            # answer a search query while its root page responds at once.
            if not _root_looks_like_searxng(base, timeout):
                return ProbeResult(base, "unreachable", str(exc))
            try:
                search(
                    "python",
                    base,
                    max_results=1,
                    timeout=SEARCH_TIMEOUT_SECONDS,
                )
                return ProbeResult(base, "ok")
            except SearxngSearchError as retry_exc:
                if retry_exc.connection_error:
                    if not retry_exc.timed_out:
                        return ProbeResult(base, "unreachable", str(retry_exc))
                    return ProbeResult(
                        base,
                        "timeout",
                        f"SearXNG at {base} is running, but its JSON API did not "
                        f"answer within {SEARCH_TIMEOUT_SECONDS:g} seconds.",
                    )
                exc = retry_exc
        if _root_looks_like_searxng(base, timeout):
            return ProbeResult(
                base,
                "json_disabled",
                f"SearXNG at {base} is running but its JSON output format is disabled.",
            )
        return ProbeResult(
            base,
            "port_in_use",
            f"{base} answered but does not look like a usable SearXNG instance.",
        )


def _is_loopback_url(url: str) -> bool:
    """True when ``url`` points at this machine's loopback interface."""
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1") or host.startswith("127.")


def _candidate_urls(base: str) -> list[str]:
    """Common loopback URLs to try besides the already probed URL."""
    try:
        parsed = urlparse(base)
        current_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return []
    scheme = parsed.scheme or "http"
    configured_host = (parsed.hostname or DEFAULT_HOST).strip().lower()
    hosts = [configured_host]
    for host in _LOOPBACK_HOSTS:
        if host not in hosts:
            hosts.append(host)

    def _format_host(host: str) -> str:
        if ":" in host and not host.startswith("["):
            return f"[{host}]"
        return host

    def _url(host: str, port: int) -> str:
        return f"{scheme}://{_format_host(host)}:{port}"

    urls: list[str] = []
    # Other common ports on the configured host first (8080 <-> 8888).
    for port in COMMON_PORTS:
        if port != current_port:
            urls.append(_url(configured_host, port))
    # Then alternate loopback names/IPv6: a manual install may listen only on
    # localhost or ::1, so try the same port on the other loopback hosts too.
    alt_ports = list(COMMON_PORTS)
    if current_port not in alt_ports:
        alt_ports.append(current_port)
    for host in hosts[1:]:
        for port in alt_ports:
            candidate = _url(host, port)
            if candidate not in urls:
                urls.append(candidate)
    return urls


def discover_instance(
    url: str, timeout: float = PROBE_TIMEOUT_SECONDS
) -> ProbeResult:
    """Probe ``url`` and, for a dead loopback URL, try common local ports.

    The configured URL always wins when it is usable. When it is unreachable
    (or occupied by a foreign service), try the other common local SearXNG
    ports and loopback host names and adopt the first usable instance. A
    ``json_disabled`` or ``timeout`` instance is surfaced rather than skipped
    so the user can fix or keep their instance instead of being prompted to
    install a second one.
    """
    base = normalize_url(url)
    if not base:
        return probe_instance(url, timeout=timeout)
    primary = probe_instance(base, timeout=timeout)
    if primary.state in ("ok", "json_disabled"):
        return primary
    if primary.state not in ("unreachable", "port_in_use"):
        return primary
    if not _is_loopback_url(base):
        return primary
    fallback: ProbeResult | None = None
    for candidate in _candidate_urls(base):
        probe = probe_instance(candidate, timeout=timeout)
        if probe.state == "ok":
            return probe
        if probe.state in ("json_disabled", "timeout") and fallback is None:
            fallback = probe
    return fallback or primary


def setup_status(url: str = DEFAULT_URL) -> SetupStatus:
    """Probe ``url`` and gather the facts the Settings picker needs."""
    base = normalize_url(url) or str(url or "")
    installed = is_installed()
    managed = managed_url() if installed else ""
    if not base:
        probe = ProbeResult(str(url or ""), "invalid", "Invalid URL")
    elif installed and managed == base:
        # An installed managed stack owns this URL; let auto-heal start it
        # instead of switching to an unrelated instance on another port.
        probe = probe_instance(base)
    else:
        probe = discover_instance(base)
    return SetupStatus(
        url=probe.url,
        state=probe.state,
        detail=probe.detail,
        docker=docker_available(),
        managed_installed=installed,
        managed_url=managed,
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
        if started_here or is_installed():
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
    try:
        _check_cancelled(cancel_event)
        _emit(progress_cb, "Starting SearXNG in the background...")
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
        _compose_down(root)
        raise


def auto_heal(url: str = DEFAULT_URL) -> bool:
    """Bring the managed stack up when the selected URL is down; never raises."""
    base = normalize_url(url)
    if not base:
        return False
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
