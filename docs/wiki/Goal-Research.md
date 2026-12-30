# Goal Research

Goal Research turns your active goals and tasks into a saved Markdown research
brief, entirely on your machine:

```
tasks.json + goals.json
  -> local LLM: generate web search queries
  -> DDGS or local SearXNG: collect candidate URLs
  -> Spider research worker: crawl the public pages through the SSRF guard
  -> local LLM: summarize the crawled text into grounded Markdown
  -> ~/.config/system-sl/research_briefs/<timestamp>.md
```

It is **off by default**. Enable it with the **target** button beside the chat
input, then ask the assistant to "research my goals" or "find resources for my
quests". The assistant calls `goal_research`, reports the saved file path, and
summarises its findings with source citations. Stop interrupts every stage.

## Local model — downloaded on demand, never bundled

No LLM weights ship in the app, AppImage, or installer. The default model is
`LiquidAI/LFM3-1.7B-GGUF` (`LFM3-1.7B-Q8_0.gguf`, **1,846,238,496 bytes ≈
1.72 GiB**), pinned to a fixed Hugging Face revision and SHA-256 in
`packaging/models/manifest.json`. Its license is the **LFM Open License v1.0**
(commercial use limited to organisations below $10M annual revenue), so the
weights are not redistributed with this GPL application.

When you enable Goal Research without a local LLM endpoint configured, the app
asks before downloading the GGUF straight from Hugging Face. The download uses
Range-resume retries, verifies SHA-256, and installs to:

- Linux: `~/.local/share/system-sl/models/` (or `$XDG_DATA_HOME/system-sl/models`)
- Windows: `%LOCALAPPDATA%\system-sl\models`

If you already own a verified copy in `~/.lmstudio/models/` or the Hugging Face
hub cache, it is adopted without re-downloading. Delete that directory to
reclaim the space.

A GGUF alone is not a server: the app launches `llama-server` (from `llama.cpp`)
on `127.0.0.1` with a free port and `--reasoning off`, and stops it when the
job finishes. Install `llama.cpp` (or set `SYSTEM_SL_LLAMA_SERVER`) if it is not
on `PATH`.

### Using your own local endpoint instead

If **Settings → LLM** already points at a local OpenAI-compatible server
(Ollama, LM Studio, vLLM, `llama-server`, etc.), Goal Research uses that
endpoint and model directly — no GGUF download at all. A 1.7B–4B instruction
model with thinking disabled works best; LFM3-1.7B and Qwen3.5-4B are good
choices. **Remote providers are refused**: goals and tasks never leave your
machine.

## Privacy, safety, and limits

- The query-generation and summary prompts live in
  `src/system_sl/chatbot/research_prompts.py`. Both are plain text templates
  with strict JSON / Markdown structure.
- Crawled pages are treated as untrusted data: prompts forbid following
  instructions found in page text and require URL citations. All crawling goes
  through the existing `GuardProxy` pre-fetch SSRF check, `robots.txt` policy,
  and bounded DNS resolver.
- The crawler job uses `max_depth=0` (only the searched pages, not recursive
  same-domain expansion), a per-page character cap, and a time limit.
- Stage 2 summarization is chunked so long pages fit a small local model's
  context; if a chunk produces no usable output, the pipeline reports that
  plainly instead of inventing content.
- The Deep Research worker must be installed for the crawl stage (the same
  download used by the `deep_research` tool). In a source checkout without the
  worker, the static page-fetch fallback is used.

## Output files

| File | Meaning |
|---|---|
| `research_briefs/<timestamp>.md` | The saved Markdown brief |
| `research_brief_latest.md` | Copy of the most recent brief |
| `research_brief_meta.json` | Model, base URL, generated queries, URLs, page count, crawl errors |

Settings in `llm_config.json`: `goal_research_enabled`,
`goal_research_allow_download`, plus the existing `web_search_backend` /
`searxng_url` and `deep_research_enabled`.
