"""Own the ActivityWatch binaries instead of trusting the host.

On Linux the AppImage and the PyInstaller archives ship static musl builds of
``aw-server-rust`` and ``aw-awatcher``.  A distribution package may also
provide those names (often linked against a much newer glibc, or a different
version), so the runtime never uses ``shutil.which`` first: it copies the
bundled pair into the user's data directory, verifies the pinned SHA-256 and
runs that copy.  The copy also keeps working when an AppImage is replaced,
renamed or deleted after login.

On Windows there are no bundled executables.  The managed copy is downloaded
from the official ActivityWatch Windows release (repackaged by the ``aw-v*``
workflow) and installed per user with the watcher runtime folders kept next
to their executables.  Linux is likewise affected when an app update ships a
newer pinned pair.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from system_sl.services.aw_env import arch_key

log = logging.getLogger(__name__)

# The Linux pair (kept as the historical public constant).
LINUX_BINARY_NAMES = ("aw-server-rust", "aw-awatcher")
# Windows ships separate official window and AFK watchers.  The PyInstaller
# one-dir watchers need their sibling runtime files, installed in one folder
# per component.
WINDOWS_BINARY_NAMES = (
    "aw-server-rust.exe",
    "aw-watcher-window.exe",
    "aw-watcher-afk.exe",
)
WINDOWS_COMPONENTS = {
    "aw-server-rust.exe": "aw-server-rust",
    "aw-watcher-window.exe": "aw-watcher-window",
    "aw-watcher-afk.exe": "aw-watcher-afk",
}
BINARY_NAMES = LINUX_BINARY_NAMES
MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = 2


def is_windows() -> bool:
    """True on Windows (also when a test simulates ``sys.platform``)."""
    return sys.platform.startswith("win") or os.name == "nt"


def is_supported_platform() -> bool:
    return is_windows() or sys.platform.startswith("linux")


def binary_names(platform: str | None = None) -> tuple[str, ...]:
    """Executable names for the current (or given) platform."""
    if platform is None:
        return WINDOWS_BINARY_NAMES if is_windows() else LINUX_BINARY_NAMES
    if str(platform).lower().startswith(("win", "nt")):
        return WINDOWS_BINARY_NAMES
    return LINUX_BINARY_NAMES


def server_binary_name(platform: str | None = None) -> str:
    return binary_names(platform)[0]


def window_watcher_binary_name(platform: str | None = None) -> str:
    return binary_names(platform)[1]


def afk_watcher_binary_name(platform: str | None = None) -> str | None:
    names = binary_names(platform)
    return names[2] if len(names) > 2 else None


def data_dir() -> Path:
    """Per-user directory for the ActivityWatch runtime and database."""
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "system-sl" / "activitywatch"


def installed_bin_dir() -> Path:
    return data_dir() / "bin"


def binary_path(name: str, bin_dir: Path | None = None) -> Path:
    """Location of an installed executable.

    Linux uses the historical flat layout (``bin/<name>``).  Windows keeps
    each component in its own folder so the watcher's DLLs and Python runtime
    stay beside the executable.
    """
    root = Path(bin_dir) if bin_dir is not None else installed_bin_dir()
    if is_windows() and name in WINDOWS_COMPONENTS:
        return root / WINDOWS_COMPONENTS[name] / name
    return root / name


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

    On Linux, ``packaging/activitywatch/bin`` keeps one subdirectory per
    architecture (``x86_64/``, ``aarch64/``) so one repository can ship both.
    A flat file is still accepted for compatibility with older checkouts.
    Windows additionally accepts component directories (``<component>/<exe>``).
    """
    if name not in binary_names():
        raise ValueError(f"Unknown ActivityWatch binary: {name}")
    arch = arch_key()
    windows = is_windows()
    for root in _bundle_roots():
        candidates: list[Path] = []
        if windows and name in WINDOWS_COMPONENTS:
            component = WINDOWS_COMPONENTS[name]
            if arch:
                candidates += [
                    root / "windows" / arch / component / name,
                    root / "windows" / arch / name,
                    root / arch / component / name,
                    root / arch / name,
                ]
            candidates += [
                root / "windows" / component / name,
                root / component / name,
                root / name,
            ]
        else:
            if arch:
                candidates.append(root / arch / name)
            candidates.append(root / name)
        for candidate in candidates:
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


def platform_manifest(manifest: dict | None) -> dict:
    """Return the platform-specific manifest block.

    Linux keeps the historical top-level ``binaries``/``release`` layout.
    Windows lives under ``windows`` so the same manifest can pin both
    platforms without changing the Linux schema.
    """
    if not isinstance(manifest, dict):
        return {}
    if is_windows():
        block = manifest.get("windows")
        if isinstance(block, dict):
            return block
    return manifest


