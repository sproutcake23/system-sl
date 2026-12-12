# Research worker (B2) packaging

The Deep Research crawler is **not** bundled in the main app. It ships as a
standalone frozen binary (`system-sl-research-worker`), published per
platform as a release asset and downloaded by the app on first use —
the same operational shape as the managed ActivityWatch pair. The app
bundles only `manifest.json` here (pinned worker version, per-platform
asset URLs + SHA-256 + sizes); `src/system_sl/services/research_installer.py`
is the only thing that turns that manifest into an executable under
`~/.local/share/system-sl/research/worker/<version>/`.

Browsers are separate again: the worker prefers the user's installed
Chrome/Edge/Chromium (`research/browser_detect.py`) and downloads headless
Chromium via Playwright into `~/.local/share/system-sl/research/browsers/`
only when no system browser is found.

## Publishing a new worker

1. Bump `worker_version` in `manifest.json` and the `release.tag` to the
   matching `research-v<version>` value (hashes stay placeholder-zero
   until the build below produces real ones).
2. Tag and push: `git tag research-v0.1.0 && git push origin research-v0.1.0`.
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
static page-fetch engine when Crawl4AI/Playwright are not installed.