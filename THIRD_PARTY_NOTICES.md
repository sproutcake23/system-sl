# Third-party notices

Arise (System-SL) is distributed under GPL-3.0-or-later; see [LICENSE](LICENSE)
and [NOTICE](NOTICE). Third-party components bundled with, or downloaded by,
the application remain under their respective upstream licenses, which are
listed or linked below.

## Python dependencies

The table below lists the Python distributions installed in the development
`.venv` (runtime, build, and test dependencies), excluding `system-sl` itself.
Each license value was taken directly from the distribution's
`*.dist-info/METADATA`, preferring `License-Expression`, then `License`, then
`Classifier: License ::` entries; values are normalized to a single line. For
`tiktoken`, the `License` field contains the full MIT license text, so only its
first line is quoted here. Versions reflect the `.venv` used to generate this
table and may differ in other installations or release artifacts.

| Package | Version | License (from METADATA) |
|---|---|---|
| `aiosqlite` | 0.22.1 | OSI Approved :: MIT License |
| `altgraph` | 0.17.5 | MIT |
| `annotated-types` | 0.8.0 | MIT |
| `anyio` | 4.15.1 | MIT |
| `certifi` | 2026.7.22 | MPL-2.0 |
| `cffi` | 2.1.1 | MIT-0 |
| `charset-normalizer` | 3.5.1 | MIT |
| `click` | 8.5.0 | BSD-3-Clause |
| `cryptography` | 50.0.1 | Apache-2.0 OR BSD-3-Clause |
| `ddgs` | 9.16.1 | MIT |
| `defusedxml` | 0.7.1 | PSFL |
| `distro` | 1.9.0 | Apache License, Version 2.0 |
| `filelock` | 4.3.2 | MIT |
| `filetype` | 1.2.0 | MIT |
| `flatbuffers` | 25.12.19 | Apache 2.0 |
| `fsspec` | 2026.9.0 | BSD-3-Clause |
| `google-api-core` | 2.36.0 | Apache 2.0 |
| `google-api-python-client` | 2.200.0 | Apache 2.0 |
| `google-auth` | 2.58.0 | Apache 2.0 |
| `google-auth-httplib2` | 0.4.2 | Apache 2.0 |
| `google-auth-oauthlib` | 1.4.1 | Apache 2.0 |
| `google-genai` | 2.23.0 | Apache-2.0 |
| `googleapis-common-protos` | 1.75.3 | Apache-2.0 |
| `h11` | 0.16.0 | MIT |
| `hf-xet` | 1.8.0 | Apache-2.0 |
| `httpcore` | 1.0.9 | BSD-3-Clause |
| `httpcore2` | 2.12.0 | BSD-3-Clause |
| `httplib2` | 0.32.0 | MIT |
| `httpx` | 0.28.1 | BSD-3-Clause |
| `httpx2` | 2.12.0 | BSD-3-Clause |
| `huggingface_hub` | 2.5.0 | Apache-2.0 |
| `idna` | 3.19 | BSD-3-Clause |
| `imagecodecs` | 2025.11.11 | BSD-3-Clause |
| `iniconfig` | 2.3.1 | MIT |
| `jaraco.classes` | 3.4.0 | OSI Approved :: MIT License |
| `jaraco.context` | 6.1.2 | MIT |
| `jaraco.functools` | 4.6.0 | MIT |
| `jeepney` | 0.9.0 | MIT |
| `jiter` | 0.17.0 | MIT |
| `jsonpatch` | 1.33 | Modified BSD License |
| `jsonpointer` | 3.1.1 | Modified BSD License |
| `keyring` | 25.7.0 | MIT |
| `langchain` | 1.4.0 | MIT |
| `langchain-core` | 1.7.0 | MIT |
| `langchain-google-genai` | 4.4.0 | MIT |
| `langchain-openai` | 1.7.2 | MIT |
| `langchain-protocol` | 0.0.20 | MIT |
| `langgraph` | 1.2.11 | MIT |
| `langgraph-checkpoint` | 4.3.1 | MIT |
| `langgraph-checkpoint-sqlite` | 3.1.3 | MIT |
| `langgraph-prebuilt` | 1.1.0 | MIT |
| `langgraph-sdk` | 0.4.4 | MIT |
| `langsmith` | 0.14.12 | MIT |
| `lxml` | 6.2.1 | BSD-3-Clause |
| `markdown-it-py` | 4.2.0 | OSI Approved :: MIT License |
| `mdurl` | 0.1.2 | OSI Approved :: MIT License |
| `more-itertools` | 11.2.1 | MIT |
| `numpy` | 2.5.3 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| `oauthlib` | 3.3.1 | BSD-3-Clause |
| `onnxruntime` | 1.32.0 | MIT License |
| `openai` | 3.13.0 | Apache-2.0 |
| `opentelemetry-api` | 1.44.0 | Apache-2.0 |
| `orjson` | 3.12.0 | MPL-2.0 AND (Apache-2.0 OR MIT) |
| `ormsgpack` | 1.12.2 | Apache-2.0 OR MIT |
| `packaging` | 26.2 | Apache-2.0 OR BSD-2-Clause |
| `pdf2image` | 1.17.0 | MIT |
| `pillow` | 12.3.0 | MIT-CMU |
| `pillow_heif` | 1.8.1 | BSD-3-Clause |
| `pluggy` | 1.7.0 | MIT |
| `primp` | 2.0.2 | MIT License |
| `prompt_toolkit` | 3.0.53 | OSI Approved :: BSD License |
| `proto-plus` | 1.28.4 | Apache 2.0 |
| `protobuf` | 7.36.1 | 3-Clause BSD License |
| `pyasn1` | 0.6.4 | BSD-2-Clause |
| `pyasn1_modules` | 0.4.2 | BSD |
| `pycparser` | 3.0 | BSD-3-Clause |
| `pydantic` | 2.13.5 | MIT |
| `pydantic_core` | 2.46.5 | MIT |
| `Pygments` | 2.21.0 | BSD-2-Clause |
| `pyinstaller` | 6.20.0 | GPLv2-or-later with a special exception which allows to use PyInstaller to build and distribute non-free programs (including commercial ones) |
| `pyinstaller-hooks-contrib` | 2026.5 | OSI Approved :: Apache Software License; OSI Approved :: GNU General Public License v2 (GPLv2) |
| `pyparsing` | 3.3.2 | MIT |
| `pypdf` | 6.21.4 | BSD-3-Clause |
| `PySide6` | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `PySide6_Addons` | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `PySide6_Essentials` | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `pytesseract` | 0.3.13 | Apache License 2.0 |
| `pytest` | 9.2.0 | MIT |
| `python-dotenv` | 1.2.3 | BSD-3-Clause |
| `PyYAML` | 6.0.3 | MIT |
| `QtAwesome` | 1.4.2 | MIT |
| `QtPy` | 2.4.3 | MIT |
| `questionary` | 2.1.1 | MIT |
| `regex` | 2026.9.29 | Apache-2.0 AND CNRI-Python |
| `requests` | 2.34.2 | Apache-2.0 |
| `requests-oauthlib` | 2.0.0 | ISC |
| `requests-toolbelt` | 1.0.0 | Apache 2.0 |
| `rich` | 15.0.0 | MIT |
| `SecretStorage` | 3.5.0 | BSD-3-Clause |
| `setuptools` | 82.0.1 | MIT |
| `shiboken6` | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `sniffio` | 1.3.1 | MIT OR Apache-2.0 |
| `sqlite-vec` | 0.1.9 | MIT License, Apache License, Version 2.0 |
| `tenacity` | 9.1.4 | Apache 2.0 |
| `tiktoken` | 0.14.0 | MIT License (full text in METADATA) |
| `tokenizers` | 0.23.3 | OSI Approved :: Apache Software License |
| `tqdm` | 4.70.1 | MPL-2.0 AND MIT |
| `truststore` | 0.10.4 | MIT |
| `typing-inspection` | 0.4.4 | MIT |
| `typing_extensions` | 4.16.0 | PSF-2.0 |
| `uritemplate` | 4.2.0 | BSD 3-Clause OR Apache-2.0 |
| `urllib3` | 2.7.0 | MIT |
| `uuid_utils` | 0.17.1 | BSD-3-Clause |
| `wcwidth` | 0.9.5 | OSI Approved :: MIT License |
| `websockets` | 16.1.1 | BSD-3-Clause |
| `xxhash` | 3.8.2 | BSD-2-Clause |
| `zstandard` | 0.25.0 | BSD-3-Clause |

