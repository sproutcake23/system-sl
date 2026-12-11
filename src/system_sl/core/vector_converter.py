"""Shared all-MiniLM-L6-v2 embedder loader and ``goal_engine`` adapter.

The model runs on ONNX Runtime with the HuggingFace ``tokenizers``
tokenizer: sentence-transformers' mean pooling reproduced exactly
(truncate to 256 tokens, attention-mask mean pool, L2 normalize --
verified cosine >= 0.999999 against the torch backend's embeddings, so
stored goal vectors and calibrated thresholds carry over unchanged).
This replaced the torch + sentence-transformers stack, which was the
heaviest dependency in the app and the slowest part of every build.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path
from typing import Callable

import numpy as np

from system_sl.utils import get_tasks_file_path

log = logging.getLogger(__name__)

SENTENCE_TRANSFORMER_MODEL = "all-MiniLM-L6-v2"
HF_MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"
VECTOR_DIM = 384
MAX_SEQ_LENGTH = 256

# Directory (inside the PyInstaller bundle) where the ONNX model is shipped.
ONNX_MODEL_DIRNAME = "all-MiniLM-L6-v2-onnx"
BUNDLED_MODEL_DIR = Path("models") / ONNX_MODEL_DIRNAME

_HF_ALLOW_PATTERNS = [
    "onnx/model.onnx",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "config.json",
    "sentence_bert_config.json",
]


def _model_dim(model) -> int:
    """Return an embedder's embedding dimension without assuming its class."""
    dim = getattr(model, "embedding_dimension", None)
    if isinstance(dim, int) and dim:
        return dim
    for attr in ("get_embedding_dimension", "get_sentence_embedding_dimension"):
        getter = getattr(model, attr, None)
        if getter is not None:
            return int(getter())
    return VECTOR_DIM


def _repo_model_dir() -> Path | None:
    """The release-downloaded model under ``vendor/models/`` in a checkout."""
    candidate = (
        Path(__file__).resolve().parents[3]
        / "vendor"
        / "models"
        / ONNX_MODEL_DIRNAME
    )
    return candidate if candidate.is_dir() else None


def model_source() -> str:
    """Return the ONNX model path (or HuggingFace id) to load from.

    Precedence:
    1. ``SYSTEM_SL_MINILM_MODEL`` -- an explicit local model directory.
    2. The model shipped inside a frozen build (``sys._MEIPASS/models/...``).
    3. The copy downloaded into a source checkout (``vendor/models/...``),
       which release builds populate anyway -- loading it avoids a ~90 MB
       download (and a frozen UI) on the first embed of a dev run.
    4. The HuggingFace model id, downloaded once and cached (dev installs).
    """
    override = os.environ.get("SYSTEM_SL_MINILM_MODEL")
    if override and Path(override).is_dir():
        return override

    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        bundled = Path(bundle_root) / BUNDLED_MODEL_DIR
        if bundled.is_dir():
            return str(bundled)
        log.warning(
            "Bundled embedding model missing at %s -- falling back to the "
            "HuggingFace id (needs network on first run).",
            bundled,
        )

    repo_dir = _repo_model_dir()
    if repo_dir is not None:
        return str(repo_dir)

    return HF_MODEL_ID


def _quiet_hf_progress() -> None:
    """Suppress HuggingFace download progress bars and chatter."""
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    try:
        import huggingface_hub.utils as hub_utils

        hub_utils.disable_progress_bars()
    except Exception:
        pass


def _download_hf_onnx() -> Path:
    """Fetch just the ONNX weights + tokenizer files from the hub cache."""
    from huggingface_hub import snapshot_download

    return Path(
        snapshot_download(
            repo_id=HF_MODEL_ID,
            allow_patterns=_HF_ALLOW_PATTERNS,
        )
    )


