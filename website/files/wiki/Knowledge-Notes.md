# Knowledge Notes (Visited Links → Notes + Index)

Turn the links you actually visit into a personal Markdown knowledge base.

## Automatic processing (Settings → Knowledge)

Processing is **off by default**. Enable **Settings → Knowledge →
Process visited links automatically** and the app runs the pipeline in the
background every **6 hours** by default (configurable 1–168 h) while it is
open, including minimized to the tray. Fully quitting the app stops runs;
the next launch catches up when overdue.

Each run processes links visited since the previous run (first run: last 24 h,
capped at 7 days), up to the configured max-links limit (default 50).
**Run Now** in the same tab processes once immediately.

## Manual CLI

```bash
uv run system-sl --process-links --hours 24
```

Options: `--all` (use all links still in ActivityWatch/browser history, with
no limit unless `--max-links` is given), `--since`/`--until` (Unix timestamps),
`--out <dir>` (default `~/Documents/System-SL/knowledge`),
`--include-exploring`, `--allow-remote`, `--max-links` (`0` = no limit),
`--min-duration`.

## Where links come from

The managed ActivityWatch setup records window titles and AFK state only, not
URLs. The pipeline reads ActivityWatch browser buckets (`web.tab.current`) when
they exist and otherwise reads local browser history (Chrome, Chromium, Brave,
Edge, Vivaldi, Firefox) for the chosen time range. Internal pages and local
addresses are ignored; URLs are canonicalized and deduplicated.

## What happens to each link

1. The page is fetched through the existing guarded fetcher
   (`research.page_fetch`): SSRF guard, robots policy, size cap, readable-text
   extraction. This is a single-page fetch — not the Spider crawler.
2. The page is embedded with the shared `all-MiniLM-L6-v2` model and compared
   by cosine similarity with your active goals and tasks. It is bucketed as
   **Goal**, **Work**, **Learning** (aligned/technical) or **Exploring**.
3. Qualifying links get one independent Markdown note each under `notes/`. A
   model writes Summary / Key points / Why it matters, plus **Connections**
   (nearest existing notes by embedding similarity) and **References** (source
   URL plus site/outbound links); the code adds deterministic Connections and
   References only when the model leaves them out. Page text is treated as
   untrusted and cannot issue instructions.
4. Exploring links are skipped unless `--include-exploring` (CLI) or the
   matching Settings checkbox is on.
5. `index.md` is regenerated with `Last updated` and headings per bucket, with
   added/updated timestamps on every entry.

Unchanged pages (same content hash) are skipped on later runs. `.state.json`
keeps URL → note mapping, hashes and note vectors.

## Models and privacy

Notes use the separate **local model** configured in **Settings → Local
Model** (managed Qwen3-0.6B Q8_0 via `llama-server`, a detected LM Studio /
Ollama model, or a manual loopback endpoint) — never the chat provider by
default. A remote chat LLM is only used with explicit consent
(`--allow-remote` on the CLI, or **Allow remote LLM for notes** in Settings).
Without any model, notes fall back to a plain extractive summary (first
~700 chars as Summary, up to 5 sentences as Key points) so the pipeline still
works offline.

The old browser-bookmark importer (spaCy-based, `feat/bookmark-signal`) is
not part of this feature and remains unmerged/abandoned.
