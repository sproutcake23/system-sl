# PyInstaller build for every platform: release.yml and build-sl both use this.
#
#   pyinstaller packaging/system-sl.spec --noconfirm --clean
#
# Set SYSTEM_SL_ONEDIR=1 for a folder instead of one self-unpacking file. The
# AppImage uses that, because it is already a single file and is not unpacked.

import glob
import os
import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent
IS_WINDOWS = os.name == "nt"


def exe_icon_kwargs():
    """Embed the Windows application icon when building on Windows."""
    ico = ROOT / "packaging" / "windows" / "system-sl.ico"
    return {"icon": str(ico)} if IS_WINDOWS and ico.is_file() else {}

# Parts of Qt the app never uses. Leave Qt6Quick and Qt6Qml in: the app has no
# QML, but the FFmpeg media plugin links them, and sounds fail without them.
UNUSED_FILES = re.compile(
    r"""(^|/)(lib)?qt6(pdf|datavisualization|virtualkeyboard)[^/]*$
    | (^|/)qt(datavisualization|opengl|openglwidgets)\.
    | /plugins/platforminputcontexts/[^/]*virtualkeyboard
    | /plugins/imageformats/[^/]*qpdf
    | (^|/)pyside6/(qt/)?(qml|translations)/
    """,
    re.IGNORECASE | re.VERBOSE,
)

# The app only calls the Google Tasks API, whose description is this one file.
GOOGLE_DOCUMENTS = "googleapiclient/discovery_cache/documents/"
GOOGLE_DOCUMENT_KEPT = GOOGLE_DOCUMENTS + "tasks.v1.json"


def tessdata_dir():
    """Arch uses /usr/share/tessdata; Debian keeps it under tesseract-ocr/<major>."""
    candidates = ["/usr/share/tessdata", *sorted(glob.glob("/usr/share/tesseract-ocr/*/tessdata"))]
    return next((path for path in candidates if Path(path).is_dir()), None)


def is_unwanted(entry):
    name = entry[0].replace("\\", "/")
    if name.startswith(GOOGLE_DOCUMENTS):
        return name != GOOGLE_DOCUMENT_KEPT
    return bool(UNUSED_FILES.search(name))


def windows_ocr_files():
    """Return the folders release.yml collected, as files to bundle untouched.

    These must not go through Analysis. It scans any DLL it is given and copies
    the dependencies to the top level, which duplicated about 57 MiB of them.
    """
    bundle = ROOT / "ocr-bundle"
    if not bundle.is_dir():
        print("[build] WARNING: no ocr-bundle folder; OCR will not work", file=sys.stderr)
        return []
    return [
        (str(Path("ocr") / path.relative_to(bundle)), str(path), "DATA")
        for path in sorted(bundle.rglob("*"))
        if path.is_file()
    ]


datas = [(str(ROOT / "src/system_sl/assets"), "assets")]
# Legal notices get their own directory in the bundle so NOTICE cannot
# collide with ActivityWatch's NOTICE.md (both are checked in release.yml).
datas += [
    (str(ROOT / "LICENSE"), "licenses"),
    (str(ROOT / "NOTICE"), "licenses"),
    (str(ROOT / "TRADEMARK.md"), "licenses"),
    (str(ROOT / "THIRD_PARTY_NOTICES.md"), "licenses"),
    (str(ROOT / "src/system_sl/assets/sounds/CREDITS.md"), "licenses"),
]
# Deep Research (B2): only the worker manifest ships in the app. The
# worker binary itself is downloaded on first use (see
# services/research_installer.py), like the ActivityWatch pair.
datas.append((str(ROOT / "packaging/research/manifest.json"), "research"))
datas.append((str(ROOT / "packaging/research/browser_manifest.json"), "research"))
# SearXNG templates for the optional managed local search backend. The stack
# itself is pulled/downloaded on demand (see services/searxng.py).
datas.append((str(ROOT / "packaging/searxng"), "searxng"))
# Pinned wallust download metadata, used only if the bundled binary is absent.
datas.append((str(ROOT / "packaging/wallust/manifest.json"), "wallust"))
binaries = []
hiddenimports = ["pytesseract", "pdf2image", "pdf2image.pdf2image"]
# system_sl.utils and system_sl.core load their exports lazily through
# importlib, which PyInstaller's import scanner cannot follow. Bundle every
# system_sl module so those lookups don't fail only in the frozen app.
hiddenimports += collect_submodules("system_sl")
hiddenimports += collect_submodules("goal_engine")
hiddenimports += collect_submodules("priority_engine")


def wallust_binary():
    """Return a pinned wallust binary downloaded by release.yml, if present."""
    override = os.environ.get("SYSTEM_SL_WALLUST_BUILD")
    candidates = []
    if override:
        candidates.append(Path(override))
    candidates.append(
        ROOT / "vendor" / "wallust" / ("wallust.exe" if IS_WINDOWS else "wallust")
    )
    return next((path for path in candidates if path.is_file()), None)


wallust = wallust_binary()
if wallust is None:
    print(
        "[build] WARNING: no vendor/wallust binary; Dynamic theme will need "
        "wallust on PATH at runtime",
        file=sys.stderr,
    )
elif IS_WINDOWS:
    # Copy the Rust executable untouched; it has no side-by-side DLLs to scan.
    # Share the "wallust" directory with the pinned manifest below: putting the
    # Linux binary at "." would collide with that directory in the bundle.
    datas.append((str(wallust), "wallust"))
