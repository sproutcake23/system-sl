"""Download, verify, and install the standalone research worker (B2).

The Deep Research crawler (Crawl4AI + Playwright) is **not** part of the
main application artifact. It ships as a separate frozen binary published
as a per-platform release asset — the same operational shape as the
managed ActivityWatch pair: the app bundles only
``packaging/research/manifest.json`` (pinned worker version, per-platform
asset URLs and SHA-256 hashes), and this module is the only thing that
turns that manifest into an executable under the per-user data dir:

1. download the pinned archive (progress reported to the caller),
2. verify its SHA-256 against the bundled manifest (fail closed — a
   placeholder hash in the manifest means "not published yet"),
3. extract defensively (regular files only, no path traversal),
4. atomically install into ``<research_data_dir>/worker/<version>/``.

No pip or system Python is involved on the user's machine: the worker
archive is a self-contained PyInstaller build produced in CI. Browsers are
separate again — see ``research.browser_detect`` (system browser preferred,
Playwright CDN download as fallback).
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
import tarfile
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path

from system_sl.research.browser_detect import research_data_dir

log = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
PLACEHOLDER_HASH = "0" * 64
_WORKER_BINARY = "system-sl-research-worker"


class ResearchInstallError(RuntimeError):
    """Any failure that must stop the install instead of running unverified code."""


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and value != PLACEHOLDER_HASH
        and all(ch in "0123456789abcdef" for ch in value.lower())
    )


def platform_key() -> str:
    """Manifest asset key for this platform/architecture, e.g. ``linux_x86_64``."""
    machine = (platform.machine() or "").lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(
        machine, machine
    )
    system = "windows" if sys.platform.startswith("win") else "linux"
    return f"{system}_{arch}"


def worker_binary_name() -> str:
    return f"{_WORKER_BINARY}.exe" if sys.platform.startswith("win") else _WORKER_BINARY


def worker_root() -> Path:
    return research_data_dir() / "worker"


def version_dir(version: str) -> Path:
    return worker_root() / version


def installed_worker_path(manifest: dict | None = None) -> Path | None:
    """The installed worker executable for the manifest's version, if present."""
    try:
        manifest = manifest if manifest is not None else load_manifest()
    except ResearchInstallError:
        return None
    version = str(manifest.get("worker_version") or "")
    if not version:
        return None
    candidate = version_dir(version) / worker_binary_name()
    return candidate if candidate.is_file() else None


def _manifest_candidates() -> list[Path]:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        candidates += [base / "research" / MANIFEST_NAME, base / "_internal" / "research" / MANIFEST_NAME]
    repo = Path(__file__).resolve().parents[3] / "packaging" / "research" / MANIFEST_NAME
    candidates.append(repo)
    return candidates


def load_manifest() -> dict:
    for candidate in _manifest_candidates():
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ResearchInstallError(f"Research manifest is unreadable: {exc}") from exc
            if isinstance(data, dict):
                return data
            raise ResearchInstallError("Research manifest is malformed")
    raise ResearchInstallError("Research manifest not found")


def asset_for(manifest: dict, key: str | None = None) -> dict:
    """The pinned worker download for this platform from the manifest."""
    key = key or platform_key()
    release = manifest.get("release") if isinstance(manifest, dict) else None
    assets = release.get("assets") if isinstance(release, dict) else None
    entry = assets.get(key) if isinstance(assets, dict) else None
    if not isinstance(entry, dict):
        raise ResearchInstallError(
            f"No research worker download for this platform ({key}) in the bundled manifest"
        )
    url = entry.get("url")
    digest = entry.get("sha256")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ResearchInstallError("The bundled manifest has no valid download URL")
    if not _valid_sha256(digest):
        raise ResearchInstallError(
            "The bundled manifest does not pin a checksum for the research worker yet "
            "(no research worker release has been published for it)"
        )
    size = entry.get("size")
    return {
        "url": url,
        "sha256": str(digest).lower(),
        "size": size if isinstance(size, int) and size > 0 else None,
    }


def manifest_configured(manifest: dict | None = None) -> bool:
    """True when the bundled manifest pins a real worker download for this platform."""
    try:
        asset_for(manifest if manifest is not None else load_manifest())
        return True
    except ResearchInstallError:
        return False


