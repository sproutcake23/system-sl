"""Saving and loading goals as JSON.

The file records which embedding model made the vectors. If the model changes
later, the old vectors are meaningless, so loading refuses instead of quietly
mixing two incompatible vector spaces.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable

from .models import Goal


class ModelMismatchError(RuntimeError):
    """Stored vectors were made by a different embedding model."""


def save_goals(path: str | Path, goals: Iterable[Goal], model_name: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"model_name": model_name, "goals": [g.to_dict() for g in goals]}
    # Write to a temp file, then swap it in, so a crash cannot leave half a file.
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def load_goals(path: str | Path, expected_model: str) -> list[Goal]:
    p = Path(path)
    if not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    stored = data.get("model_name")
    if stored != expected_model:
        raise ModelMismatchError(
            f"goals were embedded with {stored!r} but the app uses "
            f"{expected_model!r}; re-embed the goals before loading."
        )
    return [Goal.from_dict(d) for d in data.get("goals", [])]
