"""Reverse Entity Linker: searches BR-ACC dictionary in CGU FTS5 index (B12)."""

import sqlite3
from typing import List, Dict, Any

from .validators import canonicalize_company_name, classify_context_forensic


def run_reverse_entity_linking(
    conn: sqlite3.Connection,
    bracc_vendors: List[Dict[str, str]],
) -> int:
    """
    Performs reverse entity linking:
    Searches known vendor names from BR-ACC inside CGU SQLite FTS5 search index.
    Whenever a match is found on a page where the vendor wasn't previously linked,
    registers it into report_entities with source_origin = 'REVERSE_BRACC_LINK'.
    Returns the total number of newly linked entity rows.
    """
    cursor = conn.cursor()
    newly_linked = 0

    for vendor in bracc_vendors:
        cnpj = vendor.get("cnpj", "").replace(".", "").replace("/", "").replace("-", "").strip()
        name = vendor.get("name", "").strip()
        if not name:
            continue

        canonical = canonicalize_company_name(name)
        root = cnpj[:8] if len(cnpj) >= 8 else None

        # Ensure canonical has at least 2 significant words and length >= 8
        words = [w for w in canonical.split() if len(w) >= 3]
        if len(words) < 2 or len(canonical) < 8:
            continue

        # Execute FTS5 exact phrase search
        try:
            phrase_query = f'"{canonical}"'
            matches = cursor.execute(
                """
                SELECT report_id, page_number, content
                FROM fts_search
                WHERE fts_search MATCH ?
                """,
                (phrase_query,),
            ).fetchall()
        except sqlite3.OperationalError:
            # Fallback if phrase formatting issues occur
            try:
                tokens = " AND ".join(words)
                matches = cursor.execute(
                    """
                    SELECT report_id, page_number, content
                    FROM fts_search
                    WHERE fts_search MATCH ?
                    """,
                    (tokens,),
                ).fetchall()
            except Exception:
                matches = []

        for m in matches:
            rep_id = m["report_id"]
            p_num = m["page_number"] or 1
            snippet = m["content"] or ""

            # Check if this company is already registered on this report/page
            existing = cursor.execute(
                """
                SELECT id FROM report_entities
                WHERE report_id = ? AND (normalized_value = ? OR canonical_name = ?)
                """,
                (rep_id, cnpj, canonical),
            ).fetchone()

            if not existing:
                role, cat, trail, is_neg = classify_context_forensic(snippet, "RESULTADOS_EXAMES")
                cursor.execute(
                    """
                    INSERT INTO report_entities (
                        report_id, page_number, section_type, entity_type, raw_value,
                        normalized_value, cnpj_root, entity_name, canonical_name,
                        entity_role, infraction_category, bracc_trail_group, is_negated,
                        confidence_score, context_snippet, source_origin
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rep_id,
                        p_num,
                        "RESULTADOS_EXAMES",
                        "CNPJ" if len(cnpj) == 14 else "RAZAO_SOCIAL",
                        name,
                        cnpj if len(cnpj) == 14 else canonical,
                        root,
                        name,
                        canonical,
                        role,
                        cat,
                        trail,
                        1 if is_neg else 0,
                        0.90,
                        snippet[:300],
                        "REVERSE_BRACC_LINK",
                    ),
                )
                newly_linked += 1

    if newly_linked > 0:
        conn.commit()

    return newly_linked
