"""Shared all-MiniLM-L6-v2 embedder loader and ``goal_engine`` adapter.

The model runs on ONNX Runtime with the HuggingFace ``tokenizers``
tokenizer: sentence-transformers' mean pooling reproduced exactly
(truncate to 256 tokens, attention-mask mean pool, L2 normalize --
verified cosine >= 0.999999 against the torch backend's embeddings, so
stored goal vectors and calibrated thresholds carry over unchanged).
This replaced the torch + sentence-transformers stack, which was the
heaviest dependency in the app and the slowest part of every build.

The weights are NOT bundled in app artifacts. The pins below -- the
exact hub revision and per-file SHA-256 -- are the only model data we
ship. At runtime the files resolve from the local HuggingFace cache
when complete (no network), else they are downloaded once for this
revision, hash-verified while streaming, and cached by the hub layout.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Callable

import numpy as np

from system_sl.utils import get_tasks_file_path

log = logging.getLogger(__name__)

SENTENCE_TRANSFORMER_MODEL = "all-MiniLM-L6-v2"
HF_MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"
HF_MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
HF_MODEL_FILES = {
    "onnx/model.onnx": "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
    "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    "tokenizer_config.json": "acb92769e8195aabd29b7b2137a9e6d6e25c476a4f15aa4355c233426c61576b",
    "special_tokens_map.json": "303df45a03609e4ead04bc3dc1536d0ab19b5358db685b6f3da123d05ec200e3",
    "config.json": "953f9c0d463486b10a6871cc2fd59f223b2c70184f49815e7efbcab5d8908b41",
    "sentence_bert_config.json": "fc1993fde0a95c24ec6c022539d41cf6e2f7c9721e5415d6fb6897472a9cd4b7",
}
VECTOR_DIM = 384
MAX_SEQ_LENGTH = 256

# Directory (inside the PyInstaller bundle) where the ONNX model is shipped.
ONNX_MODEL_DIRNAME = "all-MiniLM-L6-v2-onnx"
BUNDLED_MODEL_DIR = Path("models") / ONNX_MODEL_DIRNAME

_HF_ALLOW_PATTERNS = list(HF_MODEL_FILES)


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
    4. The HuggingFace model id, resolved to the pinned revision from the
       local hub cache (downloading once on first use).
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


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_pins(model_dir: Path) -> None:
    """Raise unless every pinned file exists under model_dir with its hash."""
    for rel, expected in HF_MODEL_FILES.items():
        path = model_dir / rel
        if not path.is_file():
            raise RuntimeError(f"Embedding model file missing: {rel}")
        if _sha256_file(path) != expected:
            raise RuntimeError(f"Embedding model file failed verification: {rel}")


def _hub_cache_root() -> Path:
    """The hub cache root holding ``models--<org>--<repo>/`` directories."""
    env_cache = os.environ.get("HF_HUB_CACHE")
    if env_cache:
        return Path(env_cache)
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        return Path(hf_home) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _repo_cache_dir(cache_root: Path) -> Path:
    org, repo = HF_MODEL_ID.split("/", 1)
    return cache_root / f"models--{org}--{repo}"


def _cached_file_path(rel: str) -> Path | None:
    """Cached path for one pinned file iff present with the pinned hash."""
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        return None
    try:
        path = Path(
            hf_hub_download(
                HF_MODEL_ID,
                rel,
                revision=HF_MODEL_REVISION,
                local_files_only=True,
            )
        )
    except Exception:
        return None
    if path.is_file() and _sha256_file(path) == HF_MODEL_FILES[rel]:
        return path
    return None


def _cached_snapshot_dir() -> Path | None:
    """The hub-cache snapshot dir, iff every pinned file is cached and valid.

    ``local_files_only=True`` makes this a pure filesystem check -- no
    network. HuggingFace's cache is content-addressed per file, so a hit
    here means the exact pinned bytes are already on disk.
    """
    paths = {rel: _cached_file_path(rel) for rel in HF_MODEL_FILES}
    if any(path is None for path in paths.values()):
        return None
    return Path(paths["tokenizer.json"]).parent


def _fetch_pinned_file(rel: str, progress_cb=None, done_before: int = 0, total_known: int = 0):
    """Stream one pinned file into the hub cache; verify its hash as it writes.

    Returns (bytes_written, content_length_or_None). Raises RuntimeError on
    transport failure or hash mismatch -- never leaves a bad blob behind.
    """
    expected = HF_MODEL_FILES[rel]
    url = f"https://huggingface.co/{HF_MODEL_ID}/resolve/{HF_MODEL_REVISION}/{rel}"
    blobs = _repo_cache_dir(_hub_cache_root()) / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    blob_path = blobs / expected
    if blob_path.is_file() and _sha256_file(blob_path) == expected:
        return 0, None
    tmp_path = blobs / f"{expected}.incomplete-{os.getpid()}"
    digest = hashlib.sha256()
    written = 0
    content_length = None
    request = urllib.request.Request(
        url, headers={"User-Agent": "system-sl/embedding-model"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            header = response.headers.get("Content-Length")
            content_length = int(header) if header and header.isdigit() else None
            with open(tmp_path, "wb") as handle:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    handle.write(chunk)
                    written += len(chunk)
                    if progress_cb:
                        # Include this file's length as soon as its headers
                        # arrive, so the first (largest) file already drives
                        # a determinate bar instead of a busy indicator.
                        effective_total = total_known + (content_length or 0)
                        progress_cb(done_before + written, effective_total or None)
    except RuntimeError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Embedding model download failed ({rel}): {exc}") from exc
    if digest.hexdigest() != expected:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Embedding model file failed verification: {rel}")
    os.replace(tmp_path, blob_path)
    return written, content_length


def _place_in_snapshot(rel: str, expected: str, cache_root: Path) -> Path:
    """Link (or copy, where symlinks are unavailable) a blob into the snapshot."""
    repo_dir = _repo_cache_dir(cache_root)
    snapshot_root = repo_dir / "snapshots" / HF_MODEL_REVISION
    link = snapshot_root / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    blob_path = repo_dir / "blobs" / expected
    if link.is_symlink() or link.exists():
        link.unlink()
    try:
        link.symlink_to(os.path.relpath(blob_path, link.parent))
    except OSError:
        shutil.copy2(blob_path, link)
    return link


def _resolve_model_dir(progress_cb=None) -> Path:
    """Pinned model dir from the local hub cache, downloading once if needed.

    ``progress_cb(done_bytes, total_bytes_or_None)`` fires while downloading;
    a full cache hit (or a local dir) never calls it.
    """
    cached = _cached_snapshot_dir()
    if cached is not None:
        return cached
    cache_root = _hub_cache_root()
    # Largest file first, so the running total covers ~99% of the download
    # size as soon as its Content-Length arrives.
    order = sorted(HF_MODEL_FILES, key=lambda r: r != "onnx/model.onnx")
    done = 0
    total_known = 0
    for rel in order:
        if _cached_file_path(rel) is not None:
            done += (Path(_cached_file_path(rel)).stat().st_size)
            continue
        written, content_length = _fetch_pinned_file(
            rel, progress_cb, done_before=done, total_known=total_known
        )
        done += written
        if content_length:
            total_known += content_length
        _place_in_snapshot(rel, HF_MODEL_FILES[rel], cache_root)
    root = _repo_cache_dir(cache_root) / "snapshots" / HF_MODEL_REVISION
    _verify_pins(root)
    return root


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
        raise RuntimeError(f"No tokenizer.json found under {tokenizer_path.parent}")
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

    def get_model(self, progress_cb=None):
        """Return the shared embedder, loading it on first call.

        Thread-safe: a background warm-up at startup and a GUI-thread embed
        racing each other share one load instead of building two sessions
        (the loser still waits for the load, but starts from a warm cache
        in the common case). ``progress_cb`` fires only while downloading.
        """
        if self._st_model is not None:
            return self._st_model
        with self._lock:
            if self._st_model is not None:
                return self._st_model
            return self._load_model(progress_cb)

    def _load_model(self, progress_cb=None):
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
            if Path(source).is_dir():
                model_dir = Path(source)
                origin = "local directory"
            else:
                model_dir = _resolve_model_dir(progress_cb)
                origin = "HuggingFace cache"
            log.info("Loading MiniLM ONNX embedder from %s (%s)", model_dir, origin)
            self._st_model = _OnnxEmbedder(model_dir)
            log.info(
                "MiniLM ONNX embedder loaded (dim: %d)", _model_dim(self._st_model)
            )
        return self._st_model


_setup_instance = Setup()


def get_shared_model(progress_cb=None):
    """Return the process-wide shared embedder, loading on first use."""
    return _setup_instance.get_model(progress_cb)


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