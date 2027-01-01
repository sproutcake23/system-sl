"""ActivityWatch provider facade: managed, external, or off.

The app used to own exactly one ActivityWatch: the bundled components it
spawned and configured. That coupling made every consumer (startup hooks, install
cleanup, the settings UI, and soon the database sync) know about the bundled
binaries. This module is the seam:

- ``managed``  -- we downloaded the pinned components (see ``aw_installer``)
  and the existing daemon lifecycle in ``aw_daemon`` runs them.
- ``external`` -- the user already runs an ActivityWatch server (their own
  install). We only ever talk to its HTTP API; we never start, stop, or
  configure it.
- ``off``      -- tracking disabled; nothing is probed or started.

The on/off switch stays the legacy ``enabled`` key in ``aw_settings.json``
(default on for managed, for back-compat). ``mode`` records the source.
"""

from __future__ import annotations

import shutil
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from system_sl.services import aw_binaries, aw_daemon, aw_env

MODE_OFF = "off"
MODE_MANAGED = "managed"
MODE_EXTERNAL = "external"
MODES = (MODE_OFF, MODE_MANAGED, MODE_EXTERNAL)

DEFAULT_EXTERNAL_URL = "http://127.0.0.1:5600"
_SYSTEM_BINARY_NAMES = ("aw-server-rust", "aw-server")
_SYSTEM_BINARY_NAMES_WINDOWS = ("aw-server-rust.exe", "aw-server.exe")


def resolve_mode(settings: dict | None = None) -> str:
    """Return the configured source: managed, external, or off.

    An explicit ``mode`` key wins. Files written before modes existed only
    carry ``enabled``: on (or absent, which defaults on) means managed,
    explicitly off means off.
    """
    if settings is None:
        settings = aw_daemon.load_aw_settings()
    mode = settings.get("mode")
    if mode in MODES:
        return mode
    return MODE_MANAGED if settings.get("enabled", True) else MODE_OFF


def set_aw_mode(
    mode: str,
    external_url: str | None = None,
    *,
    enabled: bool | None = None,
) -> None:
    if mode not in MODES:
        raise ValueError(f"Unknown ActivityWatch mode: {mode}")
    values: dict = {"mode": mode}
    if external_url:
        values["external_url"] = external_url.rstrip("/")
    if enabled is not None:
        values["enabled"] = bool(enabled)
    aw_daemon.update_aw_settings(values)


def mark_install_prompt_dismissed() -> None:
    """Remember that the first-run install offer was answered or declined."""
    aw_daemon.update_aw_settings({"install_prompt_dismissed": True})


def probe_server(base_url: str, timeout: float = 1.0) -> bool:
    """True when an ActivityWatch server answers ``/api/0/info`` at base_url."""
    try:
        with urllib.request.urlopen(
            f"{base_url.rstrip('/')}/api/0/info", timeout=timeout
        ) as response:
            return response.status == 200
    except Exception:
        return False


def _managed_installed() -> bool:
    """True when every managed component executable is present and runnable.

    Linux uses the flat ``bin/<name>`` layout; Windows keeps each component
    in its own directory (``bin/<component>/<name>.exe``) because the official
    watchers are PyInstaller one-dir bundles. ``binary_path`` knows both.
    """
    return all(
        aw_binaries.is_executable(aw_binaries.binary_path(name))
        for name in aw_binaries.binary_names()
    )


def find_system_binary() -> str | None:
    """An aw-server found on PATH (a distro or manual install), if any."""
    names = (
        _SYSTEM_BINARY_NAMES_WINDOWS
        if aw_binaries.is_windows()
        else _SYSTEM_BINARY_NAMES
    )
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


@dataclass(frozen=True)
class Detection:
    """What exists on this machine, independent of what we started."""

    server_running: bool
    managed_installed: bool
    system_binary: str | None
    mode: str
    server_url: str | None = None

    @property
    def has_anything(self) -> bool:
        return bool(self.server_running or self.managed_installed or self.system_binary)


