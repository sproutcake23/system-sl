"""Confined read/write/edit access to the knowledge folder for the chat LLM.

The chatbot may touch exactly one folder (``default_knowledge_dir()``) and
only plain-text notes (``.md`` / ``.txt``). Every path is resolved and must
stay inside that folder — ``..`` segments, absolute paths elsewhere, and
symlinks pointing out are all rejected. Writes go through the pipeline's
atomic writer so a crashed/denied write never leaves a torn file.

Reads are safe to run directly. Writes/edits are *proposals*: the tools in
``chatbot/system.py`` emit them and the chat panel applies them only after
the Player presses Yes (see ``apply_knowledge_proposal``).
"""

from __future__ import annotations

from pathlib import Path

ALLOWED_SUFFIXES = {".md", ".txt"}
MAX_READ_CHARS = 60000
MAX_WRITE_CHARS = 200000
MAX_LISTED_FILES = 500


class KnowledgePathError(ValueError):
    """A requested path escapes the knowledge folder or is not allowed."""


def resolve_knowledge_path(rel: str, root: Path | None = None) -> Path:
    """Resolve ``rel`` inside the knowledge folder or raise.

    Returns the resolved absolute path. The file need not exist yet
    (writes create it), but its parent chain must resolve inside ``root``.
    """
    from system_sl.knowledge.pipeline import default_knowledge_dir

    base = (root or default_knowledge_dir()).expanduser()
    base.mkdir(parents=True, exist_ok=True)
    base_resolved = base.resolve()

    if not isinstance(rel, str) or not rel.strip():
        raise KnowledgePathError("path must be a non-empty string")
    candidate = Path(rel.strip()).expanduser()
    if candidate.suffix.lower() not in ALLOWED_SUFFIXES:
        raise KnowledgePathError(
            f"only {sorted(ALLOWED_SUFFIXES)} files are allowed in the knowledge folder"
        )
    if any(part.startswith(".") for part in candidate.parts if part not in (".", "..")):
        raise KnowledgePathError("hidden files are not accessible")
    joined = candidate if candidate.is_absolute() else base_resolved / candidate
    resolved = joined.resolve()
    if resolved != base_resolved and base_resolved not in resolved.parents:
        raise KnowledgePathError("path escapes the knowledge folder")
    return resolved


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root.resolve()).as_posix()


def list_knowledge_files(subdir: str = "", root: Path | None = None) -> list[dict]:
    """List note files under ``subdir`` (relative paths, sizes, mtimes)."""
    from system_sl.knowledge.pipeline import default_knowledge_dir

    base = (root or default_knowledge_dir()).expanduser()
    if subdir:
        # A directory may be named without a suffix; resolve by hand so the
        # suffix check for files does not reject plain folder names.
        base_resolved = base.resolve()
        joined = (base_resolved / subdir).resolve() if not Path(subdir).is_absolute() else Path(subdir).resolve()
        if joined != base_resolved and base_resolved not in joined.parents:
            raise KnowledgePathError("path escapes the knowledge folder")
        start = joined
    else:
        start = base
    if not start.is_dir():
        return []
    entries: list[dict] = []
    for path in sorted(start.rglob("*")):
        if len(entries) >= MAX_LISTED_FILES:
            break
        if path.is_dir() or any(part.startswith(".") for part in path.relative_to(base.resolve()).parts):
            continue
        if path.suffix.lower() not in ALLOWED_SUFFIXES:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append(
            {
                "path": _relative(path, base),
                "size": stat.st_size,
                "modified": stat.st_mtime,
            }
        )
    return entries


def _base(root: Path | None) -> Path:
    from system_sl.knowledge.pipeline import default_knowledge_dir

    return (root or default_knowledge_dir()).expanduser().resolve()


def read_knowledge_file(rel: str, root: Path | None = None) -> dict:
    """Read one note file. Returns text plus truncation metadata."""
    path = resolve_knowledge_path(rel, root)
    if not path.is_file():
        raise KnowledgePathError(f"no such file in the knowledge folder: {rel}")
    text = path.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > MAX_READ_CHARS
    return {
        "path": _relative(path, _base(root)),
        "content": text[:MAX_READ_CHARS],
        "truncated": truncated,
        "size": path.stat().st_size,
    }


def _validate_write_content(content: str) -> str:
    if not isinstance(content, str):
        raise KnowledgePathError("content must be a string")
    if len(content) > MAX_WRITE_CHARS:
        raise KnowledgePathError(f"content exceeds {MAX_WRITE_CHARS} characters")
    return content


def apply_knowledge_write(rel: str, content: str, root: Path | None = None) -> Path:
    """Write ``content`` to ``rel`` atomically (creating parent folders)."""
    from system_sl.knowledge.pipeline import _atomic_write

    _validate_write_content(content)
    path = resolve_knowledge_path(rel, root)
    _atomic_write(path, content)
    return path


def apply_knowledge_edit(
    rel: str, old_text: str, new_text: str, root: Path | None = None
) -> Path:
    """Replace the single occurrence of ``old_text`` in ``rel``."""
    _validate_write_content(new_text)
    if not isinstance(old_text, str) or not old_text:
        raise KnowledgePathError("old_text must be a non-empty string")
    path = resolve_knowledge_path(rel, root)
    if not path.is_file():
        raise KnowledgePathError(f"no such file in the knowledge folder: {rel}")
    current = path.read_text(encoding="utf-8", errors="replace")
    occurrences = current.count(old_text)
    if occurrences != 1:
        raise KnowledgePathError(
            f"old_text occurs {occurrences} times in {rel}; exactly one match is required"
        )
    from system_sl.knowledge.pipeline import _atomic_write

    _atomic_write(path, current.replace(old_text, new_text, 1))
    return path


def validate_write_proposal(rel: str, content: str, root: Path | None = None) -> str:
    """Check a write would be allowed right now; return the relative path."""
    _validate_write_content(content)
    path = resolve_knowledge_path(rel, root)
    return _relative(path, _base(root))


def validate_edit_proposal(
    rel: str, old_text: str, root: Path | None = None
) -> str:
    """Check an edit target exists with exactly one match; return rel path."""
    path = resolve_knowledge_path(rel, root)
    if not path.is_file():
        raise KnowledgePathError(f"no such file in the knowledge folder: {rel}")
    if not isinstance(old_text, str) or not old_text:
        raise KnowledgePathError("old_text must be a non-empty string")
    current = path.read_text(encoding="utf-8", errors="replace")
    occurrences = current.count(old_text)
    if occurrences != 1:
        raise KnowledgePathError(
            f"old_text occurs {occurrences} times in {rel}; exactly one match is required"
        )
    return _relative(path, _base(root))


def apply_knowledge_proposal(proposal: dict, root: Path | None = None) -> str:
    """Apply a confirmed write/edit proposal. Returns a human summary."""
    action = proposal.get("action")
    rel = str(proposal.get("path") or "")
    if action == "write":
        path = apply_knowledge_write(rel, str(proposal.get("content") or ""), root=root)
    elif action == "edit":
        path = apply_knowledge_edit(
            rel,
            str(proposal.get("old_text") or ""),
            str(proposal.get("new_text") or ""),
            root=root,
        )
    else:
        raise KnowledgePathError(f"unknown knowledge action: {action!r}")
    return f"{action} {path.name}"
