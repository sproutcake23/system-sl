#!/usr/bin/env python3
"""Verify the pinned ActivityWatch binaries before packaging them.

Run from a checkout with no dependencies:

    python packaging/activitywatch/verify-binaries.py            # all arches
    python packaging/activitywatch/verify-binaries.py x86_64     # one arch

Checks the SHA-256 manifest, the ELF architecture and that the executable has
no ``PT_INTERP`` program header (i.e. it is statically linked). Exits non-zero
on the first problem so CI and release builds stop before shipping a binary
that would not run on a clean machine.
"""

from __future__ import annotations

import hashlib
import json
import struct
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent / "bin"
MANIFEST = Path(__file__).resolve().parent / "manifest.json"
NAMES = ("aw-server-rust", "aw-awatcher")
ELF_MACHINE = {"x86_64": 62, "aarch64": 183}
PT_INTERP = 3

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


def main(argv: list[str]) -> int:
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read {MANIFEST}: {exc}", file=sys.stderr)
        return 1

    binaries = manifest.get("binaries", {})
    requested = argv[1:] or sorted(binaries)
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
