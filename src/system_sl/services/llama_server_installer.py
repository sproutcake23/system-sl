"""Pinned ``llama-server`` binary download for the managed local model.

A system ``llama-server`` on PATH is always preferred; this module is only
used when none is found. Archives are pinned in
``packaging/models/llama_server_manifest.json`` (SHA-256 verified, safe
extraction) and installed under the user's data directory.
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
import zipfile
from pathlib import Path
from typing import Callable

from system_sl.services import research_installer

logger = logging.getLogger(__name__)

MANIFEST_NAME = "llama_server_manifest.json"
PLACEHOLDER_HASH = "0" * 64


class LlamaServerInstallError(RuntimeError):
    """Raised when the pinned llama-server binary cannot be resolved."""


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdefABCDEF" for c in value)
        and value.lower() != PLACEHOLDER_HASH
    )


def platform_key(system: str | None = None, machine: str | None = None) -> str | None:
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    if machine not in ("x86_64", "amd64"):
        return None
    if system == "linux":
        return "linux_x86_64"
    if system == "windows":
        return "windows_x86_64"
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
    return base / "system-sl" / "llama-server"


def _manifest_candidates() -> list[Path]:
    candidates: list[Path] = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        root = Path(bundle)
        candidates.extend(
            [root / "models" / MANIFEST_NAME, root / "_internal" / "models" / MANIFEST_NAME]
        )
    candidates.append(
        Path(__file__).resolve().parents[3] / "packaging" / "models" / MANIFEST_NAME
    )
    return candidates


def load_manifest(manifest: dict | None = None) -> dict:
    if isinstance(manifest, dict):
        return manifest
    for candidate in _manifest_candidates():
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("assets"), dict):
            return data
    raise LlamaServerInstallError("llama-server manifest is missing or invalid")


def asset_for_platform(manifest: dict | None = None) -> dict:
    data = load_manifest(manifest)
    key = platform_key()
    if key is None:
        raise LlamaServerInstallError(
            "No pinned llama-server binary is available for this platform; "
            "use LM Studio, Ollama, or a manual local endpoint."
        )
    asset = data["assets"].get(key)
    if not isinstance(asset, dict):
        raise LlamaServerInstallError(f"No pinned llama-server asset for {key}")
    url = str(asset.get("download_url") or "")
    if not url.startswith("https://") or not _valid_sha256(asset.get("sha256")):
        raise LlamaServerInstallError("llama-server asset is not properly pinned")
    return dict(asset, platform=key, version=str(data.get("version") or ""))


def install_dir(asset: dict) -> Path:
    return data_dir() / (asset.get("version") or "unknown") / asset["platform"]


def executable_name() -> str:
    return "llama-server.exe" if os.name == "nt" else "llama-server"


def find_installed_executable(manifest: dict | None = None) -> str | None:
    try:
        asset = asset_for_platform(manifest)
    except LlamaServerInstallError:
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
        raise LlamaServerInstallError(f"Unsafe archive member: {member_name}")
    return target


def _extract_archive(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    # ensure_installed() extracts the in-progress download, named "<file>.part".
    name = archive.name.removesuffix(".part")
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for member in zf.infolist():
                target = _safe_target(root, member.filename)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
        return
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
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
        return
    raise LlamaServerInstallError(f"Unsupported llama-server archive: {archive.name}")


def ensure_installed(
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    cancel_event: threading.Event | None = None,
    manifest: dict | None = None,
) -> str:
    """Download, verify and extract the pinned binary; return its path."""
    existing = find_installed_executable(manifest)
    if existing:
        return existing
    asset = asset_for_platform(manifest)
    dest_root = install_dir(asset)
    archive = dest_root / str(asset["filename"])
    archive.parent.mkdir(parents=True, exist_ok=True)
    tmp = archive.with_name(archive.name + ".part")
    try:
        try:
            research_installer.download(
                str(asset["download_url"]),
                tmp,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                max_bytes=int(asset.get("size") or 0) * 2 or 200 * 1024 * 1024,
                user_agent="system-sl/llama-server-installer",
            )
        except research_installer.ResearchInstallError as exc:
            raise LlamaServerInstallError(str(exc)) from exc
        if cancel_event is not None and cancel_event.is_set():
            raise LlamaServerInstallError("llama-server download cancelled")
        if _sha256_file(tmp).lower() != str(asset["sha256"]).lower():
            raise LlamaServerInstallError("Downloaded llama-server failed SHA-256 verification")
        if int(asset.get("size") or 0) and tmp.stat().st_size != int(asset["size"]):
            raise LlamaServerInstallError("Downloaded llama-server has an unexpected size")
        extract_tmp = dest_root.with_name(dest_root.name + ".extracting")
        if extract_tmp.exists():
            shutil.rmtree(extract_tmp)
        _extract_archive(tmp, extract_tmp)
        if dest_root.exists():
            shutil.rmtree(dest_root)
        extract_tmp.replace(dest_root)
    finally:
        if tmp.exists():
            tmp.unlink()
    exe = find_installed_executable(manifest)
    if not exe:
        raise LlamaServerInstallError("llama-server binary not found after extraction")
    if os.name != "nt":
        try:
            os.chmod(exe, 0o755)
        except OSError:
            pass
        # Bundled shared libraries sit next to the binary; llama-server
        # normally finds them via its RUNPATH/$ORIGIN. Nothing extra needed.
    return exe
