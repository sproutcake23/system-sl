#!/usr/bin/env bash
# Build the static Linux ActivityWatch binaries THE SYSTEM ships.
#
# Usage:
#   packaging/activitywatch/build-musl.sh [x86_64] [aarch64]
#
# Requirements: rustup with the *-unknown-linux-musl targets, and Zig (0.17 or
# newer) on PATH or in $ZIG. Zig supplies a musl-targeted C compiler for the
# bundled SQLite and the few C crates, so no musl-gcc or host sysroot is
# needed. Rust's own `rust-lld` does the final link; using zig as the linker
# would add a second CRT and fail with "duplicate symbol: _start".
#
# The output is written to packaging/activitywatch/bin/<arch>/ and the pinned
# SHA-256 manifest is regenerated. Nothing is committed automatically.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="$ROOT/packaging/activitywatch/bin"
WORK="${WORK:-$ROOT/build/activitywatch-src}"
ZIG="${ZIG:-$(command -v zig || true)}"

AW_SERVER_REPO="https://github.com/ActivityWatch/aw-server-rust.git"
AW_SERVER_REV="6ffb95d47ef4a777bc121a9b786ccbb48daa6bd2"
AWATCHER_REPO="https://github.com/2e3s/awatcher.git"
AWATCHER_REV="c32ca62c66e6ff4f2949b841ec20d30c778d11ba"

ARCHES=("$@")
if [ ${#ARCHES[@]} -eq 0 ]; then
    ARCHES=(x86_64 aarch64)
fi

if [ -z "$ZIG" ] || [ ! -x "$ZIG" ]; then
    echo "error: zig not found. Set ZIG=/path/to/zig or install Zig 0.17+." >&2
    exit 1
fi

# aw-server-rust embeds the compiled aw-webui into the binary at build time, so
# Node is needed to build the web assets (the same toolchain upstream's own
# Docker build uses). Without it the server would only serve the API.
if ! command -v npm >/dev/null 2>&1; then
    echo "error: npm not found. Node.js is required to build the aw-webui assets." >&2
    exit 1
fi

for arch in "${ARCHES[@]}"; do
    case "$arch" in
        x86_64|aarch64) ;;
        *) echo "error: unsupported arch '$arch' (use x86_64 or aarch64)" >&2; exit 1 ;;
    esac
    if ! rustup target list --installed | grep -qx "${arch}-unknown-linux-musl"; then
        echo "error: run: rustup target add ${arch}-unknown-linux-musl" >&2
        exit 1
    fi
done

mkdir -p "$WORK" "$OUT"

clone_rev() {
    local repo="$1" rev="$2" dest="$3"
    if [ ! -d "$dest/.git" ]; then
        git clone --quiet "$repo" "$dest"
    fi
    git -C "$dest" fetch --quiet origin "$rev" || true
    git -C "$dest" checkout --quiet "$rev"
}

clone_rev "$AW_SERVER_REPO" "$AW_SERVER_REV" "$WORK/aw-server-rust"
clone_rev "$AWATCHER_REPO" "$AWATCHER_REV" "$WORK/awatcher"

# aw-server-rust embeds the compiled web UI with rust-embed, reading the assets
# from $AW_WEBUI_DIR (aw-server/build.rs). The submodule is pinned by the
# aw-server-rust revision above, and its lockfile makes the build reproducible.
# If aw-webui is not built, build.rs merely warns and the shipped binary serves
# the API but a "web UI missing" placeholder at "/".
git -C "$WORK/aw-server-rust" submodule update --init --recursive
make -C "$WORK/aw-server-rust/aw-webui" build
WEBUI_DIR="$WORK/aw-server-rust/aw-webui/dist"
if [ ! -f "$WEBUI_DIR/index.html" ]; then
    echo "error: aw-webui did not build ($WEBUI_DIR/index.html missing);" >&2
    echo "       refusing to produce an aw-server-rust without the web UI." >&2
    exit 1
fi

# cc-rs adds the Rust triple to a clang-compatible compiler. Zig wants
# "<arch>-linux-musl", so drop the injected --target and add our own.
make_cc() {
    local arch="$1" path="$2"
    cat > "$path" <<EOF
#!/usr/bin/env bash
args=()
for a in "\$@"; do
  [[ "\$a" == --target=* ]] && continue
  [[ "\$a" == -target ]] && { skip=1; continue; }
  if [[ "\${skip:-0}" == 1 ]]; then skip=0; continue; fi
  args+=("\$a")
done
exec "$ZIG" cc --target=${arch}-linux-musl "\${args[@]}"
EOF
    chmod +x "$path"
}

