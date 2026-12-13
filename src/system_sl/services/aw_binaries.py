"""Own the ActivityWatch binaries instead of trusting the host.

The AppImage and the PyInstaller archives ship static musl builds of
``aw-server-rust`` and ``aw-awatcher``.  A distribution package may also
provide those names (often linked against a much newer glibc, or a different
version), so the runtime never uses ``shutil.which`` first: it copies the
bundled pair into the user's data directory, verifies the pinned SHA-256 and
runs that copy.  The copy also keeps working when an AppImage is replaced,
renamed or deleted after login.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from system_sl.services.aw_env import arch_key

log = logging.getLogger(__name__)

BINARY_NAMES = ("aw-server-rust", "aw-awatcher")
MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = 2


def data_dir() -> Path:
    """Per-user directory for the ActivityWatch runtime and database."""
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "system-sl" / "activitywatch"


def installed_bin_dir() -> Path:
    return data_dir() / "bin"


def database_path() -> Path:
    """The SQLite file. ``aw-server-rust --dbpath`` takes a file, not a dir."""
    return data_dir() / "sqlite.db"


def _repo_bin_dir() -> Path | None:
    # src/system_sl/services/aw_binaries.py -> repository root. The bin/
    # subdirectory itself only exists right after build-musl.sh runs (the
    # binaries are no longer committed), but its parent still anchors the
    # repo manifest candidate in find_manifest().
    aw_dir = Path(__file__).resolve().parents[3] / "packaging" / "activitywatch"
    return aw_dir / "bin" if aw_dir.is_dir() else None


def _bundle_roots() -> list[Path]:
    """Directories that may contain the bundled binaries and manifest."""
    roots: list[Path] = []
    appdir = os.environ.get("APPDIR")
    if appdir:
        base = Path(appdir)
        roots += [
            base / "usr" / "bin",
            base / "usr" / "share" / "system-sl" / "activitywatch" / "bin",
            base / "usr" / "share" / "system-sl" / "activitywatch",
        ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        roots += [
            base / "activitywatch" / "bin",
            base / "_internal" / "activitywatch" / "bin",
            base / "bin",
        ]
    repo = _repo_bin_dir()
    if repo is not None:
        roots.append(repo)
    roots.append(installed_bin_dir())
    return roots


def find_bundled(name: str) -> Path | None:
    """Return the first bundled copy of ``name``, if any.

    ``packaging/activitywatch/bin`` keeps one subdirectory per architecture
    (``x86_64/``, ``aarch64/``) so one repository can ship both. A flat file
    is still accepted for compatibility with older checkouts.
    """
    if name not in BINARY_NAMES:
        raise ValueError(f"Unknown ActivityWatch binary: {name}")
    arch = arch_key()
    for root in _bundle_roots():
        if arch:
            candidate = root / arch / name
            if candidate.is_file():
                return candidate
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def find_manifest() -> Path | None:
    """Locate the checksum manifest next to any bundled copy."""
    candidates: list[Path] = []
    for root in _bundle_roots():
        candidates += [root / MANIFEST_NAME, root.parent / MANIFEST_NAME]
    appdir = os.environ.get("APPDIR")
    if appdir:
        base = Path(appdir)
        candidates += [
            base / "usr" / "share" / "system-sl" / "activitywatch" / MANIFEST_NAME,
            base / "usr" / "bin" / MANIFEST_NAME,
        ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        candidates += [
            base / "activitywatch" / MANIFEST_NAME,
            base / "activitywatch" / "bin" / MANIFEST_NAME,
            base / "_internal" / "activitywatch" / MANIFEST_NAME,
        ]
    repo = _repo_bin_dir()
    if repo is not None:
        candidates.append(repo / MANIFEST_NAME)
    candidates.append(installed_bin_dir() / MANIFEST_NAME)
    return next((path for path in candidates if path.is_file()), None)


def load_manifest() -> dict:
    path = find_manifest()
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read ActivityWatch manifest %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _expected_hash(manifest: dict, name: str) -> str | None:
    arch = arch_key()
    if not arch:
        return None
    entry = (
        manifest.get("binaries", {})
        .get(arch, {})
        .get(name, {})
    )
    value = entry.get("sha256") if isinstance(entry, dict) else None
    return value.lower() if isinstance(value, str) and value else None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_executable(path: Path) -> bool:
    return path.is_file() and bool(path.stat().st_mode & stat.S_IXUSR)


def _matches(path: Path, expected: str | None) -> bool:
    if not _is_executable(path):
        return False
    if expected is None:
        return True
    try:
        return sha256_file(path) == expected
    except OSError:
        return False


def ensure_binaries(*, force: bool = False) -> dict[str, Path]:
    """Copy the bundled binaries into the user data directory and verify them.

    Returns the paths that are ready. Missing binaries are omitted so callers
    can report exactly which one is unavailable instead of starting half of a
    tracker.
    """
    arch = arch_key()
    if arch is None:
        machine = os.uname().machine if hasattr(os, "uname") else sys.platform
        log.error("ActivityWatch has no binary for architecture %s", machine)
        return {}
    if not sys.platform.startswith("linux"):
        return {}

    manifest = load_manifest()
    destination_dir = installed_bin_dir()
    destination_dir.mkdir(parents=True, exist_ok=True)

    ready: dict[str, Path] = {}
    for name in BINARY_NAMES:
        source = find_bundled(name)
        destination = destination_dir / name
        expected = _expected_hash(manifest, name)

        if not force and _matches(destination, expected):
            ready[name] = destination
            continue

        # A bundled copy is preferred; if there is none, an already copied
        # binary can still be reused (for example on a source checkout).
        if source is None and destination.is_file():
            source = destination
        if source is None:
            log.error("Bundled ActivityWatch binary is missing: %s", name)
            continue

        if source.resolve() != destination.resolve():
            staged = destination.with_name(destination.name + ".new")
            try:
                shutil.copy2(source, staged)
                os.chmod(staged, 0o755)
                if expected is not None and sha256_file(staged) != expected:
                    # Never destroy a working installed copy for a source that
                    # does not match the manifest (stale local build, manifest
                    # ahead of the binaries). Verify BEFORE replacing, and
                    # keep the installed binary when verification fails.
                    staged.unlink(missing_ok=True)
                    log.error(
                        "Bundled %s failed checksum verification; keeping the installed copy",
                        name,
                    )
                    if _is_executable(destination):
                        ready[name] = destination
                    continue
                os.replace(staged, destination)
            except OSError as exc:
                staged.unlink(missing_ok=True)
                log.error("Could not install %s: %s", name, exc)
                if _is_executable(destination):
                    ready[name] = destination
                continue
        elif expected is not None and sha256_file(destination) != expected:
            # No bundled replacement exists (source IS the destination).
            # A slightly stale binary that still runs beats no binary at all;
            # deleting it here is what made managed installs vanish.
            log.warning(
                "Installed %s does not match the manifest checksum; keeping it because no bundled replacement is available",
                name,
            )

        ready[name] = destination

    if manifest:
        try:
            (destination_dir / MANIFEST_NAME).write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            pass
    return ready


def resolve_binary(name: str) -> Path | None:
    """Return the verified, installed binary for ``name``."""
    return ensure_binaries().get(name)


def stale_binaries() -> list[str]:
    """Installed binaries whose copy no longer matches the bundled one.

    After an update the per-user copies in ``installed_bin_dir`` are still the
    old build until :func:`ensure_binaries` runs again. A supervisor that is
    already running keeps the old process image, so this is what tells the
    update path to restart it and pick up the freshly built tracker (for
    example, an ``aw-server-rust`` that now carries the web UI). An empty list
    also means "cannot tell": with no manifest there is nothing to compare.
    """
    if not sys.platform.startswith("linux"):
        return []
    manifest = load_manifest()
    if not manifest:
        return []
    stale: list[str] = []
    for name in BINARY_NAMES:
        expected = _expected_hash(manifest, name)
        if expected is None:
            continue
        if not _matches(installed_bin_dir() / name, expected):
            stale.append(name)
    return stale


def binary_version(path: Path) -> str:
    """Ask the binary for its version without letting a hang block startup."""
    try:
        result = subprocess.run(
            [str(path), "--version"], capture_output=True, text=True, timeout=3, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    first = (result.stdout or result.stderr).strip().splitlines()
    return first[0] if first else "unknown"


def binary_report() -> dict[str, dict[str, str]]:
    """Version and SHA-256 for the health report."""
    report: dict[str, dict[str, str]] = {}
    for name in BINARY_NAMES:
        path = installed_bin_dir() / name
        if not path.is_file():
            bundled = find_bundled(name)
            path = bundled if bundled is not None else path
        if not path.is_file():
            report[name] = {"path": str(path), "version": "missing", "sha256": ""}
            continue
        try:
            digest = sha256_file(path)
        except OSError:
            digest = ""
        report[name] = {
            "path": str(path),
            "version": binary_version(path),
            "sha256": digest,
        }
    return report
