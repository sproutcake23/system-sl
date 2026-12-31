# Building and Releasing

## Building a standalone executable

Use the provided build script:

```bash
uv run build-sl
```

This runs PyInstaller with `packaging/system-sl.spec`, which the release workflow also uses, to produce a single one-file executable named `system-sl` in `dist/`:

- `--windowed --noconsole` — no terminal window on launch
- Bundles `assets/`, `packaging/activitywatch/manifest.json` and its license texts (no ActivityWatch binaries or extension on Windows; the GNOME extension is Linux-only), the `all-MiniLM-L6-v2` embedding model (from `vendor/models/` when present), and the spellchecker dictionary
- On Linux, bundles the `tesseract` and `poppler` binaries from `/usr/bin`, so install them first. On Windows, this script skips OCR; the release workflow collects those tools itself
- Bundles `vendor/wallust/wallust` (or `wallust.exe`) when the release workflow has downloaded it. A local build without it warns, and Dynamic mode then needs `wallust` on `PATH` or `SYSTEM_SL_WALLUST` set
- Leaves out parts of Qt and the Google API library that the app doesn't use
- Entry point: `system_sl/frontend/gui/main.py`

The result is a self-contained binary for your current OS.

To build the AppImage on Linux, which makes its own one-folder build so that it doesn't unpack on every launch:

```bash
uv run python packaging/appimage/build-appimage.py
```

## Preparing a release

Releases are built by GitHub Actions (`.github/workflows/release.yml`), not by hand. The workflow downloads `all-MiniLM-L6-v2` into `vendor/models/all-MiniLM-L6-v2` before PyInstaller runs, so the persona engine works offline.

1. Bump `__version__` in `src/system_sl/__init__.py` in a `chore: bump version to X.Y.Z` pull request. `pyproject.toml` reads the version from there.
2. After it merges, push a `vX.Y.Z` tag:

   ```bash
   git tag vX.Y.Z
   git push origin vX.Y.Z
   ```

The tag triggers the workflow, which builds on Linux and Windows and publishes a GitHub release containing:

- `system-sl-X.Y.Z-x86_64.AppImage` and its `.zsync` file
- `system-sl-linux.tar.xz`
- `system-sl-setup.exe`
- `system-sl-windows.zip`
- `SHA256SUMS.txt` and its signature, `SHA256SUMS.txt.sig`

Users with **Auto Update** on receive it at their next launch.

Pull requests that change the build also run the workflow, without publishing anything. Both platforms must pass checks in the built binary: `--check-ocr` reads a generated scanned PDF using only the bundled tools, `--check-gui` opens the main window, loads a sound, and confirms the Google Tasks API description is present, `--check-theme` runs the bundled wallust on a generated image and verifies Dynamic mode produces a complete palette, `--check-vector` loads the bundled embedding model with the network disabled and confirms it produces a normalized 384-dim vector, `--check-web-search` confirms DDGS/primp and the bundled SearXNG templates are present, and `--check-research` confirms the Deep Research manifest is bundled while the crawler stack is not. Both platforms also confirm that the ActivityWatch manifest and licenses are bundled and no ActivityWatch binaries (or GNOME extension on Windows) leaked into the app. The Linux job also extracts the AppImage and fails if any Crawl4AI/Playwright/Spider/litellm/browser payload leaked into it.

## ActivityWatch releases

Managed ActivityWatch components are published separately from app releases by `.github/workflows/activitywatch-release.yml` from an `aw-v*` tag as a pre-release (pre-release is load-bearing: the auto-updater polls `/releases/latest`, the same constraint as Deep Research). The workflow builds the static Linux `aw-server-rust` + `aw-awatcher` tarballs for x86_64 and aarch64 with `packaging/activitywatch/build-musl.sh`, and repackages the pinned official ActivityWatch v0.14.6 Windows x86_64 release into `aw-windows-x86_64.zip` with `packaging/activitywatch/build-windows.py`. The Windows job verifies the archive hashes and deterministic output, and uploads `manifest-windows.json` alongside the Linux manifests. Copy the hashes from those assets into `packaging/activitywatch/manifest.json` (keep the Linux top-level schema unchanged and update the `windows` block), while CI validates both platforms. The app itself ships only the manifest and license texts; it downloads, checksum-verifies and installs the components per user at runtime.

## Deep Research worker

Deep Research (see [Features](Features#web-search-and-deep-research)) runs in a standalone worker binary that is **not** part of the app artifacts. It is built by `packaging/research-worker.spec` and published by `.github/workflows/research-worker.yml` from a `research-v*` tag as a pre-release (pre-release is load-bearing: the auto-updater polls `/releases/latest`, the same constraint as the ActivityWatch assets). The app ships only `packaging/research/manifest.json` — pinned worker version, per-platform asset URLs and SHA-256 hashes — and downloads + verifies the worker on first use, then drives any system Chrome/Edge/Chromium or a downloaded headless Chromium. The full publishing sequence (tag, build, copy hashes into the manifest, commit, then release the app) is in `packaging/research/README.md` in the repository. Until the manifest pins real hashes, Deep Research fails closed with a "not published yet" message.

## Release signing

The auto-updater installs a release only if `SHA256SUMS.txt` is signed by the
project's Ed25519 release key. The release workflow signs it with the
`RELEASE_SIGNING_KEY` repository secret and fails if the secret is missing.
The matching public key is built into the app as `RELEASE_PUBLIC_KEY_PEM` in
`src/system_sl/utils/release_signing.py`; with no public key there, the app
refuses every update.

To create the key (once), keep the private key outside the repository:

```bash
openssl genpkey -algorithm ed25519 -out ~/system-sl-release.pem
chmod 600 ~/system-sl-release.pem
gh secret set RELEASE_SIGNING_KEY < ~/system-sl-release.pem
openssl pkey -in ~/system-sl-release.pem -pubout   # paste into RELEASE_PUBLIC_KEY_PEM
```

Back up the private key somewhere safe and offline. If it is lost, releases
can't be signed for apps that already have the old public key; if it leaks,
anyone can sign an update. To rotate it, ship a release with the new public
key while the old key still signs, then switch the secret.

## Google OAuth client

Release builds bundle the app's Google OAuth client as
`assets/google_oauth_client.json`. The release workflow writes it from the
`GOOGLE_OAUTH_CLIENT` repository secret and fails if the secret is missing or
is not a Desktop app client. Set or rotate it with:

```bash
gh secret set GOOGLE_OAUTH_CLIENT < path/to/client.json
```

The file is gitignored and must never be committed. For a local build that
includes it, copy your client to `src/system_sl/assets/google_oauth_client.json`
before running `uv run build-sl`.

## Development setup

```bash
uv sync
uv run system-sl
```

Run the project from source during development; use the built executable only for release artifacts.