def manifest_version(manifest: dict | None) -> str | None:
    block = platform_manifest(manifest)
    version = block.get("aw_version")
    if isinstance(version, str) and version:
        return version
    release = block.get("release")
    if isinstance(release, dict):
        tag = release.get("tag")
        if isinstance(tag, str) and tag:
            return tag
    return None


def _expected_entry(manifest: dict, name: str) -> dict:
    arch = arch_key()
    if not arch:
        return {}
    block = platform_manifest(manifest)
    entry = (
        block.get("binaries", {})
        .get(arch, {})
        .get(name, {})
    )
    return entry if isinstance(entry, dict) else {}


def _expected_hash(manifest: dict, name: str) -> str | None:
    value = _expected_entry(manifest, name).get("sha256")
    return value.lower() if isinstance(value, str) and value else None


def _expected_files(manifest: dict, name: str) -> dict[str, str]:
    """Per-file checksums for a component's runtime tree, when pinned."""
    files = _expected_entry(manifest, name).get("files")
    if not isinstance(files, dict):
        return {}
    result: dict[str, str] = {}
    for relative, value in files.items():
        digest = value.get("sha256") if isinstance(value, dict) else value
        if isinstance(relative, str) and isinstance(digest, str) and digest:
            result[relative] = digest.lower()
    return result


_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


def safe_relative_parts(relative: str) -> tuple[str, ...] | None:
    """Split a manifest/archive path if it stays inside its component root."""
    if not isinstance(relative, str) or not relative:
        return None
    if relative.startswith(("/", "\\")) or _DRIVE_PREFIX.match(relative):
        return None
    normalized = relative.replace("\\", "/")
    parts = tuple(part for part in normalized.split("/") if part not in ("", "."))
    if not parts or any(part == ".." or ":" in part or "\x00" in part for part in parts):
        return None
    return parts


def _files_present(directory: Path, files: dict[str, str]) -> bool:
    for relative in files:
        parts = safe_relative_parts(relative)
        if parts is None or not directory.joinpath(*parts).is_file():
            return False
    return True


def _files_match(directory: Path, files: dict[str, str]) -> bool:
    for relative, digest in files.items():
        parts = safe_relative_parts(relative)
        if parts is None:
            return False
        candidate = directory.joinpath(*parts)
        if not candidate.is_file():
            return False
        try:
            if sha256_file(candidate) != digest:
                return False
        except OSError:
            return False
    return True


def component_matches(directory: Path, name: str, manifest: dict) -> bool:
    """True when an installed component executable and runtime files verify."""
    expected = _expected_hash(manifest, name)
    if not _matches(directory / name, expected):
        return False
    return _files_match(directory, _expected_files(manifest, name))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_executable(path: Path) -> bool:
    if not path.is_file():
        return False
    if is_windows():
        # Windows has no POSIX execute bit.  Downloaded tools are .exe files
        # (and OS-level access checks work for them).
        return path.suffix.lower() == ".exe" or os.access(path, os.X_OK)
    try:
        return bool(path.stat().st_mode & stat.S_IXUSR)
    except OSError:
        return False


def is_executable(path: Path) -> bool:
    return _is_executable(path)


def _matches(path: Path, expected: str | None) -> bool:
    if not _is_executable(path):
        return False
    if expected is None:
        return True
    try:
        return sha256_file(path) == expected
    except OSError:
        return False


def _replace_component_dir(stage: Path, target: Path) -> None:
    """Swap a staged component directory into place, restoring on failure."""
    old = target.with_name(target.name + ".old")
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)
    moved_old = False
    try:
        if target.exists():
            os.replace(target, old)
            moved_old = True
        os.replace(stage, target)
    except BaseException:
        if moved_old and old.exists() and not target.exists():
            try:
                os.replace(old, target)
            except OSError:
                pass
        raise
    if moved_old:
        shutil.rmtree(old, ignore_errors=True)