else:
    binaries.append((str(wallust), "wallust"))

# Persona vectors use all-MiniLM-L6-v2 via ONNX Runtime. spaCy is no
# longer a dependency; exclude it so a build machine that happens to have it
# cannot add ~100 MB of dead weight to the bundle.
# The Deep Research crawler (B2) is a separate downloadable worker
# binary, never part of this bundle: keep its stack out even though
# research.worker imports it lazily. Only the manifest ships here.
EXCLUDED_PACKAGES = [
    "spacy",
    "spacy_legacy",
    "thinc",
    "en_core_web_md",
    "crawl4ai",
    "playwright",
    "spider_rs",
    "patchright",
    "litellm",
    "unclecode-litellm",
]

# ddgs and its native primp HTTP backend power web search. primp ships an
# abi3 .so that PyInstaller's import scanner cannot discover on its own.
for package in ("certifi", "pillow_heif", "ddgs", "primp"):
    package_datas, package_binaries, package_imports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_imports

# The embedding stack needs its compiled libraries (onnxruntime,
# tokenizers) and package data (tokenizer configs). collect_all also adds the
# submodules that the static import scanner cannot follow. Failure is a warning
# rather than a build error: a source checkout without the optional model still
# produces a working app, it just fetches the model on first run.
try:
    # scipy's vendored array_api_compat imports each backend with
    # __import__(__package__ + ".fft"), which the static scanner cannot see.
    hiddenimports += collect_submodules("scipy._external.array_api_compat")
except Exception as exc:  # pragma: no cover - build-time only
    print(f"[build] WARNING: could not collect array_api_compat: {exc}", file=sys.stderr)

for package in (
    "onnxruntime",
    "tokenizers",
    "huggingface_hub",
):
    try:
        package_datas, package_binaries, package_imports = collect_all(package)
    except Exception as exc:  # pragma: no cover - build-time only
        print(f"[build] WARNING: could not collect {package}: {exc}", file=sys.stderr)
        continue
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_imports

# The embedding model is NOT bundled (it was ~90 MB of every artifact).
# vector_converter pins the HuggingFace revision + per-file SHA-256 hashes
# and resolves the files from the local hub cache, downloading once on
# first use. Nothing to add here.

# pillow-heif loads libheif from a sibling directory rather than importing it,
# so PyInstaller's scanner does not find it. Copy it in explicitly or HEIC
# wallpapers fail to decode in the frozen build.
try:
    import pillow_heif as _pillow_heif

    _heif_libs = Path(_pillow_heif.__file__).parent.parent / "pillow_heif.libs"
    if _heif_libs.is_dir():
        for lib in sorted(_heif_libs.iterdir()):
            binaries.append((str(lib), "pillow_heif.libs"))
except Exception as exc:  # pragma: no cover - build-time only
    print(f"[build] WARNING: could not bundle libheif: {exc}", file=sys.stderr)

if not IS_WINDOWS:
    # On Linux, Analysis should scan these: it collects the libraries they need.
    binaries += [(f"/usr/bin/{tool}", ".") for tool in ("tesseract", "pdftoppm", "pdfinfo")]
    tessdata = tessdata_dir()
    if tessdata is None:
        print("[build] WARNING: tessdata not found; OCR will not work", file=sys.stderr)
    else:
        datas.append((tessdata, "tessdata"))

# ActivityWatch binaries are no longer bundled: the app downloads the pinned
# components on demand (services/aw_installer.py) and verifies them against
# this manifest. Only the manifest and the licenses ship on both platforms;
# the GNOME extension is Linux-only.
aw_root = ROOT / "packaging" / "activitywatch"
manifest = aw_root / "manifest.json"
if manifest.is_file():
    datas.append((str(manifest), "activitywatch"))
licenses = aw_root / "licenses"
if licenses.is_dir():
    datas.append((str(licenses), "activitywatch/licenses"))
if not IS_WINDOWS:
    extension = (
        aw_root
        / "gnome-shell-extensions"
        / "focused-window-dbus@flexagoon.com"
    )
    if (extension / "metadata.json").is_file():
        datas.append(
            (
                str(extension),
                "activitywatch/gnome-shell-extensions/focused-window-dbus@flexagoon.com",
            )
        )

a = Analysis(
    [str(ROOT / "src/system_sl/frontend/gui/entry.py")],
    pathex=[str(ROOT / "src"), str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=EXCLUDED_PACKAGES,
)

# There is no separate notifier binary. The --bg mode used to be built as
# its own executable, but nothing ever shipped or launched it: the autostart
# entry runs the main binary with --bg. Now that entry.py dispatches --bg
# before the GUI stack is imported, that path costs no more than the notifier
# did, so a second copy of a ~280 MB bundle is pure build time.

a.binaries = [entry for entry in a.binaries if not is_unwanted(entry)]
a.datas = [entry for entry in a.datas if not is_unwanted(entry)]
if IS_WINDOWS:
    a.datas += windows_ocr_files()

pyz = PYZ(a.pure)

if os.environ.get("SYSTEM_SL_ONEDIR") == "1":
    exe = EXE(
        pyz,
        a.scripts,
        exclude_binaries=True,
        name="system-sl",
        console=False,
        upx=False,
        **exe_icon_kwargs(),
    )
    coll = COLLECT(exe, a.binaries, a.datas, name="system-sl", upx=False)
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        name="system-sl",
        console=False,
        upx=False,
        **exe_icon_kwargs(),
    )
