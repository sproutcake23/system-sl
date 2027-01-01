# Research worker (B2) packaging

The Deep Research crawler is **not** bundled in the main app. It ships as a
standalone frozen binary (`system-sl-research-worker`), published per
platform as a release asset and downloaded by the app on first use —
the same operational shape as the managed ActivityWatch pair. The app
bundles only `manifest.json` here (pinned worker version, per-platform
asset URLs + SHA-256 + sizes); `src/system_sl/services/research_installer.py`
is the only thing that turns that manifest into an executable under
`~/.local/share/system-sl/research/worker/<version>/`.

The crawler is Spider (`spider_rs`, pinned GitHub-release wheels recorded in
`pyproject.toml`). Browsers are separate again: the worker prefers the user's
installed Chrome/Edge/Chromium (`research/browser_detect.py`), drives it over
CDP with a private profile, and routes all requests through a loopback guard
proxy that enforces the pre-fetch SSRF check. When no Chromium-family browser
exists, the UI offers an optional verified Chrome Headless Shell download
(`browser_manifest.json`) into `~/.local/share/system-sl/research/browsers/`;
plain HTTP crawling works without any browser.

## Pinned crawler wheel

`spider_rs` 2.55.2 is installed from GitHub Releases (not current on PyPI).
Per-platform wheel SHA-256 (also locked in `uv.lock`):

| Platform | Wheel | SHA-256 |
|---|---|---|
| Linux x86_64 | `spider_rs-2.55.2-cp39-abi3-manylinux_2_28_x86_64.whl` | `9f5a1aa9ef2c630fd9daf891d5a45e0d2f7f97c4718b120c8b5a9c726c3b6d32` |
| Linux aarch64 | `spider_rs-2.55.2-cp39-abi3-manylinux_2_28_aarch64.whl` | `d96e8790abcf9daa4af4accef41ae0d404f93aa270c4d2538ef60c0c5a60027b` |
| Windows x86_64 | `spider_rs-2.55.2-cp39-abi3-win_amd64.whl` | `3c788ab4d470b0a12dc9ea353804b55403ecd1d889be34476a6002b686d5ef92` |
| macOS arm64 | `spider_rs-2.55.2-cp39-abi3-macosx_11_0_arm64.whl` | `b2a0a4f66e7609cd467cf4a512bfbd12757258ca26310f48cfcb95f82c58c03d` |
| macOS x86_64 | `spider_rs-2.55.2-cp39-abi3-macosx_10_12_x86_64.whl` | `d157dd99fbced3db7fc532ef4ecfcc2edfb44c78b3931aba339ece3cdf45197c` |

## Publishing a new worker

1. Bump `worker_version` in `manifest.json` and the `release.tag` to the
   matching `research-v<version>` value (hashes stay placeholder-zero
   until the build below produces real ones).
2. Tag and push: `git tag research-v0.2.0 && git push origin research-v0.2.0`.
   `.github/workflows/research-worker.yml` builds Linux + Windows workers,
   smoke-checks each with `--check`, and uploads the archives (plus
   `.sha256` sidecars) to a **pre-release** of that tag. Pre-release is
   load-bearing: the auto-updater polls `/releases/latest`.
3. Copy each asset's SHA-256 and size into `manifest.json` and commit.
4. Only then cut an app release. Until step 3 is done the app fails
   closed with "does not pin a checksum yet" — that is intentional.
5. Bumping the worker version makes already-installed copies stale; the
   app re-downloads on next Deep Research use (version directories are
   kept side by side, delete `research/worker/` to reclaim space).

## Local build

```bash
uv sync --extra research --extra build
uv run pyinstaller packaging/research-worker.spec --noconfirm --clean
dist/system-sl-research-worker/system-sl-research-worker --check
```

In a source checkout the app runs the same worker module directly
(`python -m system_sl.research.worker --check`) and falls back to the
static page-fetch engine when `spider_rs` is not installed.