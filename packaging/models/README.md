# On-demand local LLM weights (B2 / Goal Research)

No LLM weights are bundled in the main app, the AppImage, or the installer.
The Goal Research pipeline downloads the pinned GGUF directly from Hugging Face
only when the user opts in, verifies its SHA-256, and stores it under
`~/.local/share/system-sl/models/` (`$XDG_DATA_HOME/system-sl/models` on Linux,
`%LOCALAPPDATA%\system-sl\models` on Windows).

`manifest.json` pins the Hugging Face repo, revision, filename, byte size,
SHA-256, download URL, and license. The installer fails closed on a missing,
non-HTTPS, or placeholder checksum, and rejects a downloaded file whose
SHA-256 does not match the pin. A verified copy already present in the user's
LM Studio models directory or Hugging Face hub cache is adopted instead of
downloading ~1.85 GB again.

## Why it is downloaded instead of bundled

The pinned default model is `LiquidAI/LFM3-1.7B-GGUF` (`LFM3-1.7B-Q8_0.gguf`,
1,846,238,496 bytes ≈ 1.72 GiB), licensed under the **LFM Open License v1.0**.
That license limits commercial use to organisations below $10M annual revenue
and is not GPL-compatible for redistribution, so the app must not ship the
weights. Bundling would also add ~1.85 GB to every AppImage and tarball.

Users who prefer an Apache-2.0 model can configure any local OpenAI-compatible
endpoint (Ollama, LM Studio, vLLM, `llama-server` with Qwen3.5-4B, etc.) in
Settings → LLM; the pipeline uses the configured provider when its `base_url`
is local and never sends goals or tasks to a remote endpoint.

## Runtime

A GGUF alone is not an inference server. When no local endpoint is reachable,
the app looks for `llama-server` on `PATH` (or `SYSTEM_SL_LLAMA_SERVER`) and,
if found, starts it as a child process against the verified GGUF with
`--reasoning off` on `127.0.0.1` with a throwaway port. The child is stopped
when the pipeline finishes or is cancelled. If `llama-server` is absent, the
pipeline reports that a local endpoint or `llama-server` is required — it does
not fall back to a cloud provider.
