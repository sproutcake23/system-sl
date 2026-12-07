"""Shared all-MiniLM-L6-v2 embedder loader and ``goal_engine`` adapter."""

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
VECTOR_DIM = 384

# Directory (inside the PyInstaller bundle) where the model files are shipped.
BUNDLED_MODEL_DIR = Path("models") / SENTENCE_TRANSFORMER_MODEL


def _model_dim(model) -> int:
    """Return a SentenceTransformer model's embedding dimension."""
    for attr in ("get_embedding_dimension", "get_sentence_embedding_dimension"):
        getter = getattr(model, attr, None)
        if getter is not None:
            return int(getter())
    return VECTOR_DIM


def model_source() -> str:
    """Return the model path/name SentenceTransformer should load.

    Precedence:
    1. ``SYSTEM_SL_MINILM_MODEL`` — an explicit local model directory.
    2. The model shipped inside a frozen build (``sys._MEIPASS/models/...``).
    3. The HuggingFace model id, which downloads once and is cached.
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
            "Bundled embedding model missing at %s — falling back to the "
            "HuggingFace id (needs network on first run).",
            bundled,
        )

    return SENTENCE_TRANSFORMER_MODEL


def _quiet_hf_progress() -> None:
    """Suppress HuggingFace / transformers weight-loading progress bars and chatter."""
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    try:
        import huggingface_hub.utils as hub_utils

        hub_utils.disable_progress_bars()
    except Exception:
        pass
    try:
        import transformers.utils.logging as tf_logging

        tf_logging.disable_progress_bar()
    except Exception:
        pass


def _encode_with_model(model, text: str):
    """Call ``model.encode`` with ``show_progress_bar=False`` when supported."""
    try:
        return model.encode(str(text), normalize_embeddings=True, show_progress_bar=False)
    except TypeError:
        return model.encode(str(text), normalize_embeddings=True)


class Setup:
    """Lazy loader for the process-wide shared SentenceTransformer."""

    _st_model = None
    # A startup warm-up and a ranking pass can race on first use. Without the
    # lock both would construct the model: double memory and, on a cold cache,
    # a double download.
    _load_lock = threading.Lock()

    def __init__(self) -> None:
        pass

    def _get_file_path(self, filename: str) -> Path:
        return Path(get_tasks_file_path(filename))

    def get_model(self):
        """Return the shared SentenceTransformer, loading it on first call."""
        if self._st_model is None:
            with self._load_lock:
                if self._st_model is None:
                    self._load_model()
        return self._st_model

    def _load_model(self) -> None:
        """Construct the shared model. Callers must hold ``_load_lock``."""
        _quiet_hf_progress()
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError(
                "sentence-transformers is required for embeddings. "
                f"Install it with: pip install sentence-transformers ({exc})"
            ) from exc

        source = model_source()
        log.info(
            "Loading SentenceTransformer from %s (%s)",
            source,
            "bundled" if Path(source).is_dir() else "HuggingFace id",
        )
        model = SentenceTransformer(source)
        log.info("SentenceTransformer loaded (dim: %d)", _model_dim(model))
        # Published last on the class, not the instance: a failed load leaves it
        # unset so a later call retries, and there is exactly one shared value.
        Setup._st_model = model


_setup_instance = Setup()


def get_shared_model():
    """Return the process-wide shared SentenceTransformer, loading on first use."""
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
    try:
        return _model_dim(_setup_instance.get_model())
    except Exception:
        return VECTOR_DIM