## Bundled notification sounds

The four bundled notification sound files come from Pixabay under the
[Pixabay Content License](https://pixabay.com/service/license-summary/):
free for commercial and non-commercial use, no attribution required, and not
to be sold or redistributed as standalone sound files.

| File | Title | Author |
|---|---|---|
| `default.mp3` | New Notification - 3 | DRAGON-STUDIO |
| `dragon-studio-new-notification-3-398649.mp3` | New Notification - 3 | DRAGON-STUDIO |
| `dragon-studio-notification-ping-372479.mp3` | Notification Ping | DRAGON-STUDIO |
| `universfield-new-notification-040-493469.mp3` | New Notification 040 | Universfield |

`default.mp3` is a copy of the DRAGON-STUDIO "New Notification - 3" clip used as
the fallback notification cue. Full source URLs and details are in
[src/system_sl/assets/sounds/CREDITS.md](src/system_sl/assets/sounds/CREDITS.md).
The sound files are not under the GPL.

## Externally downloaded components

These components are not bundled in the application packages; they are
downloaded on demand and checksum-verified before use, and remain under their
upstream licenses:

- **ActivityWatch components** (managed server, watchers, and GNOME extension):
  see [packaging/activitywatch/licenses/NOTICE.md](packaging/activitywatch/licenses/NOTICE.md)
  for upstream projects, versions, commits, and licenses (MPL-2.0 and MIT),
  and notes on the PyInstaller watcher runtime dependencies.
- **`all-MiniLM-L6-v2` ONNX embedding model** (used for persona and goal
  vectors): fetched from Hugging Face `sentence-transformers/all-MiniLM-L6-v2`
  at revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`, pinned by per-file
  SHA-256 in `src/system_sl/core/vector_converter.py`. The model card for that
  revision states `license: apache-2.0`. `packaging/models/manifest.json`
  separately records licenses for the optional on-demand GGUF chat models; it
  does not cover the MiniLM embedding model.
- **Optional GGUF chat models** (Qwen3 0.6B, LFM3 1.7B): downloaded on demand
  when selected; their licenses and source URLs are recorded in
  [packaging/models/manifest.json](packaging/models/manifest.json) (Apache-2.0
  and LFM Open License v1.0 respectively).

## Bundled OCR tools

Release builds bundle the native OCR command-line tools `tesseract`,
`pdftoppm`, and `pdfinfo` (from Tesseract and Poppler), taken from the build
environment as described in `packaging/system-sl.spec`. The Python wrappers
`pytesseract` and `pdf2image` are listed in the dependency table above. The
bundled native tools and their data files remain under their own upstream
licenses; no separate license texts for those system packages are shipped in
this repository.
