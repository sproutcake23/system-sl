"""Download, verify, and install the managed ActivityWatch components.

The Linux binaries used to be compiled locally, committed into this repo, and
packed into every release.  They now ship as assets on ``aw-v*`` pre-releases
(built by ``packaging/activitywatch/build-musl.sh`` in CI).  Windows uses
official ActivityWatch 0.14.6 x86_64 builds, repackaged by
``packaging/activitywatch/build-windows.py``.  The app bundles only
``manifest.json`` -- the pinned version, per-platform asset URLs and SHA-256
hashes -- and this module is the only thing that turns that manifest into
executables in ``aw_binaries.installed_bin_dir()``:

1. download the pinned archive (progress reported to the caller),
2. verify its SHA-256 against the bundled manifest (fail closed),
3. extract defensively (regular files only, no traversal),
4. verify each binary (and Windows runtime file) against the manifest hashes,
5. atomically install into the per-user bin directory.

Linux keeps the historical flat pair (``aw-server-rust`` + ``aw-awatcher``).
Windows installs each component in its own directory because the official
watchers are PyInstaller one-dir bundles and need their DLLs/runtime beside
the executable.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from system_sl.services import aw_binaries
from system_sl.services.aw_env import arch_key

log = logging.getLogger(__name__)

_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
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


def _platform_manifest(manifest: dict) -> dict:
    return aw_binaries.platform_manifest(manifest)


def asset_for(manifest: dict, arch: str | None = None) -> dict:
    """The pinned download for ``arch`` from a manifest's release block."""
    arch = arch or arch_key()
    if not arch:
        raise AWInstallError("No ActivityWatch download for this architecture")
    if aw_binaries.is_windows() and arch != "x86_64":
        raise AWInstallError("ActivityWatch on Windows supports x86_64 only")
    block = _platform_manifest(manifest) if isinstance(manifest, dict) else {}
    release = block.get("release") if isinstance(block, dict) else None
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
    except urllib.error.HTTPError as exc:
        raise AWInstallError(
            f"Download failed: HTTP {exc.code} {exc.reason} for {url}"
        ) from exc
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
                parts = aw_binaries.safe_relative_parts(name)
                if parts is None:
                    raise AWInstallError(f"Unsafe path in archive: {name}")
                target = dest.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    raise AWInstallError(f"Unsupported entry in archive: {name}")
                total += member.size
                if total > _MAX_EXTRACTED_BYTES:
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


def _zip_is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _safe_extract_zip(archive: Path, dest: Path) -> list[Path]:
    """Extract a .zip containing only regular files/directories under ``dest``.

    Checks every entry name (including backslash and drive-prefixed paths),
    rejects symlinks and other special entries, refuses encrypted entries, and
    bounds both the declared and actual expanded sizes.
    """
    written: list[Path] = []
    declared_total = 0
    actual_total = 0
    try:
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                name = info.filename
                parts = aw_binaries.safe_relative_parts(name.rstrip("/"))
                if parts is None:
                    raise AWInstallError(f"Unsafe path in archive: {name}")
                if info.flag_bits & 0x1:
                    raise AWInstallError(f"Encrypted entry in archive: {name}")
                if _zip_is_symlink(info):
                    raise AWInstallError(f"Unsupported entry in archive: {name}")
                target = dest.joinpath(*parts)
                if info.is_dir() or name.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if info.file_size < 0:
                    raise AWInstallError(f"Unsupported entry in archive: {name}")
                declared_total += info.file_size
                if declared_total > _MAX_EXTRACTED_BYTES:
                    raise AWInstallError("Archive expands beyond the expected size")
                target.parent.mkdir(parents=True, exist_ok=True)
                copied = 0
                with zf.open(info, "r") as source, open(target, "wb") as out:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        copied += len(chunk)
                        actual_total += len(chunk)
                        if copied > info.file_size or actual_total > _MAX_EXTRACTED_BYTES:
                            raise AWInstallError("Archive expands beyond the expected size")
                        out.write(chunk)
                written.append(target)
    except AWInstallError:
        raise
    except Exception as exc:
        raise AWInstallError(f"Could not unpack the download: {exc}") from exc
    return written


def _find_windows_source(extract_dir: Path, name: str) -> Path | None:
    component = aw_binaries.WINDOWS_COMPONENTS[name]
    direct = [
        extract_dir / component / name,
        extract_dir / "activitywatch" / component / name,
        extract_dir / name,
    ]
    for candidate in direct:
        if candidate.is_file():
            return candidate
    matches = sorted(
        path
        for path in extract_dir.rglob(name)
        if path.is_file() and path.parent.name.lower() == component.lower()
    )
    if matches:
        return matches[0]
    loose = sorted(path for path in extract_dir.rglob(name) if path.is_file())
    return loose[0] if len(loose) == 1 else None


def _verify_component_source(source: Path, name: str, manifest: dict) -> None:
    expected = aw_binaries._expected_hash(manifest, name)
    if expected is not None and aw_binaries.sha256_file(source) != expected:
        raise AWInstallError(f"Checksum mismatch for {name}; refusing to install it")
    files = aw_binaries._expected_files(manifest, name)
    if not files:
        return
    for relative, digest in files.items():
        parts = aw_binaries.safe_relative_parts(relative)
        if parts is None:
            raise AWInstallError(f"Unsafe runtime path in manifest: {relative}")
        candidate = source.parent.joinpath(*parts)
        if not candidate.is_file():
            raise AWInstallError(f"The download is missing {name} runtime file {relative}")
        if aw_binaries.sha256_file(candidate) != digest:
            raise AWInstallError(
                f"Checksum mismatch for {name} runtime file {relative}; refusing to install it"
            )


