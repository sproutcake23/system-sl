"""Optional on-demand Chrome Headless Shell download for Deep Research.

Spider drives Chrome/Chromium over CDP, so JS-heavy pages need a
Chromium-family browser. Most machines already have one (Chrome, Edge,
Chromium, Brave, ...); Firefox-only systems have none and Spider cannot
drive Gecko. Rather than bundling a browser (or the Playwright driver that
used to download one), the app offers this small optional download:
Google's official *Chrome for Testing* ``chrome-headless-shell`` build,
pinned by version, URL, size and SHA-256 in
``packaging/research/browser_manifest.json`` and installed into
``~/.local/share/system-sl/research/browsers/``.

The headless binary is launched by ``research.browser_launch``; the worker
archive still contains no browser payload.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import secrets
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from system_sl.research.browser_detect import browsers_dir

log = logging.getLogger(__name__)

BROWSER_MANIFEST_NAME = "browser_manifest.json"
PLACEHOLDER_HASH = "0" * 64
MAX_BROWSER_ARCHIVE_BYTES = 300 * 1024 * 1024


class BrowserInstallError(RuntimeError):
    """Any failure that must stop the browser install instead of running it."""


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and value != PLACEHOLDER_HASH
        and all(ch in "0123456789abcdef" for ch in value.lower())
    )


def platform_key() -> str:
    machine = (platform.machine() or "").lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(
        machine, machine
    )
    system = "windows" if sys.platform.startswith("win") else "linux"
    return f"{system}_{arch}"


def browser_binary_name() -> str:
    return "chrome-headless-shell.exe" if sys.platform.startswith("win") else "chrome-headless-shell"


def browser_root() -> Path:
    return browsers_dir() / "chrome-headless-shell"


def _manifest_candidates() -> list[Path]:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        candidates += [
            base / "research" / BROWSER_MANIFEST_NAME,
            base / "_internal" / "research" / BROWSER_MANIFEST_NAME,
        ]
    repo = Path(__file__).resolve().parents[3] / "packaging" / "research" / BROWSER_MANIFEST_NAME
    candidates.append(repo)
    return candidates


def load_browser_manifest() -> dict:
    for candidate in _manifest_candidates():
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise BrowserInstallError(f"Browser manifest is unreadable: {exc}") from exc
            if isinstance(data, dict):
                return data
            raise BrowserInstallError("Browser manifest is malformed")
    raise BrowserInstallError("Browser manifest not found")


def asset_for(manifest: dict, key: str | None = None) -> dict:
    key = key or platform_key()
    release = manifest.get("release") if isinstance(manifest, dict) else None
    assets = release.get("assets") if isinstance(release, dict) else None
    entry = assets.get(key) if isinstance(assets, dict) else None
    if not isinstance(entry, dict):
        raise BrowserInstallError(
            f"No optional browser download for this platform ({key}) in the bundled manifest"
        )
    url = entry.get("url")
    digest = entry.get("sha256")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise BrowserInstallError("The browser manifest has no valid download URL")
    if not _valid_sha256(digest):
        raise BrowserInstallError("The browser manifest does not pin a checksum yet")
    size = entry.get("size")
    return {
        "url": url,
        "sha256": str(digest).lower(),
        "size": size if isinstance(size, int) and size > 0 else None,
    }


def installed_browser_path(manifest: dict | None = None) -> Path | None:
    """The installed headless-shell executable for the manifest version, if any."""
    try:
        manifest = manifest if manifest is not None else load_browser_manifest()
    except BrowserInstallError:
        return None
    version = str(manifest.get("browser_version") or "")
    if not version:
        return None
    root = browser_root() / version
    if not root.is_dir():
        return None
    direct = root / browser_binary_name()
    if direct.is_file():
        return direct
    for candidate in root.rglob(browser_binary_name()):
        if candidate.is_file():
            return candidate
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_browser_installed(
    progress_cb=None,
    cancel_event=None,
    manifest: dict | None = None,
) -> Path:
    """Return the installed headless-shell binary, downloading it if needed."""
    from system_sl.services.research_installer import _safe_extract, download

    manifest = manifest if manifest is not None else load_browser_manifest()
    version = str(manifest.get("browser_version") or "")
    if not version:
        raise BrowserInstallError("The browser manifest pins no version")
    existing = installed_browser_path(manifest)
    if existing is not None:
        return existing

    asset = asset_for(manifest)
    root = browser_root()
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".staging-browser-{version}-", dir=root))
    try:
        archive = staging / "browser.zip"
        try:
            download(
                asset["url"],
                archive,
                progress_cb,
                cancel_event=cancel_event,
                max_bytes=MAX_BROWSER_ARCHIVE_BYTES,
                user_agent="system-sl/research-browser-installer",
            )
        except Exception as exc:  # ResearchInstallError or transport failures
            raise BrowserInstallError(str(exc)) from exc
        actual = _sha256_file(archive)
        if actual.lower() != asset["sha256"]:
            raise BrowserInstallError(
                "Browser download failed its checksum verification; not installing it"
            )
        extract_dir = staging / "extracted"
        _safe_extract(archive, extract_dir)
        binary_name = browser_binary_name()
        binaries = [path for path in extract_dir.rglob(binary_name) if path.is_file()]
        if not binaries:
            raise BrowserInstallError("Browser archive does not contain the headless shell binary")
        binary = binaries[0]
        try:
            binary.chmod(binary.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass

        destination = root / version
        backup: Path | None = None
        if destination.exists() or destination.is_symlink():
            backup = root / f".backup-{version}-{os.getpid()}-{secrets.token_hex(4)}"
            os.replace(destination, backup)
        try:
            os.replace(extract_dir, destination)
        except Exception:
            if (
                backup is not None
                and (backup.exists() or backup.is_symlink())
                and not destination.exists()
                and not destination.is_symlink()
            ):
                try:
                    os.replace(backup, destination)
                except OSError:
                    log.warning("could not restore previous research browser", exc_info=True)
            raise
        else:
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
        installed = installed_browser_path(manifest)
        if installed is None:
            raise BrowserInstallError("Installed browser binary could not be located")
        return installed
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def remove_installed_browser() -> bool:
    root = browser_root()
    if not root.exists():
        return False
    shutil.rmtree(root, ignore_errors=True)
    return not root.exists()


def browser_status() -> dict:
    """Snapshot for UI/settings: configured, installed, version, download size."""
    try:
        manifest: dict | None = load_browser_manifest()
    except BrowserInstallError:
        manifest = None
    installed = installed_browser_path(manifest) if manifest else None
    size = None
    configured = False
    version = str(manifest.get("browser_version") or "") if manifest else ""
    if manifest:
        try:
            size = asset_for(manifest)["size"]
            configured = True
        except BrowserInstallError:
            configured = False
    return {
        "configured": configured,
        "installed": installed is not None,
        "path": str(installed) if installed else "",
        "version": version,
        "download_size": size,
    }