class _OnnxEmbedder:
    """MiniLM inference via ONNX Runtime; ``encode`` mirrors the ST surface."""

    def __init__(self, model_dir: Path) -> None:
        from onnxruntime import InferenceSession

        self._tokenizer = _load_tokenizer(model_dir)
        onnx_path = model_dir / "onnx" / "model.onnx"
        if not onnx_path.is_file():
            onnx_path = model_dir / "model.onnx"
        if not onnx_path.is_file():
            raise RuntimeError(f"No ONNX model found under {model_dir}")
        self._session = InferenceSession(
            str(onnx_path), providers=["CPUExecutionProvider"]
        )
        output_shape = self._session.get_outputs()[0].shape
        self.embedding_dimension = (
            output_shape[-1] if isinstance(output_shape[-1], int) else VECTOR_DIM
        )

    def encode(self, text, normalize_embeddings=True, **_kwargs) -> np.ndarray:
        """Embed one string; extra ST kwargs (e.g. show_progress_bar) ignored."""
        encoding = self._tokenizer.encode(str(text), add_special_tokens=True)
        ids = encoding.ids[:MAX_SEQ_LENGTH]
        mask = encoding.attention_mask[:MAX_SEQ_LENGTH]
        feeds = {
            "input_ids": np.array([ids], dtype=np.int64),
            "attention_mask": np.array([mask], dtype=np.int64),
            "token_type_ids": np.array(
                [encoding.type_ids[:MAX_SEQ_LENGTH]], dtype=np.int64
            ),
        }
        hidden = self._session.run(None, feeds)[0][0]
        mask_f = np.array(mask, dtype=np.float32)[:, None]
        pooled = (hidden * mask_f).sum(axis=0) / mask_f.sum()
        if normalize_embeddings:
            norm = np.linalg.norm(pooled)
            if norm > 0:
                pooled = pooled / norm
        return np.asarray(pooled, dtype=np.float32)


def _load_tokenizer(model_dir: Path):
    from tokenizers import Tokenizer

    tokenizer_path = model_dir / "tokenizer.json"
    if not tokenizer_path.is_file():
        raise RuntimeError(f"No tokenizer.json found under {model_dir}")
    return Tokenizer.from_file(str(tokenizer_path))


def _encode_with_model(model, text: str):
    """Call ``model.encode`` with ``show_progress_bar=False`` when supported."""
    try:
        return model.encode(str(text), normalize_embeddings=True, show_progress_bar=False)
    except TypeError:
        return model.encode(str(text), normalize_embeddings=True)


class Setup:
    """Lazy loader for the process-wide shared embedder."""

    _st_model = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        pass

    def _get_file_path(self, filename: str) -> Path:
        return Path(get_tasks_file_path(filename))

    def get_model(self):
        """Return the shared embedder, loading it on first call.

        Thread-safe: a background warm-up at startup and a GUI-thread embed
        racing each other share one load instead of building two sessions
        (the loser still waits for the load, but starts from a warm cache
        in the common case).
        """
        if self._st_model is not None:
            return self._st_model
        with self._lock:
            if self._st_model is not None:
                return self._st_model
            return self._load_model()

    def _load_model(self):
        if self._st_model is None:
            _quiet_hf_progress()
            try:
                import onnxruntime  # noqa: F401
                import tokenizers  # noqa: F401
            except ImportError as exc:
                raise RuntimeError(
                    "onnxruntime and tokenizers are required for embeddings. "
                    f"Install them with: pip install onnxruntime tokenizers ({exc})"
                ) from exc

            source = model_source()
            model_dir = Path(source) if Path(source).is_dir() else _download_hf_onnx()
            log.info(
                "Loading MiniLM ONNX embedder from %s (%s)",
                model_dir,
                "bundled" if Path(source).is_dir() else "HuggingFace cache",
            )
            self._st_model = _OnnxEmbedder(model_dir)
            log.info(
                "MiniLM ONNX embedder loaded (dim: %d)", _model_dim(self._st_model)
            )
        return self._st_model


_setup_instance = Setup()


def get_shared_model():
    """Return the process-wide shared embedder, loading on first use."""
    return _setup_instance.get_model()


def encode(text: str) -> np.ndarray:
    """Encode ``text`` into a normalized all-MiniLM-L6-v2 numpy vector."""
    model = _setup_instance.get_model()
    embedding = _encode_with_model(model, str(text))
    return np.asarray(embedding, dtype=np.float32)


def embed(text: str) -> list[float]:
    """Encode ``text`` into a normalized float list matching ``goal_engine.Embedder``."""
    return [float(x) for x in encode(text)]


def make_embedder(model=None) -> Callable[[str], list[float]]:
    """Return a ``goal_engine.Embedder`` backed by MiniLM or an injected ``model``."""
    if model is None:
        return embed

    def _embed(text: str) -> list[float]:
        vec = _encode_with_model(model, str(text))
        return [float(x) for x in vec]

    return _embed


def get_vector_dim() -> int:
    """Return the active model's embedding dimension (384 for MiniLM)."""
    if _setup_instance._st_model is not None:
        return _model_dim(_setup_instance._st_model)
    return VECTOR_DIM