"""Sanity Auditor and Self-Healing Engine (B11 Invariants)."""

import json
import sqlite3
from typing import Dict, Any, List, Optional
from pathlib import Path

from .table_extractor import extract_whitespace_aligned_table, RE_TABLE_MENTION
from .validators import (
    RE_COMPANY_BY_PREFIX,
    RE_COMPANY_BY_SUFFIX,
    RE_CNPJ_RAW,
    parse_monetary_amount,
    canonicalize_company_name,
    clean_company_raw_name,
    classify_context_forensic,
)


def audit_and_self_heal_report(
    conn: sqlite3.Connection,
    report_id: int,
    pdf_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """
    Runs forensic invariant checks on a processed report and triggers self-healing:
    1. PHANTOM_TABLE: Page text declares a table ('Tabela X - ...' or 'Tabela X a seguir:')
       but 0 tables were extracted on that page (or immediately following page).
    2. SILENT_EXAM_SECTION: Section RESULTADOS_EXAMES mentions R$ or irregularity but 0 entities extracted.
    3. Calculates quality_score (0-100) and writes quality_warnings_json to reports table.
    """
    cursor = conn.cursor()

    rep = cursor.execute(
        "SELECT id, file_format, scanned_page_count, ocr_applied, executive_summary FROM reports WHERE id = ?",
        (report_id,),
    ).fetchone()
    if not rep:
        return {"error": "Report not found"}

    file_format = rep["file_format"]
    scanned_count = rep["scanned_page_count"] or 0
    ocr_applied = rep["ocr_applied"] or 0
    exec_summary = rep["executive_summary"] or ""

    warnings: List[Dict[str, Any]] = []
    self_healed = 0
    quality_score = 100

    # -----------------------------------------------------------------------
    # Invariant 1: Check for Phantom Tables across pages
    # -----------------------------------------------------------------------
    pages = cursor.execute(
        "SELECT page_number, is_toc_page, table_count, mentions_table_in_text, page_text, is_scanned FROM report_pages WHERE report_id = ?",
        (report_id,),
    ).fetchall()
    existing_table_pages = {
        r["page_number"]
        for r in cursor.execute(
            "SELECT DISTINCT page_number FROM report_tables WHERE report_id = ?",
            (report_id,),
        ).fetchall()
    }

    for p in pages:
        if p["is_toc_page"]:
            continue
        p_num = p["page_number"]
        mentions_table = p["mentions_table_in_text"] or 0
        p_text = p["page_text"] or ""

        if mentions_table or RE_TABLE_MENTION.search(p_text):
            # Check existing tables on this page or immediately following page (when intro is at bottom of page N)
            has_nearby_table = (p_num in existing_table_pages) or ((p_num + 1) in existing_table_pages)

            if not has_nearby_table:
                recovered = extract_whitespace_aligned_table(p_text)
                if recovered:
                    cursor.execute(
                        """
                        INSERT INTO report_tables (
                            report_id, page_number, page_end, table_index, extraction_strategy,
                            unit_multiplier, caption, row_count, col_count, headers_json,
                            rows_json, max_monetary_brl, sum_monetary_brl, has_cnpj
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            report_id,
                            p_num,
                            p_num,
                            1,
                            recovered["extraction_strategy"],
                            recovered["unit_multiplier"],
                            recovered["caption"],
                            recovered["row_count"],
                            recovered["col_count"],
                            json.dumps(recovered["headers"], ensure_ascii=False),
                            json.dumps(recovered["rows"], ensure_ascii=False),
                            recovered["max_monetary_brl"],
                            recovered["sum_monetary_brl"],
                            recovered["has_cnpj"],
                        ),
                    )
                    cursor.execute(
                        "UPDATE report_pages SET table_count = table_count + 1 WHERE report_id = ? AND page_number = ?",
                        (report_id, p_num),
                    )
                    self_healed = 1
                    warnings.append({
                        "type": "PHANTOM_TABLE_HEALED",
                        "page": p_num,
                        "details": "Tabela recuperada com sucesso via fallback de alinhamento.",
                    })
                else:
                    warnings.append({
                        "type": "PHANTOM_TABLE_UNRESOLVED",
                        "page": p_num,
                        "details": "Texto declara tabela mas nenhuma estrutura tabular pôde ser recuperada.",
                    })

    # -----------------------------------------------------------------------
    # Invariant 2: Check for Silent Exam Section (Irregularity mentioned with R$ but 0 entities)
    # -----------------------------------------------------------------------
    entity_count = cursor.execute(
        "SELECT COUNT(*) as c FROM report_entities WHERE report_id = ?",
        (report_id,),
    ).fetchone()["c"]

    exam_sections = cursor.execute(
        "SELECT page_start, page_end, content_text FROM report_sections WHERE report_id = ? AND section_type = 'RESULTADOS_EXAMES'",
        (report_id,),
    ).fetchall()

    has_financial_finding = False
    for sec in exam_sections:
        c_text = sec["content_text"]
        if "R$" in c_text or "irregularidade" in c_text.lower() or "sobrepreço" in c_text.lower():
            has_financial_finding = True
            break

    if (has_financial_finding or len(exec_summary) > 300) and entity_count == 0:
        recovered_entities = 0
        for sec in exam_sections:
            c_text = sec["content_text"]
            p_start = sec["page_start"]

            for m in RE_COMPANY_BY_PREFIX.finditer(c_text):
                comp_name = clean_company_raw_name(m.group(0).strip())
                if not comp_name:
                    continue
                canon = canonicalize_company_name(comp_name)
                role, cat, trail, is_neg = classify_context_forensic(
                    c_text[max(0, m.start() - 100): m.end() + 100], "RESULTADOS_EXAMES"
                )
                cursor.execute(
                    """
                    INSERT INTO report_entities (
                        report_id, page_number, section_type, entity_type, raw_value,
                        normalized_value, cnpj_root, entity_name, canonical_name,
                        entity_role, infraction_category, bracc_trail_group, is_negated,
                        confidence_score, source_origin
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report_id, p_start, "RESULTADOS_EXAMES", "RAZAO_SOCIAL",
                        comp_name, canon, None, comp_name, canon,
                        role, cat, trail, 1 if is_neg else 0, 0.80, "SANITY_SECONDARY_SCAN"
                    ),
                )
                recovered_entities += 1

        if recovered_entities > 0:
            self_healed = 1
            warnings.append({
                "type": "SILENT_EXAM_HEALED",
                "details": f"Recuperadas {recovered_entities} entidades via varredura heurística secundária.",
            })
        else:
            warnings.append({
                "type": "SILENT_EXAM_SECTION",
                "details": "Seção de exames cita valores/irregularidades mas nenhuma entidade foi encontrada.",
            })

    # -----------------------------------------------------------------------
    # Invariant 3: Calculate Quality Score (0 - 100)
    # -----------------------------------------------------------------------
    if file_format == "METADATA_ONLY":
        quality_score = 70
    elif scanned_count > 0:
        if ocr_applied:
            quality_score = 90
        else:
            quality_score = 50

    total_tables = cursor.execute(
        "SELECT COUNT(*) as c FROM report_tables WHERE report_id = ?",
        (report_id,),
    ).fetchone()["c"]

    total_entities = cursor.execute(
        "SELECT COUNT(*) as c FROM report_entities WHERE report_id = ?",
        (report_id,),
    ).fetchone()["c"]

    unresolved_count = sum(1 for w in warnings if w["type"] == "PHANTOM_TABLE_UNRESOLVED")
    if unresolved_count > 0:
        if total_tables > 0:
            phantom_penalty = min(15, unresolved_count * 2)
        else:
            phantom_penalty = min(30, unresolved_count * 8)
        quality_score = max(0, min(100, quality_score - phantom_penalty))

    if any(w["type"] == "SILENT_EXAM_SECTION" for w in warnings):
        quality_score = max(0, quality_score - 10)

    cursor.execute(
        """
        UPDATE reports
        SET table_count = ?,
            entity_count = ?,
            quality_score = ?,
            quality_warnings_json = ?,
            self_healed = ?
        WHERE id = ?
        """,
        (
            total_tables,
            total_entities,
            quality_score,
            json.dumps(warnings, ensure_ascii=False),
            self_healed,
            report_id,
        ),
    )
    conn.commit()

    return {
        "quality_score": quality_score,
        "warnings": warnings,
        "self_healed": self_healed,
        "total_tables": total_tables,
        "total_entities": total_entities,
    }
