"""Legal notices must be present and shipped in every distribution artifact."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOUNDS_DIR = ROOT / "src" / "system_sl" / "assets" / "sounds"
NOTICE_FILES = (
    "LICENSE",
    "NOTICE",
    "TRADEMARK.md",
    "THIRD_PARTY_NOTICES.md",
    "src/system_sl/assets/sounds/CREDITS.md",
)
NOTICE_NAMES = tuple(Path(relative).name for relative in NOTICE_FILES)


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _section(text: str, start: str, end: str) -> str:
    begin = text.index(start) + len(start)
    stop = text.find(end, begin)
    return text[begin : stop if stop != -1 else len(text)]


def _workflow_steps(workflow: str, name: str) -> list[str]:
    pattern = re.compile(rf"^      - name: {re.escape(name)}\s*$", re.MULTILINE)
    steps = []
    for match in pattern.finditer(workflow):
        start = match.end()
        nxt = re.search(r"^      - name:", workflow[start:], re.MULTILINE)
        steps.append(workflow[start : start + nxt.start()] if nxt else workflow[start:])
    return steps


def test_notice_files_are_present():
    for relative in NOTICE_FILES:
        path = ROOT / relative
        assert path.is_file(), f"missing legal notice: {relative}"
        assert len(path.read_text(encoding="utf-8").strip()) > 20


def test_manifest_in_includes_notices_and_asset_docs():
    manifest = _read("MANIFEST.in")
    for name in ("NOTICE", "TRADEMARK.md", "THIRD_PARTY_NOTICES.md"):
        assert f"include {name}" in manifest
    assert re.search(r"recursive-include\s+src/system_sl/assets\s+[^\n]*\*\.md", manifest)


def test_pyinstaller_spec_puts_notices_in_licenses_directory():
    spec = _read("packaging/system-sl.spec")
    for relative in NOTICE_FILES:
        pattern = (
            r"\(\s*str\(ROOT\s*/\s*[\"']"
            + re.escape(relative)
            + r"[\"']\s*\)\s*,\s*[\"']licenses[\"']\s*\)"
        )
        assert re.search(pattern, spec), f"spec is missing a licenses/ entry for {relative}"
    # ActivityWatch's NOTICE.md stays in its own subdirectory.
    assert '"activitywatch/licenses"' in spec


def test_appimage_builder_copies_notices(tmp_path):
    builder = ROOT / "packaging" / "appimage" / "build-appimage.py"
    module_spec = importlib.util.spec_from_file_location("build_appimage", builder)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    assert "bundle_legal_notices(project_root, appdir)" in builder.read_text(encoding="utf-8")

    appdir = tmp_path / "system-sl.AppDir"
    module.bundle_legal_notices(ROOT, appdir)
    licenses = appdir / "usr" / "share" / "licenses" / "system-sl"
    for relative in NOTICE_FILES:
        copied = licenses / Path(relative).name
        assert copied.is_file()
        assert copied.read_bytes() == (ROOT / relative).read_bytes()


def test_nsis_installs_and_removes_notices():
    nsis = _read("packaging/windows/system-sl.nsi")
    main = _section(nsis, 'Section "Main Program" SecMain', "SectionEnd")
    uninstall = _section(nsis, 'Section "Uninstall"', "SectionEnd")
    assert 'SetOutPath "$INSTDIR\\licenses"' in main
    for name in NOTICE_NAMES:
        assert re.search(rf'^\s*File\s+"[^"]*{re.escape(name)}"\s*$', main, re.MULTILINE)
        assert f'Delete "$INSTDIR\\licenses\\{name}"' in uninstall
    assert 'RMDir "$INSTDIR\\licenses"' in uninstall


def test_release_workflow_prepares_nsis_notice_assets():
    workflow = _read(".github/workflows/release.yml")
    steps = _workflow_steps(workflow, "Prepare NSIS assets")
    assert len(steps) == 1
    assert re.search(
        r"Copy-Item\s+-Path\s+[^\n]*NOTICE[^\n]*TRADEMARK\.md[^\n]*THIRD_PARTY_NOTICES\.md",
        steps[0],
    )


def test_release_workflow_carchive_checks_require_notices():
    workflow = _read(".github/workflows/release.yml")
    checker_steps = _workflow_steps(
        workflow, "Check libraries, OCR tools, wallust, OAuth client and the model are bundled"
    ) + _workflow_steps(workflow, "Check ActivityWatch manifest is bundled")
    carchive_steps = [step for step in checker_steps if "CArchiveReader" in step]
    assert len(carchive_steps) == 3  # two Linux checks and one Windows check
    for step in carchive_steps:
        required = _section(step, "required = [", "]")
        for name in NOTICE_NAMES:
            assert f'"{name}"' in required


def test_release_workflow_appimage_extract_check_verifies_licenses():
    workflow = _read(".github/workflows/release.yml")
    extract_steps = [
        step
        for step in _workflow_steps(workflow, "Check ActivityWatch manifest is bundled")
        if "--appimage-extract" in step
    ]
    assert len(extract_steps) == 1
    step = extract_steps[0]
    assert "usr/share/licenses/system-sl/" in step
    loop = next(line for line in step.splitlines() if "for notice in" in line)
    tokens = loop.split("for notice in", 1)[1].split(";", 1)[0].split()
    assert set(tokens) == set(NOTICE_NAMES)


def test_credits_lists_all_bundled_sounds_with_pixabay_urls():
    credits = _read("src/system_sl/assets/sounds/CREDITS.md")
    listed: dict[str, str] = {}
    for line in credits.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        filename = cells[0].strip("`")
        if Path(filename).suffix.lower() not in {".mp3", ".wav"}:
            continue
        assert "https://pixabay.com/sound-effects/" in cells[-1], filename
        listed[filename] = cells[-1]

    bundled = {
        path.name
        for path in SOUNDS_DIR.iterdir()
        if path.suffix.lower() in {".mp3", ".wav"}
    }
    assert len(bundled) == 4
    assert set(listed) == bundled
