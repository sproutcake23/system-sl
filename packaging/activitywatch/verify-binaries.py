#!/usr/bin/env python3
"""Verify the pinned ActivityWatch binaries before packaging them.

Run from a checkout with no dependencies:

    python packaging/activitywatch/verify-binaries.py            # Linux arches
    python packaging/activitywatch/verify-binaries.py x86_64     # one Linux arch
    python packaging/activitywatch/verify-binaries.py --windows aw-windows-x86_64.zip

The Linux checks verify the SHA-256 manifest, the ELF architecture and that
the executable has no ``PT_INTERP`` program header (i.e. it is statically
linked). The Windows check verifies the repackaged archive checksum, every
component/runtime file hash, the exact file set and PE executable headers.
Exits non-zero on the first problem so CI and release builds stop before
shipping a binary that would not run on a clean machine.
"""

from __future__ import annotations

import hashlib
import json
import stat
import struct
import sys
import zipfile
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent / "bin"
MANIFEST = Path(__file__).resolve().parent / "manifest.json"
NAMES = ("aw-server-rust", "aw-awatcher")
ELF_MACHINE = {"x86_64": 62, "aarch64": 183}
PT_INTERP = 3
WINDOWS_COMPONENTS = (
    ("aw-server-rust.exe", "aw-server-rust"),
    ("aw-watcher-window.exe", "aw-watcher-window"),
    ("aw-watcher-afk.exe", "aw-watcher-afk"),
)

# After a vue-cli build, aw-webui/dist/index.html still contains this element,
# so its presence in the binary proves the web UI was embedded at compile time
# (aw-server/build.rs only warns and compiles without it when AW_WEBUI_DIR is
# unset, which silently ships an API-only server).
WEBUI_MARKER = b'<div id="app">'
WEBUI_OWNER = "aw-server-rust"


def verify(arch: str, name: str, entry: dict) -> None:
    path = BIN_DIR / arch / name
    if not path.is_file():
        raise SystemExit(f"missing binary: {path}")

    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != entry.get("sha256"):
        raise SystemExit(f"checksum mismatch for {path}: {digest}")

    if data[:4] != b"\x7fELF":
        raise SystemExit(f"not an ELF executable: {path}")
    machine = struct.unpack_from("<H", data, 18)[0]
    if machine != ELF_MACHINE[arch]:
        raise SystemExit(f"{path} is ELF machine {machine}, expected {ELF_MACHINE[arch]}")

    phoff = struct.unpack_from("<Q", data, 32)[0]
    phentsize = struct.unpack_from("<H", data, 54)[0]
    phnum = struct.unpack_from("<H", data, 56)[0]
    kinds = {
        struct.unpack_from("<I", data, phoff + index * phentsize)[0]
        for index in range(phnum)
    }
    if PT_INTERP in kinds:
        raise SystemExit(f"{path} is dynamically linked")

    if name == WEBUI_OWNER and WEBUI_MARKER not in data:
        raise SystemExit(
            f"{path} has no embedded web UI (marker {WEBUI_MARKER!r} missing); "
            "rebuild with AW_WEBUI_DIR pointing at a built aw-webui"
        )

    print(f"ok {arch}/{name} {entry.get('version', '')} {digest[:16]}…")


def _safe_relative(relative: str) -> bool:
    if not isinstance(relative, str) or not relative:
        return False
    if relative.startswith(("/", "\\")):
        return False
    if len(relative) >= 2 and relative[1] == ":" and relative[0].isalpha():
        return False
    parts = relative.replace("\\", "/").split("/")
    return all(
        part not in ("", ".", "..") and ":" not in part and "\x00" not in part
        for part in parts
    )


