"""Pinned wallust binary download for source and managed installs.

Release builds bundle wallust next to the app. A source checkout on Windows
does not have it unless someone downloads it or puts it on PATH, which left
Dynamic mode permanently stuck on the built-in palette. This module installs
the same pinned wallust release used by the release workflow into the user's
data directory after verifying its SHA-256.

``find_wallust()`` only looks at existing files; the ThemeManager calls
:func:`ensure_installed` from a worker thread so a download never blocks the
GUI. System and bundled binaries are always preferred over a managed download.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import shutil
import sys
import tarfile
import threading
from pathlib import Path
from typing import Callable, Optional

from system_sl.services import research_installer

logger = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
PLACEHOLDER_HASH = "0" * 64


class WallustInstallError(RuntimeError):
    """Raised when the pinned wallust binary cannot be downloaded or verified."""


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdefABCDEF" for c in value)
        and value.lower() != PLACEHOLDER_HASH
    )


def platform_key(system: Optional[str] = None, machine: Optional[str] = None) -> Optional[str]:
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    if machine not in ("x86_64", "amd64"):
        return None
    if system == "windows":
        return "windows_x86_64"
    if system == "linux":
        return "linux_x86_64"
    return None


def data_dir() -> Path:
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA")
            or os.environ.get("APPDATA")
            or (Path.home() / "AppData" / "Local")
        )
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "system-sl" / "wallust"


def _manifest_candidates() -> list[Path]:
    candidates: list[Path] = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        root = Path(bundle)
        candidates.extend(
            [root / "wallust" / MANIFEST_NAME, root / "_internal" / "wallust" / MANIFEST_NAME]
        )
    candidates.append(
        Path(__file__).resolve().parents[3] / "packaging" / "wallust" / MANIFEST_NAME
    )
    return candidates


def load_manifest() -> dict:
    for candidate in _manifest_candidates():
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("assets"), dict):
            return data
    raise WallustInstallError("wallust manifest is missing or invalid")


def asset_for_platform(manifest: Optional[dict] = None) -> dict:
    data = manifest if isinstance(manifest, dict) else load_manifest()
    key = platform_key()
    if key is None:
        raise WallustInstallError(
            "No pinned wallust download is available for this platform."
        )
    asset = data["assets"].get(key)
    if not isinstance(asset, dict):
        raise WallustInstallError(f"No pinned wallust asset for {key}")
    url = str(asset.get("download_url") or "")
    if not url.startswith("https://") or not _valid_sha256(asset.get("sha256")):
        raise WallustInstallError("wallust asset is not properly pinned")
    return dict(asset, platform=key, version=str(data.get("version") or "unknown"))


def manifest_configured(manifest: Optional[dict] = None) -> bool:
    try:
        asset_for_platform(manifest)
        return True
    except WallustInstallError:
        return False


def executable_name() -> str:
    return "wallust.exe" if os.name == "nt" else "wallust"


def install_dir(asset: dict) -> Path:
    return data_dir() / asset["version"] / asset["platform"]


def find_installed_executable(manifest: Optional[dict] = None) -> Optional[str]:
    try:
        asset = asset_for_platform(manifest)
    except WallustInstallError:
        return None
    root = install_dir(asset)
    target = root / executable_name()
    if target.is_file():
        return str(target)
    if root.is_dir():
        for path in sorted(root.rglob(executable_name())):
            if path.is_file():
                return str(path)
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_target(root: Path, member_name: str) -> Path:
    target = (root / member_name).resolve()
    root_resolved = root.resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise WallustInstallError(f"Unsafe archive member: {member_name}")
    return target


def _extract_tar(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            target = _safe_target(root, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def ensure_installed(
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    cancel_event: threading.Event | None = None,
    manifest: Optional[dict] = None,
) -> str:
    """Download, verify and install the pinned wallust binary; return its path."""
    existing = find_installed_executable(manifest)
    if existing:
        return existing
    asset = asset_for_platform(manifest)
    dest_root = install_dir(asset)
    archive = dest_root / str(asset["filename"])
    dest_root.mkdir(parents=True, exist_ok=True)
    tmp = archive.with_name(archive.name + ".part")
    try:
        try:
            research_installer.download(
                str(asset["download_url"]),
                tmp,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                max_bytes=int(asset.get("size") or 0) * 2 or 20 * 1024 * 1024,
                user_agent="system-sl/wallust-installer",
            )
        except research_installer.ResearchInstallError as exc:
            raise WallustInstallError(str(exc)) from exc
        if cancel_event is not None and cancel_event.is_set():
            raise WallustInstallError("wallust download cancelled")
        if _sha256_file(tmp).lower() != str(asset["sha256"]).lower():
            raise WallustInstallError("Downloaded wallust failed SHA-256 verification")
        if int(asset.get("size") or 0) and tmp.stat().st_size != int(asset["size"]):
            raise WallustInstallError("Downloaded wallust has an unexpected size")
        extract_tmp = dest_root.with_name(dest_root.name + ".extracting")
        if extract_tmp.exists():
            shutil.rmtree(extract_tmp)
        _extract_tar(tmp, extract_tmp)
        candidate = extract_tmp / executable_name()
        if not candidate.is_file():
            # Some archives nest the binary in a folder.
            nested = sorted(extract_tmp.rglob(executable_name()))
            if not nested:
                raise WallustInstallError("wallust binary not found in archive")
            candidate = nested[0]
            staged = extract_tmp / executable_name()
            shutil.copy2(candidate, staged)
        if os.name != "nt":
            os.chmod(extract_tmp / executable_name(), 0o755)
        extracted = extract_tmp / executable_name()
        target = dest_root / executable_name()
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        os.replace(extracted, target)
        shutil.rmtree(extract_tmp, ignore_errors=True)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    exe = find_installed_executable(manifest)
    if not exe:
        raise WallustInstallError("wallust binary not found after extraction")
    logger.info("Installed wallust %s at %s", asset.get("version"), exe)
    return exe
