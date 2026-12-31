# Knowledge Notes (Links → Notes + Index)

Turn the links you actually visit into a personal Markdown knowledge base.

## Running it

```bash
uv run system-sl --process-links --hours 24
```

Options: `--since`/`--until` (Unix timestamps), `--out <dir>` (default
`~/Documents/System-SL/knowledge`), `--include-exploring`, `--allow-remote`,
`--max-links`, `--min-duration`.

## Where links come from

The managed ActivityWatch setup records window titles and AFK state only, not
URLs. The pipeline reads ActivityWatch browser buckets (`web.tab.current`) when
they exist and otherwise reads local browser history (Chrome, Chromium, Brave,
Edge, Vivaldi, Firefox) for the chosen time range. Internal pages and local
addresses are ignored; URLs are canonicalized and deduplicated.

## What happens to each link

1. The page is fetched through the existing guarded fetcher
   (`research.page_fetch`): SSRF guard, robots policy, size cap, readable-text
   extraction.
2. The page is embedded with the shared `all-MiniLM-L6-v2` model and compared
   by cosine similarity with your active goals and quests. It is bucketed as
   **Goal**, **Work**, **Learning** (aligned/technical) or **Exploring**.
3. Qualifying links get one Markdown note each under `notes/`. A model writes
   the Summary / Key points / Why it matters sections; the code appends
   **Connections** (nearest existing notes by embedding similarity) and
   **References** (source URL plus outbound links). Page text is treated as
   untrusted and cannot issue instructions.
4. Exploring links are skipped unless `--include-exploring` is passed.
5. `index.md` is regenerated with `Last updated` and headings per bucket, with
   added/updated timestamps on every entry.

Unchanged pages (same content hash) are skipped on later runs. `.state.json`
keeps URL → note mapping, hashes and note vectors.

## Models and privacy

Local LLMs work without any prompt. A remote provider is only used with the
explicit remote-consent flag (`--allow-remote` for the CLI, or the consent
checkbox for goal-based source picking). Without a model, notes fall back to a
plain extractive summary so the pipeline still works offline.

## Daily Intel changes

Daily Intel now scores articles semantically against goals/work, groups cards
into four blocks (Aligned/Exploring × Technical/Non-technical), shows the
matched goal and goal-fit %, reserves 10–15% of cards for sources outside your
selected domains, learns block preferences from Like/Dislike (a dislike boosts
the opposite block), can pick goal-aligned feeds with an LLM, and supports
user/expert source suggestions.
