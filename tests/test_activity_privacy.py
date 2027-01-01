"""The activity data must never reach a model.

These tests are the boundary itself, not a comment describing it. If someone
adds an activity tool, copies the data into the prompt context, or lets the
chat attachment reader open the database, the build fails here.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from system_sl.utils import private_paths

ROOT = Path(__file__).resolve().parents[1] / "src" / "system_sl"
CHATBOT = ROOT / "chatbot"
INTEL = ROOT / "intel"
VECTORIZER = ROOT / "core" / "vector_converter.py"


def _import_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def _modules_that_must_stay_clean() -> list[Path]:
    files = [path for path in CHATBOT.glob("*.py")]
    files += [path for path in INTEL.glob("*.py")]
    files.append(VECTORIZER)
    return files


def test_model_facing_modules_never_import_the_activity_store():
    offenders = []
    for path in _modules_that_must_stay_clean():
        for name in _import_names(path):
            if "activity_store" in name:
                offenders.append(f"{path.relative_to(ROOT)} imports {name}")
    assert offenders == []


def test_no_activity_tool_is_registered():
    from system_sl.chatbot.system import SYSTEM_TOOLS

    for tool in SYSTEM_TOOLS:
        name = str(getattr(tool, "name", "") or "").lower()
        description = str(getattr(tool, "description", "") or "").lower()
        assert "activity" not in name
        assert "activitywatch" not in description
        assert "window title" not in description


def test_context_block_does_not_mention_activity():
    source = (CHATBOT / "dynamic_context.py").read_text(encoding="utf-8").lower()
    assert "activity" not in source

    source = (CHATBOT / "system.py").read_text(encoding="utf-8").lower()
    assert "activitywatch" not in source


def test_path_guard_matches_only_the_activity_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    base = private_paths.activitywatch_dir()
    base.mkdir(parents=True)

    assert private_paths.is_activity_path(base / "sqlite.db")
    assert private_paths.is_activity_path(base / "derived" / "activity.db")
    assert not private_paths.is_activity_path(tmp_path / "notes.txt")


def test_path_guard_resolves_symlinks(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    base = private_paths.activitywatch_dir()
    base.mkdir(parents=True)
    target = base / "sqlite.db"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "innocent.txt"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are unavailable on this filesystem")

    assert private_paths.is_activity_path(link)


def test_chat_extractor_refuses_activity_files(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    base = private_paths.activitywatch_dir()
    base.mkdir(parents=True)
    export = base / "export.txt"
    export.write_text("window titles", encoding="utf-8")

    from system_sl.chatbot.documents import ExtractionError, extract_document

    with pytest.raises(ExtractionError, match="private"):
        extract_document(export)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_hardening_repairs_world_readable_installs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    base = private_paths.activitywatch_dir()
    base.mkdir(parents=True)
    database = base / "sqlite.db"
    database.write_text("x", encoding="utf-8")
    os.chmod(base, 0o755)
    os.chmod(database, 0o644)

    private_paths.harden_permissions()

    assert (base.stat().st_mode & 0o777) == 0o700
    assert (database.stat().st_mode & 0o777) == 0o600


def test_windows_activity_dir_uses_localappdata(tmp_path, monkeypatch):
    monkeypatch.setattr(private_paths.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    base = private_paths.activitywatch_dir()
    assert base == tmp_path / "local" / "system-sl" / "activitywatch"
    assert private_paths.is_activity_path(base / "sqlite.db")
