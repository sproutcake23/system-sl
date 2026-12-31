# Managed ActivityWatch components

THE SYSTEM does not bundle ActivityWatch executables. It downloads the pinned
release for the current platform on first use and verifies it against
`packaging/activitywatch/manifest.json`.

## Linux components

The Linux builds are static musl builds of two ActivityWatch components so the
tracker works on any glibc or musl distribution, without the user installing a
distribution package that may be a different version or not exist.

| Component | Upstream | Version | Commit | License |
|---|---|---|---|---|
| `aw-server-rust` | [ActivityWatch/aw-server-rust](https://github.com/ActivityWatch/aw-server-rust) | 0.14.0 | `6ffb95d47ef4a777bc121a9b786ccbb48daa6bd2` | MPL-2.0 |
| `aw-awatcher` | [2e3s/awatcher](https://github.com/2e3s/awatcher) | 0.4.0 | `c32ca62c66e6ff4f2949b841ec20d30c778d11ba` | MPL-2.0 |
| Focused Window D-Bus (GNOME extension) | [flexagoon/focused-window-dbus](https://github.com/flexagoon/focused-window-dbus) | `focused-window-dbus@flexagoon.com` | vendored source | MIT |

The binaries are built from those commits with
`packaging/activitywatch/build-musl.sh` for `x86_64-unknown-linux-musl` and
`aarch64-unknown-linux-musl`. They are static (`ldd` reports "statically
linked"), so the host glibc version is irrelevant. The only change applied at
runtime is that the GNOME extension's `metadata.json` may gain the running
GNOME major version when it is newer than the upstream supported list; that
patched copy lives in the user's home, never in the bundled source.

## Windows components

The Windows x86_64 package is a deterministic repackage of the official
[ActivityWatch v0.14.6 Windows release](https://github.com/ActivityWatch/activitywatch/releases/tag/v0.14.6)
by `packaging/activitywatch/build-windows.py`. It contains the standalone Rust
server and the complete PyInstaller runtime folder for each official watcher.
The two watchers are separate processes on Windows because upstream
`2e3s/awatcher` has no Windows backend.

| Component | Upstream | Version | License |
|---|---|---|---|
| `aw-server-rust.exe` | ActivityWatch/aw-server-rust | 0.14.6 | MPL-2.0 |
| `aw-watcher-window.exe` + runtime files | ActivityWatch/aw-watcher-window | 0.2.0 | MPL-2.0 |
| `aw-watcher-afk.exe` + runtime files | ActivityWatch/aw-watcher-afk | 0.2.0 | MPL-2.0 |

The PyInstaller watcher bundles also contain the Python runtime and their
Python dependencies (for example `aw-client`, `requests`, `pywin32` and `wmi`);
those components remain under their respective upstream licenses.

The full ActivityWatch MPL-2.0 texts are in this directory. The components are
unmodified except for deterministic repackaging (selecting the server and
watcher runtime folders, fixed archive metadata/timestamps, and stored
compression).

ActivityWatch is a separate project and is not affiliated with THE SYSTEM.