def download(
    url: str,
    dest: Path,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    max_attempts: int = 6,
) -> Path:
    """Fetch ``url`` to ``dest``, reporting (done_bytes, total_bytes|None).

    The worker archive is ~200 MB, so a dropped connection must not restart
    it from zero: failed attempts resume with an HTTP Range request. The
    socket timeout (30 s of silence) only detects a stall; the retry is
    what makes progress. Integrity is unaffected — the caller still
    verifies the pinned SHA-256 over the completed file and fails closed.
    """
    done = 0
    total: int | None = None
    last_exc: Exception | None = None
    for _attempt in range(max_attempts):
        if cancel_event is not None and cancel_event.is_set():
            raise ResearchInstallError("Download cancelled")
        headers = {"User-Agent": "system-sl/research-worker-installer"}
        if done:
            headers["Range"] = f"bytes={done}-"
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status = getattr(response, "status", 200) or 200
                if done and status == 200:
                    # Server ignored the Range request: start over cleanly.
                    done = 0
                total_header = response.headers.get("Content-Length")
                try:
                    length = int(total_header) if total_header else None
                except ValueError:
                    length = None
                if length is not None:
                    total = done + length if status == 206 else length
                mode = "ab" if done else "wb"
                with open(dest, mode) as handle:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise ResearchInstallError("Download cancelled")
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        done += len(chunk)
                        if done > max_bytes:
                            raise ResearchInstallError("Download is larger than expected")
                        handle.write(chunk)
                        if progress_cb:
                            progress_cb(done, total)
            return dest
        except ResearchInstallError:
            raise
        except Exception as exc:
            if getattr(exc, "code", None) == 416 and done:
                return dest  # Range not satisfiable: already complete
            last_exc = exc
            if cancel_event is not None and cancel_event.is_set():
                raise ResearchInstallError("Download cancelled") from exc
    raise ResearchInstallError(
        f"Download failed after {max_attempts} attempts: {last_exc}"
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_join(dest: Path, name: str) -> Path:
    """Resolve an archive member under *dest*, rejecting any traversal."""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ResearchInstallError(f"Unsafe archive entry: {name!r}")
    # Inspect both POSIX and Windows separators: a zip made on Windows may
    # carry backslashes even when extracted on Linux.
    normalized = name.replace("\\", "/")
    path = Path(normalized)
    if path.is_absolute() or normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise ResearchInstallError(f"Unsafe archive entry: {name}")
    if any(part == ".." for part in path.parts):
        raise ResearchInstallError(f"Unsafe archive entry: {name}")
    parts = [part for part in path.parts if part not in ("", ".")]
    if not parts:
        raise ResearchInstallError(f"Unsafe archive entry: {name}")
    target = dest.joinpath(*parts)
    resolved_dest = dest.resolve(strict=False)
    resolved_target = target.resolve(strict=False)
    if (
        resolved_target != resolved_dest
        and resolved_dest not in resolved_target.parents
    ):
        raise ResearchInstallError(f"Unsafe archive entry: {name}")
    return target


def _safe_extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    def _apply_mode(target: Path, mode: int) -> None:
        # Keep the archived executable bits (Playwright's bundled Node
        # driver must stay executable or the worker cannot launch it),
        # but strip setuid/setgid/sticky and group/other write bits.
        try:
            target.chmod(mode & 0o755)
        except OSError:
            pass

    if archive.suffix == ".zip" or str(archive).endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                try:
                    target = _safe_join(dest, info.filename)
                except ResearchInstallError:
                    log.warning("skipping unsafe archive entry %r", info.filename)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
                _apply_mode(target, (info.external_attr >> 16) & 0o777)
    else:
        with tarfile.open(archive, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                try:
                    target = _safe_join(dest, member.name)
                except ResearchInstallError:
                    log.warning("skipping unsafe archive entry %r", member.name)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    continue
                with source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
                _apply_mode(target, member.mode)
    # Belt and braces for archives created without modes (Windows zips):
    # the worker binary and Playwright's driver binaries must be executable.
    for candidate in dest.rglob("*"):
        if not candidate.is_file():
            continue
        parts = candidate.relative_to(dest).parts
        if (
            candidate.name == worker_binary_name()
            or "playwright" in parts and "driver" in parts
            or candidate.name in ("node", "node.exe")
        ):
            candidate.chmod(candidate.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def ensure_installed(
    progress_cb=None,
    cancel_event: threading.Event | None = None,
    manifest: dict | None = None,
) -> Path:
    """Return the installed worker executable, downloading it first if needed."""
    manifest = manifest if manifest is not None else load_manifest()
    version = str(manifest.get("worker_version") or "")
    if not version:
        raise ResearchInstallError("The bundled research manifest pins no worker version")
    existing = installed_worker_path(manifest)
    if existing is not None:
        return existing

    asset = asset_for(manifest)
    root = worker_root()
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".staging-{version}-", dir=root))
    try:
        archive = staging / "worker-archive"
        download(asset["url"], archive, progress_cb, cancel_event=cancel_event)
        actual = _sha256_file(archive)
        if actual.lower() != asset["sha256"]:
            raise ResearchInstallError(
                "Research worker download failed its checksum verification; not installing it"
            )
        extract_dir = staging / "extracted"
        _safe_extract(archive, extract_dir)
        binary = extract_dir / worker_binary_name()
        if not binary.is_file():
            raise ResearchInstallError("Research worker archive does not contain the worker binary")

        destination = version_dir(version)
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
                    log.warning("could not restore previous research worker", exc_info=True)
            raise
        else:
            if backup is not None:
                if backup.is_dir() and not backup.is_symlink():
                    shutil.rmtree(backup, ignore_errors=True)
                else:
                    try:
                        backup.unlink()
                    except OSError:
                        pass
        return destination / worker_binary_name()
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def remove_installed_worker() -> bool:
    """Delete downloaded worker installs (settings cleanup / troubleshooting)."""
    root = worker_root()
    if not root.exists():
        return False
    shutil.rmtree(root, ignore_errors=True)
    return not root.exists()


def worker_status() -> dict:
    """Snapshot for settings/UI: configured, installed, version, download size."""
    try:
        manifest: dict | None = load_manifest()
    except ResearchInstallError:
        manifest = None
    installed = installed_worker_path(manifest) if manifest else None
    size = None
    configured = False
    if manifest:
        try:
            size = asset_for(manifest)["size"]
            configured = True
        except ResearchInstallError:
            configured = False
    return {
        "configured": configured,
        "installed": installed is not None,
        "path": str(installed) if installed else "",
        "version": str(manifest.get("worker_version") or "") if manifest else "",
        "download_size": size,
    }