def _stage_windows_components(
    extract_dir: Path, dest_dir: Path, manifest: dict
) -> list[str]:
    names = aw_binaries.binary_names("win32")
    sources: dict[str, Path] = {}
    for name in names:
        source = _find_windows_source(extract_dir, name)
        if source is None:
            raise AWInstallError(f"The download is missing {name}")
        _verify_component_source(source, name, manifest)
        sources[name] = source

    staged: list[tuple[str, Path, Path]] = []
    try:
        for name in names:
            source = sources[name]
            component = aw_binaries.WINDOWS_COMPONENTS[name]
            target_dir = dest_dir / component
            stage = dest_dir / f".{component}.new"
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
            if source.parent.name.lower() == component.lower():
                shutil.copytree(source.parent, stage)
            else:
                stage.mkdir(parents=True)
                shutil.copy2(source, stage / name)
            if not (stage / name).is_file():
                raise AWInstallError(f"Could not stage {name}")
            _verify_component_source(stage / name, name, manifest)
            staged.append((name, stage, target_dir))

        for _name, stage, target_dir in staged:
            aw_binaries._replace_component_dir(stage, target_dir)
        return list(names)
    except AWInstallError:
        for _name, stage, _target in staged:
            shutil.rmtree(stage, ignore_errors=True)
        raise
    except OSError as exc:
        for _name, stage, _target in staged:
            shutil.rmtree(stage, ignore_errors=True)
        raise AWInstallError(f"Could not install the download: {exc}") from exc


def _write_installed_manifest(dest_dir: Path, manifest: dict) -> None:
    manifest_tmp = dest_dir / (aw_binaries.MANIFEST_NAME + ".new")
    manifest_tmp.write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(manifest_tmp, dest_dir / aw_binaries.MANIFEST_NAME)


def install_aw(
    manifest: dict | None = None,
    *,
    fetcher=None,
    progress_cb=None,
    dest_dir: Path | None = None,
    cancel_event=None,
) -> dict:
    """Download, verify, and install the pinned components. Returns a summary.

    ``fetcher(url, dest_path, progress_cb)`` fetches the archive; tests inject
    a local copy so no network is needed. ``dest_dir`` defaults to
    ``aw_binaries.installed_bin_dir()``.
    """
    windows = aw_binaries.is_windows()
    if not (windows or sys.platform.startswith("linux")):
        raise AWInstallError(
            "Managed ActivityWatch installs are supported on Linux and Windows only"
        )
    arch = arch_key()
    if not arch:
        raise AWInstallError("No ActivityWatch download for this architecture")
    if cancel_event is not None and cancel_event.is_set():
        raise AWInstallError("Download cancelled")
    if windows and arch != "x86_64":
        raise AWInstallError("ActivityWatch on Windows supports x86_64 only")
    manifest = manifest if manifest is not None else aw_binaries.load_manifest()
    asset = asset_for(manifest, arch)
    dest_dir = Path(dest_dir) if dest_dir else aw_binaries.installed_bin_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    fetch = fetcher or download
    url_path = asset["url"].split("?", 1)[0].lower()
    is_zip = windows or url_path.endswith(".zip")

    with tempfile.TemporaryDirectory(prefix=".aw-install-", dir=dest_dir) as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / ("activitywatch.zip" if is_zip else "activitywatch.tar.gz")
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
        if is_zip:
            _safe_extract_zip(archive, extract_dir)
        else:
            _safe_extract(archive, extract_dir)

        if windows:
            # Windows cannot replace an executable that is still running, so
            # stop the supervisor (and its child tree) before swapping the
            # component folders. The caller restarts tracking afterwards.
            try:
                from system_sl.services import aw_daemon

                aw_daemon.stop_background_process()
            except Exception as exc:  # pragma: no cover - best effort
                log.debug("Could not stop the running ActivityWatch tracker: %s", exc)
            installed = _stage_windows_components(extract_dir, dest_dir, manifest)
        else:
            staged: list[tuple[Path, Path]] = []
            for name in aw_binaries.binary_names():
                source = extract_dir / name
                if not source.is_file():
                    raise AWInstallError(f"The download is missing {name}")
                expected = aw_binaries._expected_hash(manifest, name)
                if expected is not None and aw_binaries.sha256_file(source) != expected:
                    raise AWInstallError(
                        f"Checksum mismatch for {name}; refusing to install it"
                    )
                staged.append((source, dest_dir / (name + ".new")))

            installed = []
            for source, staged_path in staged:
                shutil.copy2(source, staged_path)
                os.chmod(staged_path, 0o755)
                os.replace(staged_path, dest_dir / source.name)
                installed.append(source.name)

        _write_installed_manifest(dest_dir, manifest)

    block = _platform_manifest(manifest)
    version = aw_binaries.manifest_version(manifest) or (
        block.get("release", {}).get("tag")
        if isinstance(block.get("release"), dict)
        else None
    )
    log.info("Installed managed ActivityWatch %s (%s) into %s", version, arch, dest_dir)
    return {
        "version": version,
        "arch": arch,
        "binaries": installed,
        "dir": str(dest_dir),
        "platform": "windows" if windows else "linux",
    }


def installed_aw_version(dest_dir: Path | None = None) -> str | None:
    """The manifest-pinned AW version recorded by the last managed install."""
    dest_dir = Path(dest_dir) if dest_dir else aw_binaries.installed_bin_dir()
    path = dest_dir / aw_binaries.MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return aw_binaries.manifest_version(data)
