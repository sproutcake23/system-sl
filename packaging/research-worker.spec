# PyInstaller build for the standalone Deep Research worker (B2 payload).
#
#   pyinstaller packaging/research-worker.spec --noconfirm --clean
#
# The output is a one-folder build in dist/system-sl-research-worker/,
# archived per platform by .github/workflows/research-worker.yml and
# published as a release asset. The main app downloads it on first Deep
# Research use (services/research_installer.py) — it is deliberately NOT
# part of the main binary/AppImage. No browser is bundled either: the
# worker drives a system Chrome/Edge/Chromium, or an optional verified
# Chrome Headless Shell download in the per-user data dir on first use.

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).parent
IS_WINDOWS = os.name == "nt"

WORKER_NAME = "system-sl-research-worker"

datas = []
binaries = []
hiddenimports = []
hiddenimports += collect_submodules("system_sl.research")

# The worker only needs the crawler stack. Keep the GUI/ML payloads of the
# main app out so this archive stays a fraction of the app bundle.
EXCLUDED_PACKAGES = [
    "PySide6",
    "PyQt6",
    "qtpy",
    "onnxruntime",
    "tokenizers",
    "huggingface_hub",
    "googleapiclient",
    "spacy",
    "spacy_legacy",
    "thinc",
    "en_core_web_md",
    "torch",
    "sentence_transformers",
    "transformers",
    "patchright",
    "crawl4ai",
    "playwright",
    "litellm",
    "unclecode-litellm",
    # intel.summaries lazy-imports the chatbot LLM factory; the worker
    # never uses summaries, so keep the whole LLM stack out of the bundle.
    "langchain",
    "langchain_core",
    "langchain_openai",
    "langchain_google_genai",
    "langgraph",
    "langsmith",
]

datas.append((str(ROOT / "packaging/research/browser_manifest.json"), "research"))

for package in ("spider_rs", "certifi"):
    try:
        package_datas, package_binaries, package_imports = collect_all(package)
    except Exception as exc:  # pragma: no cover - build-time only
        print(f"[research-worker] WARNING: could not collect {package}: {exc}", file=sys.stderr)
        continue
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_imports

a = Analysis(
    [str(ROOT / "src/system_sl/research/worker.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=EXCLUDED_PACKAGES,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=WORKER_NAME,
    console=True,
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name=WORKER_NAME,
)