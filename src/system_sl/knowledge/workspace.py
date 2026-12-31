"""Sandboxed read/write/edit access to the single knowledge folder.

Every operation resolves the requested path and verifies it stays inside the
knowledge root, so ``..``, absolute paths and symlinks cannot escape. Only
UTF-8 text files are supported, with size limits and atomic writes. The app's
chat LLM uses this module through a small set of LangChain tools.
"""

from __future__ import annotations

from pathlib import Path

from system_sl.knowledge.pipeline import _atomic_write, default_knowledge_dir

MAX_LIST_ENTRIES = 300
MAX_READ_BYTES = 200_000
MAX_WRITE_BYTES = 1_000_000


class WorkspaceError(Exception):
    """A file operation was refused or failed inside the knowledge folder."""


class KnowledgeWorkspace:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser() if root else default_knowledge_dir()

    def _resolved_root(self) -> Path:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            return self.root.resolve()
        except OSError as exc:
            raise WorkspaceError(f"cannot open knowledge folder: {exc}") from exc

    def _resolve(self, relative_path: str, *, allow_root: bool = False) -> tuple[Path, Path]:
        root = self._resolved_root()
        raw = str(relative_path or "").strip()
        if not raw:
            if allow_root:
                return root, root
            raise WorkspaceError("a file path inside the knowledge folder is required")
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkspaceError(f"invalid path: {exc}") from exc
        if resolved != root and root not in resolved.parents:
            raise WorkspaceError("path is outside the knowledge folder")
        rel = resolved.relative_to(root)
        parts = rel.parts
        if not parts:
            if allow_root:
                return resolved, rel
            raise WorkspaceError("a file path inside the knowledge folder is required")
        if parts[0] == ".state.json" or any(part.endswith(".lock") for part in parts):
            raise WorkspaceError("internal state files cannot be accessed")
        return resolved, rel

    def list_files(self, path: str = "") -> str:
        resolved, rel = self._resolve(path, allow_root=True)
        if not resolved.exists():
            return f"No such folder: {rel.as_posix() or '.'}"
        if not resolved.is_dir():
            raise WorkspaceError(f"not a folder: {rel.as_posix()}")
        entries: list[str] = []
        for item in sorted(resolved.rglob("*")):
            if not item.is_file():
                continue
            try:
                item_rel = item.relative_to(resolved)
            except ValueError:
                continue
            if any(part.startswith(".") for part in item_rel.parts):
                continue
            entries.append(item_rel.as_posix())
            if len(entries) >= MAX_LIST_ENTRIES:
                break
        if not entries:
            return "(no files)"
        return "\n".join(entries)

    def read(self, path: str) -> str:
        resolved, rel = self._resolve(path)
        if not resolved.is_file():
            raise WorkspaceError(f"file not found: {rel.as_posix()}")
        size = resolved.stat().st_size
        if size > MAX_READ_BYTES:
            raise WorkspaceError(
                f"file is too large to read ({size} bytes; limit {MAX_READ_BYTES})"
            )
        try:
            return resolved.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError(f"not a UTF-8 text file: {rel.as_posix()}") from exc
        except OSError as exc:
            raise WorkspaceError(f"could not read {rel.as_posix()}: {exc}") from exc

    def write(self, path: str, content: str) -> str:
        resolved, rel = self._resolve(path)
        if resolved.exists() and resolved.is_dir():
            raise WorkspaceError(f"cannot overwrite a folder: {rel.as_posix()}")
        data = str(content or "").encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise WorkspaceError(
                f"content is too large ({len(data)} bytes; limit {MAX_WRITE_BYTES})"
            )
        try:
            _atomic_write(resolved, data.decode("utf-8"))
        except OSError as exc:
            raise WorkspaceError(f"could not write {rel.as_posix()}: {exc}") from exc
        return f"Wrote {rel.as_posix()} ({len(data)} bytes)."

    def edit(self, path: str, old: str, new: str) -> str:
        if not old:
            raise WorkspaceError("old text must not be empty")
        resolved, rel = self._resolve(path)
        if not resolved.is_file():
            raise WorkspaceError(f"file not found: {rel.as_posix()}")
        if resolved.stat().st_size > MAX_READ_BYTES:
            raise WorkspaceError("file is too large to edit")
        try:
            text = resolved.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError(f"not a UTF-8 text file: {rel.as_posix()}") from exc
        occurrences = text.count(old)
        if occurrences == 0:
            raise WorkspaceError(f"old text was not found in {rel.as_posix()}")
        if occurrences > 1:
            raise WorkspaceError(
                f"old text appears {occurrences} times in {rel.as_posix()}; include more context"
            )
        updated = text.replace(old, new, 1)
        if len(updated.encode("utf-8")) > MAX_WRITE_BYTES:
            raise WorkspaceError("edited content is too large")
        try:
            _atomic_write(resolved, updated)
        except OSError as exc:
            raise WorkspaceError(f"could not edit {rel.as_posix()}: {exc}") from exc
        return f"Edited {rel.as_posix()}: replaced 1 occurrence."