# smithay-client-toolkit's build script requires an xkbcommon .pc file. The
# code path that would use it is not linked into the final binary (the
# previous release binaries have no libxkbcommon dependency), so an empty
# static library is enough to satisfy the probe and keep the build static.
mkdir -p "$WORK/fakepc/lib" "$WORK/fakepc/include"
cat > "$WORK/fakepc/xkbcommon.pc" <<EOF
prefix=$WORK/fakepc
libdir=\${prefix}/lib
includedir=\${prefix}/include
Name: xkbcommon
Description: build-only stub for a static musl build
Version: 1.7.0
Libs: -L\${libdir} -lxkbcommon
Cflags: -I\${includedir}
EOF
ar rcs "$WORK/fakepc/lib/libxkbcommon.a"

for arch in "${ARCHES[@]}"; do
    echo "==> building $arch"
    make_cc "$arch" "$WORK/zigcc-$arch"
    cat > "$WORK/zigar" <<EOF
#!/usr/bin/env bash
exec "$ZIG" ar "\$@"
EOF
    chmod +x "$WORK/zigar"

    target="${arch}-unknown-linux-musl"
    common_env=(
        "CC=$WORK/zigcc-$arch"
        "CXX=$WORK/zigcc-$arch"
        "AR=$WORK/zigar"
        "RUSTFLAGS=-C linker=rust-lld"
        "PKG_CONFIG_ALLOW_CROSS=1"
        "PKG_CONFIG_PATH=$WORK/fakepc"
        "AW_WEBUI_DIR=$WEBUI_DIR"
    )

    ( cd "$WORK/aw-server-rust" && env "${common_env[@]}" \
        cargo build --release --target "$target" --bin aw-server )
    ( cd "$WORK/awatcher" && env "${common_env[@]}" \
        cargo build --release --target "$target" --bin awatcher )

    mkdir -p "$OUT/$arch"
    install -m 0755 "$WORK/aw-server-rust/target/$target/release/aw-server" "$OUT/$arch/aw-server-rust"
    install -m 0755 "$WORK/awatcher/target/$target/release/awatcher" "$OUT/$arch/aw-awatcher"
done

python3 - "$OUT" "${ARCHES[@]}" <<'PY'
import hashlib
import json
import subprocess
import sys
from pathlib import Path

out = Path(sys.argv[1])
arches = sys.argv[2:]
manifest_path = out / "manifest.json"
previous = {}
if manifest_path.is_file():
    try:
        previous = json.loads(manifest_path.read_text())
    except json.JSONDecodeError:
        previous = {}

binaries = previous.get("binaries", {})
for arch in arches:
    binaries.setdefault(arch, {})
    for name in ("aw-server-rust", "aw-awatcher"):
        path = out / arch / name
        if not path.is_file():
            raise SystemExit(f"missing build output: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        try:
            version = subprocess.run(
                [str(path), "--version"], capture_output=True, text=True, check=True
            ).stdout.strip().splitlines()[0]
        except (OSError, subprocess.CalledProcessError, IndexError):
            # Cross-building: an aarch64 binary cannot run on an x86_64 host
            # without qemu. Reuse the version recorded in a previous manifest,
            # or the pinned upstream version, so the manifest still builds.
            version = (
                previous.get("binaries", {})
                .get(arch, {})
                .get(name, {})
                .get("version")
            )
            if not version:
                version = {
                    "aw-server-rust": "aw-server 0.14.0",
                    "aw-awatcher": "Activity Watcher 0.4.0",
                }[name]
        binaries[arch][name] = {
            "sha256": digest,
            "version": version,
            "size": path.stat().st_size,
        }

manifest = {
    "schema": 1,
    "built_with": "packaging/activitywatch/build-musl.sh (zig cc + rust-lld)",
    "binaries": binaries,
}
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
print(f"wrote {manifest_path}")
PY

echo "==> done"
ls -lh "$OUT"/*/aw-* 2>/dev/null || true
