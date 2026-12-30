"""On-demand, checksum-verified local LLM GGUF downloads from Hugging Face.

Model weights are never bundled: the LFM Open License v1.0 forbids
redistributing LFM3 inside the GPL app, and a ~1.85 GB weight file would
bloat every AppImage. Instead the user opts in once, the pinned GGUF is
fetched straight from Hugging Face with Range-resume retries, its SHA-256 is
checked against ``packaging/models/manifest.json``, and it is installed under
the user's data directory. A verified copy already owned by the user (LM
Studio models directory or the HF hub cache) is adopted instead of downloaded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Callable

from system_sl.services import research_installer

logger = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
PLACEHOLDER_HASH = "0" * 64
DEFAULT_MODEL_KEY = "lfm3-1.7b-q8_0"
MAX_MODEL_BYTES = 2_500 * 1024 * 1024  # generous ceiling for one GGUF


class ModelInstallError(RuntimeError):
    """Raised when a pinned model cannot be resolved or verified."""


def models_data_dir() -> Path:
    """User-owned directory for downloaded LLM weights (not app config)."""
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA")
            or os.environ.get("APPDATA")
            or (Path.home() / "AppData" / "Local")
        )
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "system-sl" / "models"


def _manifest_candidates() -> list[Path]:
    bundle = getattr(sys, "_MEIPASS", None)
    candidates: list[Path] = []
    if bundle:
        root = Path(bundle)
        candidates.extend(
            [
                root / "models" / MANIFEST_NAME,
                root / "_internal" / "models" / MANIFEST_NAME,
            ]
        )
    candidates.append(Path(__file__).resolve().parents[3] / "packaging" / "models" / MANIFEST_NAME)
    return candidates


def load_manifest(manifest: dict | None = None) -> dict:
    """Return the pinned model manifest, or raise ModelInstallError."""
    if isinstance(manifest, dict):
        return manifest
    for candidate in _manifest_candidates():
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("models"), dict):
            return data
    raise ModelInstallError("Local LLM model manifest is missing or invalid")


def model_keys(manifest: dict | None = None) -> list[str]:
    return sorted(load_manifest(manifest)["models"])


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(
        c in "0123456789abcdefABCDEF" for c in value
    ) and value.lower() != PLACEHOLDER_HASH


def asset_for(model_key: str | None = None, manifest: dict | None = None) -> dict:
    """Resolve one pinned asset; fail closed on missing/placeholder checksums."""
    data = load_manifest(manifest)
    key = model_key or data.get("default_model") or DEFAULT_MODEL_KEY
    models = data["models"]
    if key not in models:
        raise ModelInstallError(f"Unknown local LLM model: {key}")
    asset = models[key]
    url = str(asset.get("download_url") or "")
    sha = asset.get("sha256")
    if not url.startswith("https://"):
        raise ModelInstallError(f"Model '{key}' does not pin an https:// download URL")
    if not _valid_sha256(sha):
        raise ModelInstallError(f"Model '{key}' does not pin a checksum yet")
    return dict(asset, key=key)


def _safe_segment(value: str) -> str:
    cleaned = "".join(c for c in str(value) if c.isalnum() or c in "._-")
    if not cleaned or cleaned in (".", ".."):
        raise ModelInstallError("Invalid model path segment")
    return cleaned


def install_dir(asset: dict) -> Path:
    return (
        models_data_dir()
        / _safe_segment(asset["repo_id"].split("/")[-1])
        / _safe_segment(asset["revision"])
    )


def installed_model_path(model_key: str | None = None, manifest: dict | None = None) -> Path | None:
    asset = asset_for(model_key, manifest)
    candidate = install_dir(asset) / _safe_segment(asset["filename"])
    return candidate if candidate.is_file() else None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _local_candidates(asset: dict) -> list[Path]:
    """Already-owned copies that can be adopted without a network download."""
    repo_id = str(asset["repo_id"])
    filename = str(asset["filename"])
    sha = str(asset["sha256"]).lower()
    org, repo = repo_id.split("/", 1) if "/" in repo_id else ("", repo_id)
    candidates = [
        Path.home() / ".lmstudio" / "models" / org / repo / filename,
        Path.home() / ".cache" / "huggingface" / "hub" / f"models--{org}--{repo}" / "blobs" / sha,
    ]
    override = os.environ.get("SYSTEM_SL_LLM_MODEL_PATH")
    if override:
        candidates.insert(0, Path(override))
    return candidates


def _adopt_verified_copy(source: Path, dest: Path, sha256: str) -> bool:
    if not source.is_file() or source.stat().st_size <= 0:
        return False
    if _sha256_file(source).lower() != sha256.lower():
        logger.info("Local model candidate %s failed checksum verification", source)
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".adopting")
    try:
        if tmp.exists():
            tmp.unlink()
        try:
            os.link(source, tmp)
        except OSError:
            shutil.copy2(source, tmp)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    return True


def ensure_installed(
    model_key: str | None = None,
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    cancel_event: threading.Event | None = None,
    manifest: dict | None = None,
) -> Path:
    """Return the local GGUF path, downloading and verifying it if needed."""
    asset = asset_for(model_key, manifest)
    sha = str(asset["sha256"])
    expected_size = int(asset.get("size") or 0)
    dest = install_dir(asset) / _safe_segment(asset["filename"])

    if dest.is_file() and (not expected_size or dest.stat().st_size == expected_size):
        if _sha256_file(dest).lower() == sha.lower():
            return dest
        logger.warning("Installed model %s failed checksum; re-installing", dest)
        dest.unlink()

    for candidate in _local_candidates(asset):
        if _adopt_verified_copy(candidate, dest, sha):
            logger.info("Adopted verified local model copy %s -> %s", candidate, dest)
            return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    if tmp.is_file() and expected_size and tmp.stat().st_size > expected_size:
        tmp.unlink()
    try:
        try:
            research_installer.download(
                str(asset["download_url"]),
                tmp,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                max_bytes=MAX_MODEL_BYTES,
                user_agent="system-sl/goal-research-model-installer",
            )
        except research_installer.ResearchInstallError as exc:
            raise ModelInstallError(str(exc)) from exc
        if cancel_event is not None and cancel_event.is_set():
            raise ModelInstallError("Model download cancelled")
        actual = _sha256_file(tmp).lower()
        if actual != sha.lower():
            tmp.unlink(missing_ok=True)
            raise ModelInstallError("Downloaded model failed SHA-256 verification")
        if expected_size and tmp.stat().st_size != expected_size:
            tmp.unlink(missing_ok=True)
            raise ModelInstallError("Downloaded model has an unexpected size")
        os.replace(tmp, dest)
        return dest
    finally:
        if tmp.exists():
            tmp.unlink()


def remove_installed(model_key: str | None = None, manifest: dict | None = None) -> bool:
    asset = asset_for(model_key, manifest)
    path = install_dir(asset) / _safe_segment(asset["filename"])
    if path.is_file():
        path.unlink()
        return True
    return False


def model_status(model_key: str | None = None, manifest: dict | None = None) -> dict:
    """Availability snapshot used by UI gating and diagnostics."""
    try:
        asset = asset_for(model_key, manifest)
    except ModelInstallError as exc:
        return {"configured": False, "installed": False, "error": str(exc)}
    path = installed_model_path(asset["key"], manifest)
    return {
        "configured": True,
        "installed": path is not None,
        "path": str(path) if path else "",
        "key": asset["key"],
        "display_name": asset.get("display_name", asset["key"]),
        "size": int(asset.get("size") or 0),
        "license": asset.get("license", ""),
        "download_url": asset["download_url"],
        "runtime": asset.get("runtime", "llama-server"),
    }