def detect_aw(settings: dict | None = None) -> Detection:
    """Probe for a running server and locally installed binaries."""
    if settings is None:
        settings = aw_daemon.load_aw_settings()
    mode = resolve_mode(settings)
    server_url: str | None = None
    if mode == MODE_EXTERNAL:
        configured = settings.get("external_url") or DEFAULT_EXTERNAL_URL
        candidates = [configured]
        managed_port = settings.get("port") or aw_daemon.default_port()
        for cand in (f"http://127.0.0.1:{managed_port}", DEFAULT_EXTERNAL_URL):
            if cand not in candidates:
                candidates.append(cand)
        server_url = next(
            (u for u in candidates if probe_server(u, timeout=0.5)), None
        )
        server_running = server_url is not None
    else:
        server_running = aw_daemon.is_aw_server_alive(settings.get("port"))
        if server_running:
            port = settings.get("port") or aw_daemon.default_port()
            server_url = f"http://127.0.0.1:{port}"
        elif probe_server(DEFAULT_EXTERNAL_URL, timeout=0.5):
            # Upstream ActivityWatch uses port 5600; adopt it as external
            # instead of offering a managed install.
            server_running = True
            server_url = DEFAULT_EXTERNAL_URL
    return Detection(
        server_running=server_running,
        managed_installed=_managed_installed(),
        system_binary=find_system_binary(),
        mode=mode,
        server_url=server_url,
    )


def should_offer_install(
    settings: dict | None = None,
    detection: Detection | None = None,
    *,
    supported: bool = True,
) -> bool:
    """True when a first-run install offer is appropriate.

    Never nag: only on supported platforms, only when nothing usable was
    found, only when the user has not already chosen external, and only
    until the offer has been answered once.
    """
    if not supported:
        return False
    if settings is None:
        settings = aw_daemon.load_aw_settings()
    if settings.get("install_prompt_dismissed"):
        return False
    if resolve_mode(settings) == MODE_EXTERNAL:
        return False
    detection = detection or detect_aw(settings)
    return not detection.has_anything


class ManagedProvider:
    """The components we downloaded and run ourselves (``aw_daemon`` lifecycle)."""

    mode = MODE_MANAGED

    def is_enabled(self) -> bool:
        return aw_daemon.is_aw_user_enabled()

    def enable(self) -> str:
        set_aw_mode(MODE_MANAGED, enabled=True)
        return aw_daemon.enable_activitywatch()

    def disable(self) -> None:
        set_aw_mode(MODE_MANAGED)
        aw_daemon.disable_activitywatch()

    def is_server_alive(self) -> bool:
        return aw_daemon.is_aw_server_alive()

    def status(self) -> dict:
        return {
            **aw_daemon.activitywatch_status(),
            "mode": MODE_MANAGED,
            "provider": MODE_MANAGED,
            "external_url": None,
        }


class ExternalProvider:
    """A server the user runs themselves; API-only, never managed."""

    mode = MODE_EXTERNAL

    def __init__(self, base_url: str):
        self.base_url = (base_url or DEFAULT_EXTERNAL_URL).rstrip("/")

    def is_enabled(self) -> bool:
        return bool(aw_daemon.load_aw_settings().get("enabled", True))

    def enable(self) -> str:
        set_aw_mode(MODE_EXTERNAL, self.base_url, enabled=True)
        return ""

    def disable(self) -> None:
        set_aw_mode(MODE_EXTERNAL, self.base_url, enabled=False)

    def is_server_alive(self) -> bool:
        return probe_server(self.base_url)

    def status(self) -> dict:
        alive = self.is_server_alive()
        return {
            "supported": aw_env.support_status().supported,
            "enabled": self.is_enabled(),
            "daemon_running": False,
            "server_alive": alive,
            "port": urllib.parse.urlparse(self.base_url).port,
            "db_path": None,
            "autostart": "external",
            "session": aw_env.detect_session(),
            "upstream_activitywatch": alive,
            "mode": MODE_EXTERNAL,
            "provider": MODE_EXTERNAL,
            "external_url": self.base_url,
        }


class OffProvider:
    """Tracking off. Enabling from here transitions to managed."""

    mode = MODE_OFF

    def is_enabled(self) -> bool:
        return False

    def enable(self) -> str:
        return ManagedProvider().enable()

    def disable(self) -> None:
        set_aw_mode(MODE_OFF, enabled=False)

    def is_server_alive(self) -> bool:
        return False

    def status(self) -> dict:
        return {
            "supported": aw_env.support_status().supported,
            "enabled": False,
            "daemon_running": False,
            "server_alive": False,
            "port": None,
            "db_path": None,
            "autostart": "none",
            "session": aw_env.detect_session(),
            "upstream_activitywatch": False,
            "mode": MODE_OFF,
            "provider": MODE_OFF,
            "external_url": None,
        }


def get_provider(settings: dict | None = None):
    """Return the provider for the configured mode."""
    if settings is None:
        settings = aw_daemon.load_aw_settings()
    mode = resolve_mode(settings)
    if mode == MODE_EXTERNAL:
        return ExternalProvider(
            settings.get("external_url") or DEFAULT_EXTERNAL_URL
        )
    if mode == MODE_OFF:
        return OffProvider()
    return ManagedProvider()