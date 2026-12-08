# Bundled ActivityWatch components

THE SYSTEM ships static Linux builds of two ActivityWatch components so the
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

The full license texts are in this directory. The components are unmodified
except for the build targets described above.

ActivityWatch is a separate project and is not affiliated with THE SYSTEM.
