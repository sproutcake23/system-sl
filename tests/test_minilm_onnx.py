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

def _fake_pins(files, monkeypatch):
    import hashlib

    pins = {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}
    monkeypatch.setattr(vc, "HF_MODEL_FILES", pins)
    return pins


def test_resolve_uses_complete_local_cache_without_download(tmp_path, monkeypatch):
    files = {"onnx/model.onnx": b"model-bytes", "tokenizer.json": b"tok"}
    _fake_pins(files, monkeypatch)
    root = (
        tmp_path
        / "hub"
        / "models--sentence-transformers--all-MiniLM-L6-v2"
        / "snapshots"
        / "rev123"
    )
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def fake_hf_download(repo, rel, revision=None, local_files_only=False):
        return str(root / rel)

    def boom(*args, **kwargs):
        raise AssertionError("must not download when the cache is complete")

    monkeypatch.setattr("huggingface_hub.hf_hub_download", fake_hf_download)
    monkeypatch.setattr("huggingface_hub.snapshot_download", boom)
    assert vc._resolve_model_dir() == root


def test_resolve_downloads_missing_files_with_progress(tmp_path, monkeypatch):
    import io

    files = {"onnx/model.onnx": b"model-bytes", "tokenizer.json": b"tok"}
    pins = _fake_pins(files, monkeypatch)
    cache_root = tmp_path / "hub"
    monkeypatch.setattr(vc, "_hub_cache_root", lambda: cache_root)

    def missing(repo, rel, revision=None, local_files_only=False):
        raise OSError("not cached")

    monkeypatch.setattr("huggingface_hub.hf_hub_download", missing)

    class Response:
        def __init__(self, data):
            self._buf = io.BytesIO(data)
            self.headers = {"Content-Length": str(len(data))}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            return self._buf.read(n)

    served = []

    def fake_urlopen(request, timeout=None):
        url = request.full_url
        rel = url.split(f"/{vc.HF_MODEL_REVISION}/", 1)[1]
        served.append(rel)
        return Response(files[rel])

    monkeypatch.setattr(vc.urllib.request, "urlopen", fake_urlopen)

    progress = []
    root = vc._resolve_model_dir(
        progress_cb=lambda done, total: progress.append((done, total))
    )
    assert (root / "onnx" / "model.onnx").read_bytes() == b"model-bytes"
    assert (root / "tokenizer.json").read_bytes() == b"tok"
    blob = (
        cache_root
        / "models--sentence-transformers--all-MiniLM-L6-v2"
        / "blobs"
        / pins["onnx/model.onnx"]
    )
    assert blob.is_file()
    assert (root / "onnx" / "model.onnx").read_bytes() == blob.read_bytes()
    assert progress, "download must report progress"
    assert progress[-1][0] == sum(len(v) for v in files.values())
    assert progress[-1][1] == sum(len(v) for v in files.values())
    assert all(done <= (total or 0) for done, total in progress if total)
    assert set(served) == set(files)
