"""RAG helpers: chunking, Ollama/BGE-M3 embeddings, vector retrieval.

This module is intentionally small and dependency-free (no numpy/faiss).
Embeddings are stored as JSON in the database so the same code works with
SQLite (local default) and PostgreSQL.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any

import httpx
from sqlalchemy.orm import Session

from .chatbot.config import get_embedding_config
from .models import DocumentChunk

logger = logging.getLogger(__name__)

# Chunking tuned for small local models (qwen2.5:3b): enough context, not too much.
CHUNK_SIZE = 900
CHUNK_OVERLAP = 120
MAX_INDEX_CHUNKS = 120  # safety cap for very large docs
TOP_K_DEFAULT = 5


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return -1.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping chunks, preferring paragraph/sentence boundaries."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]
    units: list[str] = []
    for para in paragraphs:
        if len(para) <= size:
            units.append(para)
        else:
            parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'\(])", para)
            buf = ""
            for part in parts:
                part = part.strip()
                if not part:
                    continue
                if buf and len(buf) + 1 + len(part) > size:
                    units.append(buf)
                    buf = part
                else:
                    buf = f"{buf} {part}".strip() if buf else part
            if buf:
                units.append(buf)
    if not units:
        units = [cleaned]

    chunks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
            continue
        if len(current) + 2 + len(unit) <= size:
            current = current + "\n\n" + unit
        else:
            chunks.append(current.strip())
            tail = current[-overlap:].strip() if overlap > 0 else ""
            current = (tail + "\n\n" + unit).strip() if tail else unit
    if current.strip():
        chunks.append(current.strip())

    final: list[str] = []
    for c in chunks:
        while len(c) > size * 2:
            final.append(c[:size].strip())
            c = c[size - overlap :].strip()
        if c.strip():
            final.append(c.strip())
    return final[:MAX_INDEX_CHUNKS]


def _ollama_embed_sync(texts: list[str]) -> list[list[float]]:
    cfg = get_embedding_config()
    base = cfg["base_url"]
    model = cfg["model"]
    timeout = cfg["timeout"]
    if not texts:
        return []

    # Prefer Ollama native /api/embed (batch)
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{base}/api/embed", json={"model": model, "input": texts})
            if resp.status_code == 200:
                data = resp.json()
                embeddings = data.get("embeddings")
                if isinstance(embeddings, list) and len(embeddings) == len(texts):
                    return [_normalize([float(x) for x in vec]) for vec in embeddings]
    except Exception as e:
        logger.info("Ollama /api/embed failed (%s), trying fallbacks", e)

    # Fallback: OpenAI-compatible /v1/embeddings
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{base}/v1/embeddings", json={"model": model, "input": texts})
            if resp.status_code == 200:
                data = resp.json()
                rows = data.get("data") or []
                if len(rows) == len(texts):
                    rows = sorted(rows, key=lambda r: r.get("index", 0))
                    return [_normalize([float(x) for x in r["embedding"]]) for r in rows]
    except Exception as e:
        logger.info("OpenAI-style embeddings failed (%s), trying per-item", e)

    # Last fallback: older Ollama /api/embeddings (one at a time)
    vectors: list[list[float]] = []
    with httpx.Client(timeout=timeout) as client:
        for text in texts:
            resp = client.post(f"{base}/api/embeddings", json={"model": model, "prompt": text})
            resp.raise_for_status()
            data = resp.json()
            vec = data.get("embedding")
            if not isinstance(vec, list):
                raise RuntimeError("Embedding response missing 'embedding'")
            vectors.append(_normalize([float(x) for x in vec]))
    return vectors


async def embed_texts(texts: list[str]) -> list[list[float]]:
    return await asyncio.to_thread(_ollama_embed_sync, texts)


def source_key_for_document(stored_name: str) -> str:
    return f"doc:{stored_name}"


def has_index(db: Session, *, owner_id: int, source_type: str, source_key: str, embedding_model: str) -> bool:
    return (
        db.query(DocumentChunk.id)
        .filter_by(owner_id=owner_id, source_type=source_type, source_key=source_key, embedding_model=embedding_model)
        .first()
        is not None
    )


def delete_index(db: Session, *, owner_id: int, source_type: str, source_key: str) -> None:
    db.query(DocumentChunk).filter_by(owner_id=owner_id, source_type=source_type, source_key=source_key).delete()


async def ensure_document_index(
    db: Session,
    *,
    document_id: int | None,
    owner_id: int,
    source_type: str,
    source_key: str,
    text: str,
) -> int:
    """Ensure embeddings exist for this source. Returns number of chunks indexed (0 if already indexed)."""
    cfg = get_embedding_config()
    model = cfg["model"]
    if has_index(db, owner_id=owner_id, source_type=source_type, source_key=source_key, embedding_model=model):
        return 0

    chunks = chunk_text(text)
    if not chunks:
        return 0

    # Embed in batches (HTTP only) off the DB thread.
    vectors: list[list[float]] = []
    batch_size = 16
    try:
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i : i + batch_size]
            batch_vecs = await embed_texts(batch)
            vectors.extend(batch_vecs)
    except Exception as e:
        logger.warning("Embedding failed for %s (%s): %s", source_type, source_key, e)
        return 0

    if len(vectors) != len(chunks):
        logger.warning("Embedding count mismatch for %s: %s vs %s", source_key, len(vectors), len(chunks))
        return 0

    # Replace existing index for this source (DB ops on caller thread).
    db.query(DocumentChunk).filter_by(owner_id=owner_id, source_type=source_type, source_key=source_key).delete()
    rows = [
        DocumentChunk(
            document_id=document_id,
            owner_id=owner_id,
            source_type=source_type,
            source_key=source_key,
            chunk_index=idx,
            text=chunk,
            embedding=vec,
            embedding_model=model,
        )
        for idx, (chunk, vec) in enumerate(zip(chunks, vectors))
    ]
    db.add_all(rows)
    db.commit()
    return len(rows)


async def retrieve_relevant_chunks(
    db: Session,
    *,
    owner_id: int,
    source_type: str,
    source_key: str,
    question: str,
    top_k: int = TOP_K_DEFAULT,
) -> list[dict[str, Any]]:
    cfg = get_embedding_config()
    model = cfg["model"]
    rows = (
        db.query(DocumentChunk)
        .filter_by(owner_id=owner_id, source_type=source_type, source_key=source_key, embedding_model=model)
        .order_by(DocumentChunk.chunk_index.asc())
        .all()
    )
    if not rows:
        return []
    try:
        q_vecs = await embed_texts([question])
        q_vec = q_vecs[0]
    except Exception as e:
        logger.warning("Question embedding failed: %s", e)
        return []

    scored = []
    for row in rows:
        emb = row.embedding if isinstance(row.embedding, list) else None
        if not emb:
            continue
        score = cosine_similarity(q_vec, [float(x) for x in emb])
        scored.append((score, row.chunk_index, row.text))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[: max(1, top_k)]
    top_sorted = sorted(top, key=lambda x: x[1])  # preserve document order
    return [{"score": float(s), "chunk_index": i, "text": t} for s, i, t in top_sorted]


async def build_rag_context(
    db: Session,
    *,
    document_id: int | None,
    owner_id: int,
    source_type: str,
    source_key: str,
    text: str,
    question: str,
    top_k: int = TOP_K_DEFAULT,
    budget: int = 6000,
) -> tuple[str, dict[str, Any]]:
    """Return (context, meta). Uses embeddings when available, else empty context/meta for fallback."""
    meta: dict[str, Any] = {"engine": "lexical", "indexed_chunks": 0, "retrieved_chunks": 0}
    cleaned = (text or "").strip()
    if not cleaned:
        return "", meta
    if len(cleaned) <= budget:
        meta["engine"] = "full_text"
        return cleaned, meta

    try:
        indexed = await ensure_document_index(
            db,
            document_id=document_id,
            owner_id=owner_id,
            source_type=source_type,
            source_key=source_key,
            text=cleaned,
        )
        chunks = await retrieve_relevant_chunks(
            db,
            owner_id=owner_id,
            source_type=source_type,
            source_key=source_key,
            question=question,
            top_k=top_k,
        )
    except Exception as e:
        logger.warning("RAG retrieval failed, falling back to lexical: %s", e)
        return "", meta

    if not chunks:
        return "", meta

    parts: list[str] = []
    used = 0
    for item in chunks:
        chunk = (item.get("text") or "").strip()
        if not chunk:
            continue
        if used + len(chunk) > budget and parts:
            break
        parts.append(chunk)
        used += len(chunk)
        if used >= budget:
            break
    if not parts:
        return "", meta
    meta["engine"] = "embeddings"
    meta["indexed_chunks"] = indexed
    meta["retrieved_chunks"] = len(parts)
    meta["embedding_model"] = get_embedding_config()["model"]
    return "\n\n---\n\n".join(parts), meta
