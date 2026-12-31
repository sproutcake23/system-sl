# Knowledge Notes (Links → Notes + Index)

Turn the links you actually visit into a personal Markdown knowledge base.

## Running it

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
   extraction.
2. The page is embedded with the shared `all-MiniLM-L6-v2` model and compared
   by cosine similarity with your active goals and quests. It is bucketed as
   **Goal**, **Work**, **Learning** (aligned/technical) or **Exploring**.
3. Qualifying links get one independent Markdown note each under `notes/`. A
   model writes Summary / Key points / Why it matters, plus **Connections**
   (nearest existing notes by embedding similarity) and **References** (source
   URL plus site/outbound links); the code adds deterministic Connections and
   References only when the model leaves them out. Page text is treated as
   untrusted and cannot issue instructions.
4. Exploring links are skipped unless `--include-exploring` is passed.
5. `index.md` is regenerated with `Last updated` and headings per bucket, with
   added/updated timestamps on every entry and a `## Daily Chats` section for
   chat summaries.

Unchanged pages (same content hash) are skipped on later runs. `.state.json`
keeps URL → note mapping, hashes and note vectors.

## Models and privacy

Local LLMs work without any prompt. A remote provider is only used with the
explicit remote-consent flag (`--allow-remote` for the CLI, or the consent
checkbox for goal-based source picking). Without a model, notes fall back to a
plain extractive summary so the pipeline still works offline.

## Daily chat summaries

At the end of each local day the app summarizes that day's conversations into
`chats/YYYY-MM-DD.md` inside the same knowledge folder and lists it in
`index.md`. The summary covers an overview, key topics, decisions/insights and
tasks/goals/follow-ups. It runs automatically after 23:30 (and catches up on
the next launch if the app was closed); a remote model is only used when
allowed, otherwise a local model or a deterministic digest is used.

Run it manually with:

```bash
uv run system-sl --summarize-chats --date 2026-12-31
```

Options: `--date YYYY-MM-DD` (default today), `--out <dir>`, `--force`,
`--allow-remote`.

## Knowledge-folder tools for the app LLM

The chat agent gets four tools — `knowledge_list`, `knowledge_read`,
`knowledge_write`, `knowledge_edit` — restricted to the single knowledge folder
(`~/Documents/System-SL/knowledge`, or `SYSTEM_SL_KNOWLEDGE_DIR`). Paths are
resolved inside that root: `..`, absolute paths outside it and symlinks that
escape it are refused. Only UTF-8 text is supported, reads/writes are size
capped, writes are atomic, and `.state.json` cannot be edited. This lets the
assistant read, write and edit the notes, summaries and index without reaching
the rest of the filesystem.

## Daily Intel changes

Daily Intel now scores articles semantically against goals/work, groups cards
into four blocks (Aligned/Exploring × Technical/Non-technical), shows the
matched goal and goal-fit %, reserves 10–15% of cards for sources outside your
selected domains, learns block preferences from Like/Dislike (a dislike boosts
the opposite block), can pick goal-aligned feeds with an LLM, and supports
user/expert source suggestions.
