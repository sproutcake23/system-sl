"""Find a usable Chromium-family browser already installed on this machine.

Deep Research prefers the user's own browser (zero download) and only offers
an optional Chrome Headless Shell download when none is found. Two shapes of
"found" matter, because the worker launches the browser itself and then hands
Spider a CDP endpoint (see ``research.browser_launch``):

- ``kind="channel"``: branded Chrome/Edge, resolved to its executable path.
- ``kind="executable"``: a distro Chromium/Brave/... binary.

Detection is intentionally shallow — PATH lookup plus the standard install
locations — and never raises: "nothing found" is a normal result that the
caller turns into the optional-download offer. Firefox is deliberately not a
candidate: Spider drives Chrome DevTools Protocol, which stock Firefox does
not speak.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

# Branded Chromium browsers resolved by executable name, in preference
# order. Edge first on Windows (it is guaranteed present there).
_CHANNEL_CANDIDATES = (
    # (channel, PATH names, Windows relative install paths)
    ("msedge", ("msedge", "microsoft-edge", "microsoft-edge-stable"),
     (r"Microsoft\Edge\Application\msedge.exe",)),
    ("chrome", ("google-chrome", "google-chrome-stable", "chrome"),
     (r"Google\Chrome\Application\chrome.exe",)),
)
# Chromium-family binaries, launched by executable path for Spider's CDP
# connection (any Chromium fork speaks CDP; stock Firefox/WebKit deliberately absent).
# Labels are for display/diagnostics; order is the preference order.
_EXECUTABLE_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Chromium", ("chromium", "chromium-browser")),
    ("ungoogled-chromium", ("ungoogled-chromium", "ungoogled-chromium-browser")),
    ("Thorium", ("thorium", "thorium-browser")),
    ("Google Chrome", ("google-chrome", "google-chrome-stable", "google-chrome-beta", "google-chrome-unstable")),
    ("Brave", ("brave", "brave-browser")),
    ("Vivaldi", ("vivaldi", "vivaldi-stable")),
    ("Opera", ("opera", "opera-stable")),
    ("Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta", "msedge")),
    ("Yandex Browser", ("yandex-browser", "yandex")),
    ("Helium", ("helium", "helium-browser")),
    ("Slimjet", ("slimjet",)),
    ("Maxthon", ("maxthon",)),
    ("Naver Whale", ("naver-whale", "whale")),
    ("Torch", ("torch",)),
)
# Flatpak/snap/desktop-packaging install locations PATH lookups miss.
_KNOWN_LINUX_PATHS: tuple[tuple[str, str], ...] = (
    ("Google Chrome", "/opt/google/chrome/chrome"),
    ("Brave", "/opt/brave-bin/brave"),
    ("Vivaldi", "/opt/vivaldi/vivaldi"),
    ("Opera", "/opt/opera/opera"),
    ("Chromium", "/snap/bin/chromium"),
    ("Brave", "/snap/bin/brave"),
    ("Opera", "/snap/bin/opera"),
    ("Vivaldi", "/snap/bin/vivaldi"),
    ("Google Chrome (Flatpak)", "/var/lib/flatpak/exports/bin/com.google.Chrome"),
    ("Chromium (Flatpak)", "/var/lib/flatpak/exports/bin/org.chromium.Chromium"),
    ("Brave (Flatpak)", "/var/lib/flatpak/exports/bin/com.brave.Browser"),
    ("Vivaldi (Flatpak)", "/var/lib/flatpak/exports/bin/com.vivaldi.Vivaldi"),
    ("ungoogled-chromium (Flatpak)", "/var/lib/flatpak/exports/bin/com.github.Eloston.UngoogledChromium"),
)
_KNOWN_MAC_PATHS: tuple[tuple[str, str], ...] = (
    ("Google Chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    ("Chromium", "/Applications/Chromium.app/Contents/MacOS/Chromium"),
    ("Brave", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
    ("Microsoft Edge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
    ("Vivaldi", "/Applications/Vivaldi.app/Contents/MacOS/Vivaldi"),
    ("Opera", "/Applications/Opera.app/Contents/MacOS/Opera"),
    ("Arc", "/Applications/Arc.app/Contents/MacOS/Arc"),
)
# Windows paths relative to Program Files / LocalAppData roots.
_KNOWN_WINDOWS_PATHS: tuple[tuple[str, str], ...] = (
    ("Chromium", r"Chromium\Application\chrome.exe"),
    ("Brave", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("Vivaldi", r"Vivaldi\Application\vivaldi.exe"),
    ("Opera", r"Opera\launcher.exe"),
    ("Yandex Browser", r"Yandex\Application\browser.exe"),
    ("Arc", r"Programs\Arc\Arc.exe"),
)


@dataclass(frozen=True)
class BrowserChoice:
    """How the research worker should obtain a browser."""

    kind: str  # "channel" | "executable" | "bundled"
    label: str
    channel: str = ""
    executable_path: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "channel": self.channel,
            "executable_path": self.executable_path,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: object) -> "BrowserChoice":
        if not isinstance(data, dict):
            return bundled_choice()
        kind = str(data.get("kind") or "bundled")
        if kind not in ("channel", "executable", "bundled"):
            kind = "bundled"
        return cls(
            kind=kind,
            channel=str(data.get("channel") or ""),
            executable_path=str(data.get("executable_path") or ""),
            label=str(data.get("label") or "Chrome Headless Shell (download required)"),
        )


def bundled_choice() -> BrowserChoice:
    """The fallback: optional Chrome Headless Shell download (Spider/CDP)."""
    label = "Chrome Headless Shell (download required)"
    try:
        from system_sl.research.browser_install import installed_browser_path

        if installed_browser_path() is not None:
            label = "Chrome Headless Shell (optional download)"
    except Exception:
        pass
    return BrowserChoice(
        kind="bundled",
        label=label,
        channel="chromium",
    )


def resolve_channel_path(channel: str) -> Path | None:
    """Resolve a branded channel name ("chrome"/"msedge") to an executable path."""
    for name, path_names, windows_rel in _CHANNEL_CANDIDATES:
        if name != channel:
            continue
        for path_name in path_names:
            found = shutil.which(path_name)
            if found:
                return Path(found)
        if sys.platform.startswith("win"):
            for rel in windows_rel:
                found_path = _windows_app_path(rel)
                if found_path is not None:
                    return found_path
    return None


def research_data_dir() -> Path:
    """Per-user directory for research-worker installs and browser downloads.

    Mirrors ``aw_binaries.data_dir()``'s base-directory logic so all
    downloaded components live side by side under the per-user data dir.
    """
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "system-sl" / "research"


def browsers_dir() -> Path:
    """Per-user directory for the optional Chrome Headless Shell download."""
    return research_data_dir() / "browsers"


def _windows_app_path(relative: str) -> Path | None:
    for root_name in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        root = os.environ.get(root_name)
        if root:
            candidate = Path(root) / relative
            if candidate.is_file():
                return candidate
    return None


def _find_channel() -> BrowserChoice | None:
    for channel, path_names, windows_rel in _CHANNEL_CANDIDATES:
        for name in path_names:
            found = shutil.which(name)
            if found:
                return BrowserChoice(
                    kind="channel",
                    channel=channel,
                    label=f"System {channel} ({found})",
                )
        if sys.platform.startswith("win"):
            for rel in windows_rel:
                found_path = _windows_app_path(rel)
                if found_path is not None:
                    return BrowserChoice(
                        kind="channel",
                        channel=channel,
                        label=f"System {channel} ({found_path})",
                    )
    return None


def _known_executable_paths() -> list[tuple[str, Path]]:
    """Installed-browser locations PATH lookup misses (packaging-specific)."""
    found: list[tuple[str, Path]] = []
    user_flatpak = Path.home() / ".local" / "share" / "flatpak" / "exports" / "bin"
    if sys.platform.startswith("linux"):
        entries = list(_KNOWN_LINUX_PATHS)
        for label, path in entries:
            if "flatpak" in path:
                # Also check the per-user Flatpak install mirror.
                found.append((label, Path(path)))
                found.append((label, user_flatpak / Path(path).name))
            else:
                found.append((label, Path(path)))
    elif sys.platform == "darwin":
        found.extend((label, Path(path)) for label, path in _KNOWN_MAC_PATHS)
    elif sys.platform.startswith("win"):
        for label, rel in _KNOWN_WINDOWS_PATHS:
            resolved = _windows_app_path(rel)
            if resolved is not None:
                found.append((label, resolved))
    return found


def _find_executable() -> BrowserChoice | None:
    for label, names in _EXECUTABLE_CANDIDATES:
        for name in names:
            found = shutil.which(name)
            if found:
                return BrowserChoice(
                    kind="executable",
                    executable_path=found,
                    label=f"System {label} ({found})",
                )
    for label, path in _known_executable_paths():
        if path.is_file():
            return BrowserChoice(
                kind="executable",
                executable_path=str(path),
                label=f"System {label} ({path})",
            )
    return None


def detect_system_browser() -> BrowserChoice:
    """Return the best already-installed browser, or the bundled fallback."""
    channel = _find_channel()
    if channel is not None:
        return channel
    executable = _find_executable()
    if executable is not None:
        return executable
    return bundled_choice()