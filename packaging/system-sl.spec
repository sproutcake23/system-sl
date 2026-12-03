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

from PyInstaller.utils.hooks import collect_all, collect_data_files

ROOT = Path(SPECPATH).parent
IS_WINDOWS = os.name == "nt"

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
binaries = []
hiddenimports = ["pytesseract", "pdf2image", "pdf2image.pdf2image"]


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
    datas.append((str(wallust), "."))
else:
    binaries.append((str(wallust), "."))

datas += collect_data_files("spellchecker")
for package in ("en_core_web_md", "certifi", "pillow_heif"):
    package_datas, package_binaries, package_imports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_imports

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

# The AppImage puts the ActivityWatch binaries in AppDir/usr/bin itself (and
# does not need a second copy inside the PyInstaller folder). Every other
# Linux artifact bundles them here, so a tar.xz/deb/rpm install has a working
# tracker instead of silently relying on whatever is on the host.
if not IS_WINDOWS and os.environ.get("SYSTEM_SL_APPIMAGE") != "1":
    import platform

    aw_arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(
        platform.machine().lower()
    )
    aw_root = ROOT / "packaging" / "activitywatch"
    if aw_arch is None:
        print(
            f"[build] WARNING: no ActivityWatch binary for {platform.machine()}; "
            "tracking will be disabled",
            file=sys.stderr,
        )
    else:
        for aw_name in ("aw-server-rust", "aw-awatcher"):
            aw_binary = aw_root / "bin" / aw_arch / aw_name
            if not aw_binary.is_file():
                print(
                    f"[build] WARNING: missing {aw_binary}; tracking will be disabled",
                    file=sys.stderr,
                )
                continue
            binaries.append((str(aw_binary), "activitywatch/bin"))
        manifest = aw_root / "bin" / "manifest.json"
        if manifest.is_file():
            datas.append((str(manifest), "activitywatch"))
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
        licenses = aw_root / "licenses"
        if licenses.is_dir():
            datas.append((str(licenses), "activitywatch/licenses"))

a = Analysis(
    [str(ROOT / "src/system_sl/frontend/gui/entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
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
    )
