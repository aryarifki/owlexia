"""Lightweight ONNX embedding helper (all-MiniLM-L6-v2, 384 dim, tanpa PyTorch).

Dokumen di-embed di kontainer (deb-arya) lalu vektornya di-push ke Altare.
Modul ini juga dipakai Altare hanya untuk meng-embed query saat runtime agar
ruang vektor query dan dokumen identik.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List

MODEL_NAME = os.getenv("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
CACHE_DIR = os.getenv("EMBEDDING_CACHE_DIR", "/root/.cache/fastembed")
EMBEDDING_DIM = 384

_model = None


def _get_model():
    global _model
    if _model is None:
        from fastembed import TextEmbedding

        Path(CACHE_DIR).mkdir(parents=True, exist_ok=True)
        _model = TextEmbedding(model_name=MODEL_NAME, cache_dir=CACHE_DIR)
    return _model


def embed_texts(texts: Iterable[str]) -> List[List[float]]:
    """Embed a batch of texts and return normalized 384-dim float vectors."""
    items = [str(t or "") for t in texts]
    if not items:
        return []
    vectors = []
    for vec in _get_model().embed(items):
        arr = [float(x) for x in vec]
        if len(arr) != EMBEDDING_DIM:
            raise ValueError(f"embedding dim {len(arr)} != {EMBEDDING_DIM}")
        vectors.append(arr)
    return vectors


def embed_query(text: str) -> List[float]:
    """Embed a single query string with the same ONNX model."""
    return embed_texts([text])[0]


def vector_literal(vec: Iterable[float]) -> str:
    """Format a vector as pgvector literal: '[0.1,0.2,...]'."""
    return "[" + ",".join(f"{float(x):.7f}" for x in vec) + "]"
