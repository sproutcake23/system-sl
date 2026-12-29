#!/usr/bin/env python3
"""Repackage the official ActivityWatch Windows release for THE SYSTEM.

Upstream's Windows zip contains the Rust server, a Python/PyInstaller server
build and the two Python/PyInstaller watchers (each of which needs its whole
sibling runtime folder).  THE SYSTEM only needs ``aw-server-rust.exe`` and the
complete ``aw-watcher-window`` / ``aw-watcher-afk`` component trees.

This script verifies the pinned upstream archive, selects that runtime subset,
writes a deterministic ``aw-windows-x86_64.zip`` (fixed order, timestamps and
metadata, stored entries so the bytes do not depend on the host zlib), and
emits the ``windows`` block for ``manifest.json``.

Usage:
    packaging/activitywatch/build-windows.py \
        --source activitywatch-v0.14.6-windows-x86_64.zip \
        --output aw-windows-x86_64.zip \
        --release-tag aw-v1.0.0 \
        --update-manifest packaging/activitywatch/manifest.json \
        --manifest-out manifest-windows.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

RELEASE_BASE_URL = "https://github.com/sproutcake23/System-SL/releases/download"

UPSTREAM = {
    "repository": "https://github.com/ActivityWatch/activitywatch",
    "tag": "v0.14.6",
    "version": "0.14.6",
    "url": (
        "https://github.com/ActivityWatch/activitywatch/releases/download/"
        "v0.14.6/activitywatch-v0.14.6-windows-x86_64.zip"
    ),
    "sha256": "44f08cf03d49bfd1757d3ae81023285280811285155008fc0c4890aac0af0440",
    "size": 110760114,
}

COMPONENTS = {
    "aw-server-rust.exe": "aw-server-rust",
    "aw-watcher-window.exe": "aw-watcher-window",
    "aw-watcher-afk.exe": "aw-watcher-afk",
}
VERSIONS = {
    "aw-server-rust.exe": "aw-server 0.14.6",
    "aw-watcher-window.exe": "aw-watcher-window 0.2.0",
    "aw-watcher-afk.exe": "aw-watcher-afk 0.2.0",
}
# aw-server-rust.exe is standalone.  Only this executable is taken from its
# upstream folder (aw-sync.exe and aw-server.service are intentionally left
# out).  The watchers are one-dir PyInstaller bundles and keep every file.
SELECT_COMPONENTS = (
    ("aw-server-rust.exe", "aw-server-rust", True),
    ("aw-watcher-window.exe", "aw-watcher-window", False),
    ("aw-watcher-afk.exe", "aw-watcher-afk", False),
)
FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


class BuildError(RuntimeError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_parts(name: str) -> tuple[str, ...] | None:
    if not name or name.startswith(("/", "\\")):
        return None
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        return None
    normalized = name.replace("\\", "/")
    parts = tuple(part for part in normalized.split("/") if part not in ("", "."))
    if not parts or any(part == ".." for part in parts):
        return None
    return parts


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def obtain_source(source: Path | None) -> tuple[Path, Path | None]:
    downloaded: Path | None = None
    if source is not None:
        path = source
    else:
        fd, name = tempfile.mkstemp(prefix="aw-windows-upstream-", suffix=".zip")
        os.close(fd)
        path = Path(name)
        downloaded = path
        print(f"downloading {UPSTREAM['url']}", file=sys.stderr)
        request = urllib.request.Request(
            UPSTREAM["url"], headers={"User-Agent": "system-sl/aw-release-builder"}
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response, open(
                path, "wb"
            ) as out:
                total = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > UPSTREAM["size"]:
                        raise BuildError("upstream archive is larger than pinned")
                    out.write(chunk)
        except Exception:
            path.unlink(missing_ok=True)
            raise

    if not path.is_file():
        if downloaded is not None:
            downloaded.unlink(missing_ok=True)
        raise BuildError(f"source archive not found: {path}")
    size = path.stat().st_size
    if size != UPSTREAM["size"]:
        if downloaded is not None:
            downloaded.unlink(missing_ok=True)
        raise BuildError(
            f"upstream archive size mismatch: expected {UPSTREAM['size']}, got {size}"
        )
    digest = sha256_file(path)
    if digest != UPSTREAM["sha256"]:
        if downloaded is not None:
            downloaded.unlink(missing_ok=True)
        raise BuildError(
            f"upstream archive checksum mismatch: expected {UPSTREAM['sha256']}, got {digest}"
        )
    return path, downloaded


def select_entries(source: Path) -> dict[str, bytes]:
    selected: dict[str, bytes] = {}
    seen_casefold: dict[str, str] = {}
    try:
        with zipfile.ZipFile(source) as zf:
            infos = zf.infolist()
            for info in infos:
                if info.flag_bits & 0x1:
                    raise BuildError(f"encrypted entry in upstream archive: {info.filename}")
                if _is_symlink(info):
                    raise BuildError(f"symlink in upstream archive: {info.filename}")
                if _safe_parts(info.filename) is None:
                    raise BuildError(f"unsafe path in upstream archive: {info.filename}")

            for name, component, executable_only in SELECT_COMPONENTS:
                prefix = f"activitywatch/{component}/"
                entries: list[tuple[str, zipfile.ZipInfo]] = []
                for info in infos:
                    if not info.filename.startswith(prefix) or info.is_dir():
                        continue
                    relative = info.filename[len(prefix):]
                    parts = _safe_parts(relative)
                    if parts is None or parts != tuple(relative.replace("\\", "/").split("/")):
                        raise BuildError(f"unsafe path in upstream archive: {info.filename}")
                    if executable_only and relative != name:
                        continue
                    entries.append((relative, info))
                if not any(relative == name for relative, _ in entries):
                    raise BuildError(f"upstream archive is missing {prefix}{name}")
                for relative, info in entries:
                    output_name = f"{component}/{relative}"
                    folded = output_name.casefold()
                    previous = seen_casefold.get(folded)
                    if previous is not None:
                        raise BuildError(
                            f"case-colliding archive entries: {previous!r} and {output_name!r}"
                        )
                    seen_casefold[folded] = output_name
                    data = zf.read(info)
                    if len(data) != info.file_size:
                        raise BuildError(f"size mismatch while reading {info.filename}")
                    selected[output_name] = data
    except zipfile.BadZipFile as exc:
        raise BuildError(f"not a valid zip archive: {exc}") from exc
    return selected


def write_deterministic_zip(entries: dict[str, bytes], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=output.name + ".", suffix=".tmp", dir=output.parent
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as zf:
            for name in sorted(entries):
                info = zipfile.ZipInfo(name, date_time=FIXED_TIMESTAMP)
                info.compress_type = zipfile.ZIP_STORED
                info.create_system = 0
                info.create_version = 20
                info.extract_version = 20
                info.external_attr = 0
                info.internal_attr = 0
                info.extra = b""
                info.comment = b""
                zf.writestr(info, entries[name])
        os.replace(tmp, output)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def build_windows_block(entries: dict[str, bytes], output: Path, release_tag: str,
                        release_base_url: str) -> dict:
    by_component: dict[str, dict[str, bytes]] = {
        component: {} for _, component, _ in SELECT_COMPONENTS
    }
    for output_name, data in entries.items():
        component, _, relative = output_name.partition("/")
        by_component[component][relative] = data

    binaries: dict[str, dict] = {}
    for name, component, _executable_only in SELECT_COMPONENTS:
        files = by_component[component]
        exe = files[name]
        binaries[name] = {
            "sha256": sha256_bytes(exe),
            "version": VERSIONS[name],
            "size": len(exe),
            "files": {
                relative: sha256_bytes(files[relative])
                for relative in sorted(files)
            },
        }

    asset_url = f"{release_base_url.rstrip('/')}/{release_tag}/{output.name}"
    return {
        "aw_version": UPSTREAM["version"],
        "built_with": (
            "packaging/activitywatch/build-windows.py "
            f"(official ActivityWatch {UPSTREAM['tag']} Windows x86_64 repackage)"
        ),
        "upstream": {
            "repository": UPSTREAM["repository"],
            "tag": UPSTREAM["tag"],
            "url": UPSTREAM["url"],
            "sha256": UPSTREAM["sha256"],
            "size": UPSTREAM["size"],
        },
        "binaries": {"x86_64": binaries},
        "release": {
            "tag": release_tag,
            "assets": {
                "x86_64": {
                    "url": asset_url,
                    "sha256": sha256_file(output),
                    "size": output.stat().st_size,
                }
            },
        },
    }


def merge_manifest(path: Path, block: dict) -> dict:
    if path.is_file():
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise BuildError(f"{path} is not a JSON object")
    else:
        manifest = {}
    manifest["windows"] = block
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--source",
        type=Path,
        help="pinned upstream zip (downloaded and verified when omitted)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("aw-windows-x86_64.zip"),
        help="repackaged zip to write (default: ./aw-windows-x86_64.zip)",
    )
    parser.add_argument(
        "--release-tag",
        default="aw-v1.0.0",
        help="aw-v* release tag that will host the repackaged zip",
    )
    parser.add_argument(
        "--release-base-url",
        default=RELEASE_BASE_URL,
        help="base URL for release asset downloads",
    )
    parser.add_argument(
        "--update-manifest",
        type=Path,
        default=None,
        help="merge the generated windows block into this manifest.json",
    )
    parser.add_argument(
        "--manifest-out",
        type=Path,
        default=None,
        help="write the generated windows manifest fragment here",
    )
    args = parser.parse_args(argv)

    downloaded: Path | None = None
    try:
        source, downloaded = obtain_source(args.source)
        entries = select_entries(source)
        write_deterministic_zip(entries, args.output)
        block = build_windows_block(
            entries, args.output, args.release_tag, args.release_base_url
        )
        if args.update_manifest is not None:
            merge_manifest(args.update_manifest, block)
        if args.manifest_out is not None:
            args.manifest_out.parent.mkdir(parents=True, exist_ok=True)
            args.manifest_out.write_text(
                json.dumps({"windows": block}, indent=2) + "\n",
                encoding="utf-8",
            )
    except (BuildError, OSError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if downloaded is not None:
            downloaded.unlink(missing_ok=True)

    asset = block["release"]["assets"]["x86_64"]
    print(
        f"wrote {args.output} ({asset['size']} bytes, sha256 {asset['sha256']}, "
        f"{len(entries)} files)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