def _install_windows_component(
    name: str,
    source: Path,
    destination: Path,
    expected: str | None,
    files: dict[str, str] | None = None,
) -> bool:
    """Copy a Windows component (and its sibling files) beside the user copy."""
    component = WINDOWS_COMPONENTS[name]
    target_dir = destination.parent
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    stage = target_dir.with_name(target_dir.name + ".new")
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    try:
        if source.parent.name.lower() == component:
            shutil.copytree(source.parent, stage)
        else:
            stage.mkdir(parents=True)
            shutil.copy2(source, stage / name)
        staged_exe = stage / name
        if not staged_exe.is_file():
            raise OSError(f"{name} was not copied")
        if expected is not None and sha256_file(staged_exe) != expected:
            shutil.rmtree(stage, ignore_errors=True)
            log.error(
                "Bundled %s failed checksum verification; keeping the installed copy",
                name,
            )
            return False
        if files and not _files_match(stage, files):
            shutil.rmtree(stage, ignore_errors=True)
            log.error(
                "Bundled %s runtime files failed checksum verification; keeping the installed copy",
                name,
            )
            return False
        _replace_component_dir(stage, target_dir)
        return True
    except OSError as exc:
        shutil.rmtree(stage, ignore_errors=True)
        log.error("Could not install %s: %s", name, exc)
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
    if is_windows() and arch != "x86_64":
        log.error("ActivityWatch on Windows supports x86_64 only (detected %s)", arch)
        return {}
    if not is_supported_platform():
        return {}

    manifest = load_manifest()
    destination_dir = installed_bin_dir()
    destination_dir.mkdir(parents=True, exist_ok=True)

    ready: dict[str, Path] = {}
    for name in binary_names():
        source = find_bundled(name)
        destination = binary_path(name)
        expected = _expected_hash(manifest, name)
        files = _expected_files(manifest, name)

        if not force and _matches(destination, expected):
            if not is_windows() or _files_match(destination.parent, files):
                ready[name] = destination
                continue

        # A bundled copy is preferred; if there is none, an already copied
        # binary can still be reused (for example on a source checkout).
        if source is None and destination.is_file():
            source = destination
        if source is None:
            log.error("Bundled ActivityWatch binary is missing: %s", name)
            continue

        if is_windows():
            component_dir = destination.parent
            if source.resolve() == destination.resolve():
                if component_matches(component_dir, name, manifest):
                    ready[name] = destination
                    continue
                # No bundled replacement exists (normal app installs download
                # Windows components). Keep a working installed copy instead
                # of deleting it, but only when its runtime files are present.
                if _is_executable(destination) and _files_present(component_dir, files):
                    log.warning(
                        "Installed %s does not match the manifest checksum; keeping it because no bundled replacement is available",
                        name,
                    )
                    ready[name] = destination
                continue
            installed = _install_windows_component(
                name, source, destination, expected, files
            )
            if installed or component_matches(component_dir, name, manifest):
                ready[name] = destination
                continue
            # Staging failed before replacing anything; keep an existing
            # working copy, never delete it for an unverified replacement.
            if _is_executable(destination) and _files_present(component_dir, files):
                ready[name] = destination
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
    """Installed binaries that a bundled copy could replace with a newer one.

    A mismatch alone is not actionable: with no bundled replacement (for
    example a source checkout, or a managed install after the manifest was
    re-pinned but the download has not run), :func:`ensure_binaries` keeps the
    working copy and the mismatch would persist forever. Only report entries
    when there is a real replacement source different from the installed copy.
    An empty list also means "cannot tell": with no manifest there is nothing
    to compare.
    """
    if not is_supported_platform():
        return []
    manifest = load_manifest()
    if not manifest:
        return []
    stale: list[str] = []
    for name in binary_names():
        expected = _expected_hash(manifest, name)
        if expected is None:
            continue
        destination = binary_path(name)
        source = find_bundled(name)
        if source is None:
            continue
        try:
            if source.resolve() == destination.resolve():
                continue
        except OSError:
            continue
        if is_windows():
            fresh = component_matches(destination.parent, name, manifest)
        else:
            fresh = _matches(destination, expected)
        if not fresh:
            stale.append(name)
    return stale


def installed_stamp() -> str:
    """Stable fingerprint of the on-disk installed binaries.

    Used to tell whether the running ActivityWatch supervisor is older than
    the copy now on disk. Stat-only so the startup path stays cheap; replacing
    a binary changes its size and/or mtime.
    """
    parts: list[str] = []
    for name in binary_names():
        path = binary_path(name)
        try:
            info = path.stat()
            parts.append(f"{name}:{info.st_size}:{info.st_mtime_ns}")
        except OSError:
            parts.append(f"{name}:missing")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def binary_version(path: Path, name: str | None = None) -> str:
    """Ask the binary for its version without letting a hang block startup."""
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "timeout": 3,
        "check": False,
    }
    windows = is_windows()
    if windows:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        try:
            result = subprocess.run([str(path), "--version"], **kwargs)
        except ValueError:
            # Tests can simulate Windows on a POSIX host where creationflags
            # is rejected by the real Popen implementation.
            kwargs.pop("creationflags", None)
            result = subprocess.run([str(path), "--version"], **kwargs)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    first = (result.stdout or result.stderr).strip().splitlines()
    return first[0] if first else "unknown"


def binary_report() -> dict[str, dict[str, str]]:
    """Version and SHA-256 for the health report."""
    manifest = load_manifest()
    report: dict[str, dict[str, str]] = {}
    for name in binary_names():
        path = binary_path(name)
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
        version = binary_version(path, name)
        if version == "unknown":
            entry = _expected_entry(manifest, name)
            declared = entry.get("version")
            if isinstance(declared, str) and declared:
                version = declared
        report[name] = {
            "path": str(path),
            "version": version,
            "sha256": digest,
        }
    return report
