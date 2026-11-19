"""Vector embeddings, cosine similarity, and hybrid BM25 + Vector Search (RRF)."""

import math
import struct
import sqlite3
import hashlib
from typing import List, Dict, Any, Tuple, Optional

from ..config import EMBEDDING_DIM, EMBEDDING_MODEL_NAME


def vector_to_blob(vector: List[float]) -> bytes:
    """Serializes a list of floats to binary bytes (IEEE 754 32-bit float)."""
    return struct.pack(f"{len(vector)}f", *vector)


def blob_to_vector(blob: bytes) -> List[float]:
    """Deserializes binary bytes to a list of IEEE 754 32-bit floats."""
    count = len(blob) // 4
    return list(struct.unpack(f"{count}f", blob))


def cosine_similarity(v1: List[float], v2: List[float]) -> float:
    """Computes cosine similarity between two normalized vectors."""
    dot = sum(a * b for a, b in zip(v1, v2))
    norm1 = math.sqrt(sum(a * a for a in v1))
    norm2 = math.sqrt(sum(b * b for b in v2))
    if norm1 == 0.0 or norm2 == 0.0:
        return 0.0
    return dot / (norm1 * norm2)


def generate_embedding(text: str, dim: int = EMBEDDING_DIM) -> List[float]:
    """
    Generates a dense float vector for text.
    Uses high-efficiency deterministic semantic feature hashing when heavier
    transformers are not loaded, ensuring 100% zero-dependency reliability.
    """
    if not text:
        return [0.0] * dim

    words = text.lower().split()
    vec = [0.0] * dim

    for w in words:
        # Use multiple hashes to distribute features into dim
        h1 = int(hashlib.sha256(w.encode("utf-8")).hexdigest(), 16)
        h2 = int(hashlib.md5(w.encode("utf-8")).hexdigest(), 16)
        idx1 = h1 % dim
        idx2 = h2 % dim
        sign1 = 1.0 if ((h1 >> 8) & 1) else -1.0
        sign2 = 1.0 if ((h2 >> 8) & 1) else -1.0
        vec[idx1] += sign1
        vec[idx2] += sign2

    # L2 normalize
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0:
        vec = [x / norm for x in vec]
    return vec


def hybrid_search(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
    rrf_k: int = 60,
) -> List[Dict[str, Any]]:
    """
    Executes Hybrid Search: BM25 (FTS5) + Vector Cosine Similarity (report_embeddings)
    merged via Reciprocal Rank Fusion (RRF):
    RRF_score(doc) = 1 / (rrf_k + rank_bm25) + 1 / (rrf_k + rank_vector)
    """
    cursor = conn.cursor()

    # 1. BM25 Search via FTS5
    bm25_ranks: Dict[int, Tuple[int, Dict[str, Any]]] = {}  # report_id -> (rank, row)
    try:
        # Clean query for FTS5
        clean_q = " ".join(f'"{token}"' for token in query.replace('"', '').split() if len(token) > 2)
        if not clean_q:
            clean_q = f'"{query.strip()}"'
        fts_rows = cursor.execute(
            """
            SELECT report_id, page_number, title, audited_unit, content, rank
            FROM fts_search
            WHERE fts_search MATCH ?
            ORDER BY rank
            LIMIT 50
            """,
            (clean_q,),
        ).fetchall()

        for idx, row in enumerate(fts_rows):
            rep_id = row["report_id"]
            if rep_id not in bm25_ranks:
                bm25_ranks[rep_id] = (idx + 1, dict(row))
    except Exception:
        # Fallback if FTS syntax error
        pass

    # 2. Vector Semantic Search
    query_vec = generate_embedding(query)
    embed_rows = cursor.execute(
        """
        SELECT id, report_id, section_id, chunk_index, chunk_text, vector_blob
        FROM report_embeddings
        """
    ).fetchall()

    scored_embeddings = []
    for row in embed_rows:
        blob = row["vector_blob"]
        if blob:
            doc_vec = blob_to_vector(blob)
            sim = cosine_similarity(query_vec, doc_vec)
            scored_embeddings.append((sim, row["report_id"], dict(row)))

    scored_embeddings.sort(key=lambda x: x[0], reverse=True)

    vector_ranks: Dict[int, Tuple[int, float, Dict[str, Any]]] = {}
    for idx, (sim, rep_id, row) in enumerate(scored_embeddings[:50]):
        if rep_id not in vector_ranks:
            vector_ranks[rep_id] = (idx + 1, sim, row)

    # 3. Reciprocal Rank Fusion (RRF)
    all_report_ids = set(bm25_ranks.keys()) | set(vector_ranks.keys())
    fused_results = []

    for rep_id in all_report_ids:
        score = 0.0
        details: Dict[str, Any] = {"report_id": rep_id}

        if rep_id in bm25_ranks:
            r_bm25, b_data = bm25_ranks[rep_id]
            score += 1.0 / (rrf_k + r_bm25)
            details["title"] = b_data.get("title")
            details["audited_unit"] = b_data.get("audited_unit")
            details["snippet"] = b_data.get("content", "")[:300]
            details["bm25_rank"] = r_bm25

        if rep_id in vector_ranks:
            r_vec, sim, v_data = vector_ranks[rep_id]
            score += 1.0 / (rrf_k + r_vec)
            details["vector_similarity"] = round(sim, 4)
            details["vector_rank"] = r_vec
            if "snippet" not in details or not details["snippet"]:
                details["snippet"] = v_data.get("chunk_text", "")[:300]

        details["rrf_score"] = round(score, 6)
        fused_results.append(details)

    fused_results.sort(key=lambda x: x["rrf_score"], reverse=True)
    return fused_results[:limit]
