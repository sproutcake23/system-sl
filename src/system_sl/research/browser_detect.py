"""Find a usable Chromium-family browser already installed on this machine.

Deep Research prefers the user's own browser (zero download) and only falls
back to a Playwright-managed Chromium download when none is found. Two
shapes of "found" matter, because Crawl4AI's ``BrowserConfig`` has no
``executable_path`` (only ``chrome_channel``):

- ``kind="channel"``: branded Chrome/Edge, launched by Playwright channel
  name (``chrome`` / ``msedge``). Crawl4AI can drive these directly.
- ``kind="executable"``: a distro Chromium/Brave binary. Playwright can
  launch it via ``executable_path``, so the worker's direct-Playwright
  engine drives these (see ``research.worker``).

Detection is intentionally shallow — PATH lookup plus the standard install
locations — and never raises: "nothing found" is a normal result that the
caller turns into the bundled-download offer. Firefox is deliberately not
a candidate: Playwright cannot drive a stock Firefox (its build is
patched), so a Firefox-only machine takes the download path.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

# Branded browsers Playwright can launch by channel name, in preference
# order. Edge first on Windows (it is guaranteed present there).
_CHANNEL_CANDIDATES = (
    # (channel, PATH names, Windows relative install paths)
    ("msedge", ("msedge", "microsoft-edge", "microsoft-edge-stable"),
     (r"Microsoft\Edge\Application\msedge.exe",)),
    ("chrome", ("google-chrome", "google-chrome-stable", "chrome"),
     (r"Google\Chrome\Application\chrome.exe",)),
)
# Open-source / fork Chromium binaries, launched by executable path.
_EXECUTABLE_NAMES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "brave",
    "brave-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
    "msedge",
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
            label=str(data.get("label") or "Playwright Chromium (download required)"),
        )


def bundled_choice() -> BrowserChoice:
    """The fallback: Playwright-managed Chromium, downloaded on first use."""
    return BrowserChoice(
        kind="bundled",
        label="Playwright Chromium (download required)",
        channel="chromium",
    )


def research_data_dir() -> Path:
    """Per-user directory for research-worker installs and browser downloads.

    Mirrors ``aw_binaries.data_dir()``'s base-directory logic so all
    downloaded components live side by side under the per-user data dir.
    """
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "system-sl" / "research"


def browsers_dir() -> Path:
    """Where Playwright browser downloads are redirected (PLAYWRIGHT_BROWSERS_PATH)."""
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


def _find_executable() -> BrowserChoice | None:
    for name in _EXECUTABLE_NAMES:
        found = shutil.which(name)
        if found:
            return BrowserChoice(
                kind="executable",
                executable_path=found,
                label=f"System Chromium ({found})",
            )
    if sys.platform.startswith("win"):
        for rel in (
            r"Chromium\Application\chrome.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
        ):
            found_path = _windows_app_path(rel)
            if found_path is not None:
                return BrowserChoice(
                    kind="executable",
                    executable_path=str(found_path),
                    label=f"System Chromium ({found_path})",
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