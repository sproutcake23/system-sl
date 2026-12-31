"""Download, verify, and install the managed ActivityWatch pair.

The binaries used to be compiled locally, committed into this repo, and
packed into every release. They now ship as assets on ``aw-v*`` pre-releases
(built by ``packaging/activitywatch/build-musl.sh`` in CI). The app bundles
only ``manifest.json`` -- the pinned version, per-arch asset URLs and
SHA-256 hashes -- and this module is the only thing that turns that manifest
into executables in ``aw_binaries.installed_bin_dir()``:

1. download the pinned archive (progress reported to the caller),
2. verify its SHA-256 against the bundled manifest (fail closed),
3. extract defensively (regular files only, no traversal),
4. verify each binary against the manifest's inner hashes,
5. atomically install into the per-user bin directory.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from system_sl.services import aw_binaries
from system_sl.services.aw_env import arch_key

log = logging.getLogger(__name__)

_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
_PLACEHOLDER_HASH = "0" * 64
_HEX = set("0123456789abcdef")


class AWInstallError(RuntimeError):
    """Any failure that must stop the install instead of running unverified code."""


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and value != _PLACEHOLDER_HASH
        and all(ch in _HEX for ch in value.lower())
    )


def asset_for(manifest: dict, arch: str | None = None) -> dict:
    """The pinned download for ``arch`` from a manifest's release block."""
    arch = arch or arch_key()
    if not arch:
        raise AWInstallError("No ActivityWatch download for this architecture")
    release = manifest.get("release") if isinstance(manifest, dict) else None
    assets = release.get("assets") if isinstance(release, dict) else None
    entry = assets.get(arch) if isinstance(assets, dict) else None
    if not isinstance(entry, dict):
        raise AWInstallError(
            f"The bundled manifest has no ActivityWatch download for {arch}"
        )
    url = entry.get("url")
    digest = entry.get("sha256")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise AWInstallError("The bundled manifest has no valid download URL")
    if not _valid_sha256(digest):
        raise AWInstallError(
            "The bundled manifest does not pin a checksum for this download yet"
        )
    return {"url": url, "sha256": digest.lower(), "size": entry.get("size")}


def download(
    url: str,
    dest: Path,
    progress_cb=None,
    *,
    cancel_event=None,
) -> Path:
    """Fetch ``url`` to ``dest``, reporting (done_bytes, total_bytes|None)."""
    if cancel_event is not None and cancel_event.is_set():
        raise AWInstallError("Download cancelled")
    request = urllib.request.Request(
        url, headers={"User-Agent": "system-sl/activitywatch-installer"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            total = response.headers.get("Content-Length")
            total_int = int(total) if total and total.isdigit() else None
            done = 0
            with open(dest, "wb") as handle:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise AWInstallError("Download cancelled")
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > _MAX_ARCHIVE_BYTES:
                        raise AWInstallError("Download is larger than expected")
                    handle.write(chunk)
                    if progress_cb:
                        progress_cb(done, total_int)
    except AWInstallError:
        raise
    except Exception as exc:
        raise AWInstallError(f"Download failed: {exc}") from exc
    return dest


def _safe_extract(archive: Path, dest: Path) -> list[Path]:
    """Extract a .tar.gz containing only regular files under ``dest``."""
    written: list[Path] = []
    total = 0
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                name = member.name
                parts = [p for p in Path(name).parts if p not in ("", ".")]
                if (
                    Path(name).is_absolute()
                    or not parts
                    or any(part == ".." for part in parts)
                ):
                    raise AWInstallError(f"Unsafe path in archive: {name}")
                target = dest.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    raise AWInstallError(f"Unsupported entry in archive: {name}")
                total += member.size
                if total > _MAX_ARCHIVE_BYTES:
                    raise AWInstallError("Archive expands beyond the expected size")
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise AWInstallError(f"Could not read {name} from the archive")
                with open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
                written.append(target)
    except AWInstallError:
        raise
    except Exception as exc:
        raise AWInstallError(f"Could not unpack the download: {exc}") from exc
    return written


def install_aw(
    manifest: dict | None = None,
    *,
    fetcher=None,
    progress_cb=None,
    dest_dir: Path | None = None,
    cancel_event=None,
) -> dict:
    """Download, verify, and install the pinned pair. Returns a summary dict.

    ``fetcher(url, dest_path, progress_cb)`` fetches the archive; tests inject
    a local copy so no network is needed. ``dest_dir`` defaults to
    ``aw_binaries.installed_bin_dir()``.
    """
    if not sys.platform.startswith("linux"):
        raise AWInstallError("Managed ActivityWatch installs are Linux-only")
    arch = arch_key()
    if not arch:
        raise AWInstallError("No ActivityWatch download for this architecture")
    if cancel_event is not None and cancel_event.is_set():
        raise AWInstallError("Download cancelled")
    manifest = manifest if manifest is not None else aw_binaries.load_manifest()
    asset = asset_for(manifest, arch)
    dest_dir = Path(dest_dir) if dest_dir else aw_binaries.installed_bin_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    fetch = fetcher or download

    with tempfile.TemporaryDirectory(prefix=".aw-install-", dir=dest_dir) as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / "activitywatch.tar.gz"
        if fetcher is None:
            download(asset["url"], archive, progress_cb, cancel_event=cancel_event)
        else:
            fetch(asset["url"], archive, progress_cb)
        if cancel_event is not None and cancel_event.is_set():
            raise AWInstallError("Download cancelled")
        if not archive.is_file():
            raise AWInstallError("Download produced no file")
        digest = aw_binaries.sha256_file(archive)
        if digest.lower() != asset["sha256"]:
            raise AWInstallError(
                "Download checksum mismatch; refusing to install "
                f"(expected {asset['sha256']}, got {digest})"
            )
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir()
        _safe_extract(archive, extract_dir)

        staged: list[tuple[Path, Path]] = []
        for name in aw_binaries.BINARY_NAMES:
            source = extract_dir / name
            if not source.is_file():
                raise AWInstallError(f"The download is missing {name}")
            expected = aw_binaries._expected_hash(manifest, name)
            if expected is not None and aw_binaries.sha256_file(source) != expected:
                raise AWInstallError(
                    f"Checksum mismatch for {name}; refusing to install it"
                )
            staged.append((source, dest_dir / (name + ".new")))

        installed: list[str] = []
        for source, staged_path in staged:
            shutil.copy2(source, staged_path)
            os.chmod(staged_path, 0o755)
            os.replace(staged_path, dest_dir / source.name)
            installed.append(source.name)

        manifest_tmp = dest_dir / (aw_binaries.MANIFEST_NAME + ".new")
        import json

        manifest_tmp.write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(manifest_tmp, dest_dir / aw_binaries.MANIFEST_NAME)

    version = manifest.get("aw_version") or manifest.get("release", {}).get("tag")
    log.info("Installed managed ActivityWatch %s (%s) into %s", version, arch, dest_dir)
    return {"version": version, "arch": arch, "binaries": installed, "dir": str(dest_dir)}


def installed_aw_version(dest_dir: Path | None = None) -> str | None:
    """The manifest-pinned AW version recorded by the last managed install."""
    dest_dir = Path(dest_dir) if dest_dir else aw_binaries.installed_bin_dir()
    path = dest_dir / aw_binaries.MANIFEST_NAME
    if not path.is_file():
        return None
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("aw_version") or (data.get("release") or {}).get("tag")