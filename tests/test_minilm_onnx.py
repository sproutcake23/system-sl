"""ONNX MiniLM backend: parity with the torch embeddings it replaced.

The golden vectors were captured from sentence-transformers (torch)
before the migration. The ONNX backend must reproduce them (same
weights, mean pooling, normalization) closely enough that stored goal
vectors and calibrated cosine thresholds remain valid. Skipped when no
local ONNX model is available (e.g. CI runners without vendor/models).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from system_sl.core import vector_converter as vc

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ONNX_DIR = _REPO_ROOT / "vendor" / "models" / "all-MiniLM-L6-v2-onnx"
_GOLDEN = _REPO_ROOT / "tests" / "fixtures" / "minilm_golden.json"


def _available_onnx_dir() -> Path | None:
    import os

    override = os.environ.get("SYSTEM_SL_MINILM_MODEL")
    if override and (Path(override) / "onnx" / "model.onnx").is_file():
        return Path(override)
    if (_ONNX_DIR / "onnx" / "model.onnx").is_file():
        return _ONNX_DIR
    return None


@pytest.mark.skipif(_available_onnx_dir() is None, reason="no local ONNX MiniLM model")
def test_onnx_embeddings_match_torch_golden():
    embedder = vc._OnnxEmbedder(_available_onnx_dir())
    golden = json.loads(_GOLDEN.read_text(encoding="utf-8"))
    assert golden["dim"] == 384
    for text, reference in golden["vectors"].items():
        got = embedder.encode(text, normalize_embeddings=True)
        assert len(got) == 384
        reference_v = np.asarray(reference, dtype=np.float32)
        cosine = float(got @ reference_v)
        assert cosine > 0.999, f"{text!r}: cosine {cosine}"
        assert abs(float(np.linalg.norm(got)) - 1.0) < 1e-3


class _FakeModel:
    """Duck-typed stand-in for a sentence-transformers model."""

    def encode(self, text, normalize_embeddings=True, show_progress_bar=False):
        return np.array([0.6, 0.8, 0.0], dtype=np.float32)


def test_make_embedder_still_wraps_duck_typed_models():
    embed_fn = vc.make_embedder(_FakeModel())
    vec = embed_fn("anything")
    assert vec == pytest.approx([0.6, 0.8, 0.0])
    assert all(isinstance(x, float) for x in vec)


def test_model_source_env_override_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("SYSTEM_SL_MINILM_MODEL", str(tmp_path))
    assert vc.model_source() == str(tmp_path)


def test_model_source_falls_back_to_repo_vendor_dir(tmp_path, monkeypatch):
    vendor = tmp_path / "vendor" / "models" / vc.ONNX_MODEL_DIRNAME
    vendor.mkdir(parents=True)
    monkeypatch.delenv("SYSTEM_SL_MINILM_MODEL", raising=False)
    monkeypatch.setattr(vc.sys, "_MEIPASS", str(tmp_path / "no-bundle"), raising=False)
    monkeypatch.setattr(vc, "_repo_model_dir", lambda: vendor)
    assert vc.model_source() == str(vendor)


def test_model_source_prefers_bundled_dir(tmp_path, monkeypatch):
    bundled = tmp_path / "models" / vc.ONNX_MODEL_DIRNAME
    bundled.mkdir(parents=True)
    monkeypatch.delenv("SYSTEM_SL_MINILM_MODEL", raising=False)
    monkeypatch.setattr(vc.sys, "_MEIPASS", str(tmp_path), raising=False)
    assert vc.model_source() == str(bundled)