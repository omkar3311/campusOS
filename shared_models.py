"""
Shared embedding and cross-encoder model registry for CampusOS.

Kept in a dedicated module (not main.py) so `website/main.py` can never shadow
it on sys.path and so `python main.py` (which runs as __main__) still shares a
single loaded instance across all agents.
"""

from __future__ import annotations

import logging
import threading

try:
    from langchain_huggingface import HuggingFaceEmbeddings
except ImportError:
    HuggingFaceEmbeddings = None

try:
    from sentence_transformers import CrossEncoder
except ImportError:
    CrossEncoder = None

LOGGER = logging.getLogger("campusos.shared_models")

SHARED_EMBEDDING_MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
SHARED_CROSS_ENCODER_MODEL_NAME = "cross-encoder/ms-marco-MiniLM-L-6-v2"

_embedding_lock = threading.Lock()
_cross_encoder_lock = threading.Lock()

SHARED_EMBEDDING_MODEL = None
SHARED_CROSS_ENCODER_MODEL = None


def get_shared_embedding_model():
    """Return the process-wide shared HuggingFaceEmbeddings instance."""
    global SHARED_EMBEDDING_MODEL

    if SHARED_EMBEDDING_MODEL is not None:
        return SHARED_EMBEDDING_MODEL

    if HuggingFaceEmbeddings is None:
        LOGGER.warning("langchain_huggingface is not installed; shared embedding model unavailable.")
        return None

    with _embedding_lock:
        if SHARED_EMBEDDING_MODEL is None:
            try:
                SHARED_EMBEDDING_MODEL = HuggingFaceEmbeddings(
                    model_name=SHARED_EMBEDDING_MODEL_NAME,
                    encode_kwargs={"normalize_embeddings": True},
                )
                LOGGER.info(
                    "Loaded shared embedding model once: %s",
                    SHARED_EMBEDDING_MODEL_NAME,
                )
                print(f"✅ Shared embedding model loaded once: {SHARED_EMBEDDING_MODEL_NAME}")
            except Exception as exc:  # pragma: no cover
                LOGGER.warning("Shared embedding model failed to load: %s", exc)
                print(f"⚠️ Shared embedding model failed to load: {exc}")
                SHARED_EMBEDDING_MODEL = None

    return SHARED_EMBEDDING_MODEL


def get_shared_cross_encoder_model():
    """Return the process-wide shared CrossEncoder instance."""
    global SHARED_CROSS_ENCODER_MODEL

    if SHARED_CROSS_ENCODER_MODEL is not None:
        return SHARED_CROSS_ENCODER_MODEL

    if CrossEncoder is None:
        LOGGER.warning("sentence_transformers is not installed; shared cross-encoder unavailable.")
        return None

    with _cross_encoder_lock:
        if SHARED_CROSS_ENCODER_MODEL is None:
            try:
                SHARED_CROSS_ENCODER_MODEL = CrossEncoder(
                    SHARED_CROSS_ENCODER_MODEL_NAME
                )
                LOGGER.info(
                    "Loaded shared cross-encoder model once: %s",
                    SHARED_CROSS_ENCODER_MODEL_NAME,
                )
                print(f"✅ Shared cross-encoder model loaded once: {SHARED_CROSS_ENCODER_MODEL_NAME}")
            except Exception as exc:  # pragma: no cover
                LOGGER.warning("Shared cross-encoder model failed to load: %s", exc)
                print(f"⚠️ Shared cross-encoder model failed to load: {exc}")
                SHARED_CROSS_ENCODER_MODEL = None

    return SHARED_CROSS_ENCODER_MODEL
