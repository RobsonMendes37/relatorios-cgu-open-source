"""Tests for BM25 + Vector semantic hybrid search with Reciprocal Rank Fusion (RRF)."""

import sqlite3
import pytest
from src.cgu_lakehouse.database.db import init_db
from src.cgu_lakehouse.parsers.embeddings import (
    generate_embedding,
    vector_to_blob,
    blob_to_vector,
    cosine_similarity,
    hybrid_search,
)


def test_vector_serialization_and_similarity():
    v1 = generate_embedding("sobrepreço e fraude em licitação de obras públicas")
    v2 = generate_embedding("sobrepreço superfaturamento em obras")
    v3 = generate_embedding("receita de bolo de chocolate culinária doce")

    blob1 = vector_to_blob(v1)
    unpacked_v1 = blob_to_vector(blob1)
    assert len(unpacked_v1) == len(v1)
    assert pytest.approx(unpacked_v1[0], 0.001) == v1[0]

    sim_related = cosine_similarity(v1, v2)
    sim_unrelated = cosine_similarity(v1, v3)

    assert sim_related > sim_unrelated


def test_hybrid_search_rrf():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    cursor = conn.cursor()

    # 1. Insert report 1 (Target: sobrepreço em obras)
    cursor.execute(
        """
        INSERT INTO reports (id, title, audited_unit, pdf_url, status)
        VALUES (1, 'Auditoria DNIT Rodovias', 'DNIT', 'http://eaud/1', 'INDEXED')
        """
    )
    cursor.execute(
        """
        INSERT INTO fts_search (report_id, page_number, source_type, title, audited_unit, content)
        VALUES (1, 4, 'PAGE', 'Auditoria DNIT Rodovias', 'DNIT', 'Constatou-se superfaturamento e sobrepreço nas obras de pavimentação da BR-101.')
        """
    )
    emb1 = generate_embedding("Constatou-se superfaturamento e sobrepreço nas obras de pavimentação da BR-101.")
    cursor.execute(
        """
        INSERT INTO report_embeddings (report_id, section_id, chunk_index, chunk_text, embedding_model, vector_dim, vector_blob)
        VALUES (1, NULL, 1, 'Constatou-se superfaturamento e sobrepreço nas obras de pavimentação da BR-101.', 'test-embed', 384, ?)
        """,
        (vector_to_blob(emb1),),
    )

    # 2. Insert report 2 (Irrelevant: merenda escolar)
    cursor.execute(
        """
        INSERT INTO reports (id, title, audited_unit, pdf_url, status)
        VALUES (2, 'Auditoria FNDE Merenda', 'FNDE', 'http://eaud/2', 'INDEXED')
        """
    )
    cursor.execute(
        """
        INSERT INTO fts_search (report_id, page_number, source_type, title, audited_unit, content)
        VALUES (2, 2, 'PAGE', 'Auditoria FNDE Merenda', 'FNDE', 'Avaliação da distribuição de merenda escolar e cardápio nutricional.')
        """
    )
    emb2 = generate_embedding("Avaliação da distribuição de merenda escolar e cardápio nutricional.")
    cursor.execute(
        """
        INSERT INTO report_embeddings (report_id, section_id, chunk_index, chunk_text, embedding_model, vector_dim, vector_blob)
        VALUES (2, NULL, 1, 'Avaliação da distribuição de merenda escolar e cardápio nutricional.', 'test-embed', 384, ?)
        """,
        (vector_to_blob(emb2),),
    )
    conn.commit()

    # Run Hybrid Search
    results = hybrid_search(conn, "sobrepreço pavimentação obras rodovias", limit=5)

    assert len(results) >= 1
    top = results[0]
    assert top["report_id"] == 1
    assert top["rrf_score"] > 0
    assert "DNIT" in top.get("audited_unit", "")