def verify_windows_archive(path: Path, manifest: dict) -> int:
    block = manifest.get("windows")
    if not isinstance(block, dict):
        print("manifest has no windows block", file=sys.stderr)
        return 1
    asset = block.get("release", {}).get("assets", {}).get("x86_64", {})
    if not path.is_file():
        print(f"missing Windows archive: {path}", file=sys.stderr)
        return 1
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if len(data) != asset.get("size"):
        print(
            f"size mismatch for {path}: {len(data)} != {asset.get('size')}",
            file=sys.stderr,
        )
        return 1
    if digest != asset.get("sha256"):
        print(f"checksum mismatch for {path}: {digest}", file=sys.stderr)
        return 1

    binaries = block.get("binaries", {}).get("x86_64", {})
    expected: dict[str, str] = {}
    for name, component in WINDOWS_COMPONENTS:
        entry = binaries.get(name)
        if not isinstance(entry, dict):
            print(f"windows/{name} is missing from the manifest", file=sys.stderr)
            return 1
        files = entry.get("files")
        if not isinstance(files, dict) or name not in files:
            print(f"windows/{name} has no pinned runtime file map", file=sys.stderr)
            return 1
        if files.get(name) != entry.get("sha256"):
            print(f"windows/{name} executable hash differs from files map", file=sys.stderr)
            return 1
        for relative, file_digest in files.items():
            if not _safe_relative(relative):
                print(f"unsafe manifest path for {name}: {relative}", file=sys.stderr)
                return 1
            expected[f"{component}/{relative}"] = file_digest

    seen: set[str] = set()
    folded: set[str] = set()
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            for info in infos:
                if info.is_dir() or info.flag_bits & 0x1:
                    raise SystemExit(f"unexpected/encrypted entry: {info.filename}")
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise SystemExit(f"symlink entry: {info.filename}")
                if not _safe_relative(info.filename):
                    raise SystemExit(f"unsafe entry: {info.filename}")
                if info.filename in seen or info.filename.casefold() in folded:
                    raise SystemExit(f"duplicate/case-colliding entry: {info.filename}")
                if info.filename not in expected:
                    raise SystemExit(f"unexpected entry: {info.filename}")
                seen.add(info.filename)
                folded.add(info.filename.casefold())
                payload = zf.read(info)
                if len(payload) != info.file_size:
                    raise SystemExit(f"size mismatch for {info.filename}")
                if hashlib.sha256(payload).hexdigest() != expected[info.filename]:
                    raise SystemExit(f"checksum mismatch for {info.filename}")
                if info.filename.rsplit("/", 1)[-1].endswith(".exe"):
                    if payload[:2] != b"MZ":
                        raise SystemExit(f"not a PE executable: {info.filename}")
    except (OSError, zipfile.BadZipFile) as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return 1

    missing = sorted(set(expected) - seen)
    if missing:
        print(f"missing archive entries: {', '.join(missing[:5])}", file=sys.stderr)
        return 1
    print(
        f"ok windows/x86_64 {block.get('aw_version', '')} {digest[:16]}… "
        f"({len(seen)} files)"
    )
    return 0


def main(argv: list[str]) -> int:
    manifest_path = MANIFEST
    args = list(argv[1:])
    if "--manifest" in args:
        index = args.index("--manifest")
        if index + 1 >= len(args):
            print("--manifest requires a path", file=sys.stderr)
            return 1
        manifest_path = Path(args[index + 1])
        del args[index : index + 2]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read {manifest_path}: {exc}", file=sys.stderr)
        return 1

    if args[:1] == ["--windows"]:
        archive = Path(args[1]) if len(args) > 1 else Path("aw-windows-x86_64.zip")
        return verify_windows_archive(archive, manifest)

    binaries = manifest.get("binaries", {})
    requested = args or sorted(binaries)
    unknown = [arch for arch in requested if arch not in ELF_MACHINE]
    if unknown:
        print(f"unsupported architecture: {', '.join(unknown)}", file=sys.stderr)
        return 1
    missing = [arch for arch in requested if arch not in binaries]
    if missing:
        print(f"architecture missing from the manifest: {', '.join(missing)}", file=sys.stderr)
        return 1

    for arch in requested:
        for name in NAMES:
            entry = binaries[arch].get(name)
            if entry is None:
                print(f"{arch}/{name} is missing from the manifest", file=sys.stderr)
                return 1
            verify(arch, name, entry)

    print(f"verified {len(requested)} architecture(s): {', '.join(requested)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
