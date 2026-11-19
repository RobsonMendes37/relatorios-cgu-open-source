"""FastAPI application for CGU Lakehouse."""

import json
from pathlib import Path
from typing import List, Optional, Dict, Any
from fastapi import FastAPI, HTTPException, Query, Depends
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from ..database.db import get_connection
from ..parsers.validators import canonicalize_company_name, extract_cnpj_info
from ..parsers.embeddings import hybrid_search
from ..parsers.reverse_linker import run_reverse_entity_linking

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"

app = FastAPI(
    title="CGU Audit Lakehouse API",
    description="Palantir-grade Forensic Lakehouse for 17,659+ CGU audit reports.",
    version="4.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Pydantic Models
# ---------------------------------------------------------------------------

class VendorInput(BaseModel):
    cnpj: Optional[str] = None
    name: Optional[str] = None
    contract_number: Optional[str] = None


class CrossCheckRequest(BaseModel):
    vendors: List[VendorInput]
    enable_reverse_fts: bool = True


class HybridSearchRequest(BaseModel):
    query: str
    limit: int = Field(default=10, ge=1, le=100)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def get_portal():
    """Serves the forensic web portal."""
    if INDEX_HTML.exists():
        return FileResponse(INDEX_HTML)
    return HTMLResponse("<html><body><h1>CGU Audit Lakehouse</h1></body></html>")


@app.get("/api/v1/health")
def health_check():
    return {"status": "healthy", "version": "4.0.0"}


@app.get("/api/v1/stats")
def get_stats():
    conn = get_connection()
    cursor = conn.cursor()

    total_reports = cursor.execute("SELECT COUNT(*) as c FROM reports").fetchone()["c"]
    indexed_reports = cursor.execute("SELECT COUNT(*) as c FROM reports WHERE status = 'INDEXED'").fetchone()["c"]
    total_entities = cursor.execute("SELECT COUNT(*) as c FROM report_entities").fetchone()["c"]
    total_tables = cursor.execute("SELECT COUNT(*) as c FROM report_tables").fetchone()["c"]
    self_healed_count = cursor.execute("SELECT COUNT(*) as c FROM reports WHERE self_healed = 1").fetchone()["c"]
    avg_quality = cursor.execute("SELECT AVG(quality_score) as a FROM reports WHERE status = 'INDEXED'").fetchone()["a"] or 100.0

    conn.close()
    return {
        "total_reports": total_reports,
        "indexed_reports": indexed_reports,
        "total_entities": total_entities,
        "total_tables": total_tables,
        "self_healed_reports": self_healed_count,
        "average_quality_score": round(avg_quality, 1),
    }


@app.get("/api/v1/reports")
def list_reports(
    status: Optional[str] = None,
    year: Optional[int] = None,
    uf: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    conn = get_connection()
    cursor = conn.cursor()

    clauses = []
    params = []

    if status:
        clauses.append("status = ?")
        params.append(status)
    if year:
        clauses.append("published_year = ?")
        params.append(year)
    if uf:
        clauses.append("uf = ?")
        params.append(uf.upper())
    if q:
        clauses.append("(title LIKE ? OR audited_unit LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"""
        SELECT id, external_number, title, audited_unit, uf, published_date,
               published_year, page_count, table_count, entity_count,
               quality_score, self_healed, status
        FROM reports
        {where_sql}
        ORDER BY id DESC
        LIMIT ? OFFSET ?
    """
    params.extend([limit, offset])

    rows = cursor.execute(query, params).fetchall()
    conn.close()
    return {"data": [dict(r) for r in rows], "count": len(rows), "offset": offset, "limit": limit}


@app.get("/api/v1/reports/{report_id}")
def get_report_detail(report_id: int):
    conn = get_connection()
    cursor = conn.cursor()

    rep = cursor.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if not rep:
        conn.close()
        raise HTTPException(status_code=404, detail="Report not found")

    pages = cursor.execute(
        "SELECT page_number, section_type, is_toc_page, table_count, char_count, is_scanned, ocr_source FROM report_pages WHERE report_id = ? ORDER BY page_number",
        (report_id,),
    ).fetchall()

    sections = cursor.execute(
        "SELECT section_order, section_type, section_title, page_start, page_end, token_estimate FROM report_sections WHERE report_id = ? ORDER BY section_order",
        (report_id,),
    ).fetchall()

    tables = cursor.execute(
        "SELECT id, page_number, page_end, extraction_strategy, unit_multiplier, caption, row_count, col_count, headers_json, rows_json, max_monetary_brl, sum_monetary_brl, has_cnpj FROM report_tables WHERE report_id = ?",
        (report_id,),
    ).fetchall()

    entities = cursor.execute(
        "SELECT id, page_number, section_type, entity_type, raw_value, normalized_value, cnpj_root, entity_name, canonical_name, entity_role, infraction_category, bracc_trail_group, is_negated, monetary_amount_brl, confidence_score, context_snippet, source_origin FROM report_entities WHERE report_id = ?",
        (report_id,),
    ).fetchall()

    conn.close()

    parsed_tables = []
    for t in tables:
        t_dict = dict(t)
        t_dict["headers"] = json.loads(t["headers_json"])
        t_dict["rows"] = json.loads(t["rows_json"])
        parsed_tables.append(t_dict)

    rep_dict = dict(rep)
    rep_dict["quality_warnings"] = json.loads(rep["quality_warnings_json"] or "[]")

    return {
        "report": rep_dict,
        "pages": [dict(p) for p in pages],
        "sections": [dict(s) for s in sections],
        "tables": parsed_tables,
        "entities": [dict(e) for e in entities],
    }


@app.get("/api/v1/reports/{report_id}/markdown")
def get_report_markdown(report_id: int):
    """Returns the structured forensic Markdown transcription of the report."""
    conn = get_connection()
    cursor = conn.cursor()
    rep = cursor.execute(
        "SELECT id, external_number, title, audited_unit, uf, published_date, quality_score, full_markdown FROM reports WHERE id = ?",
        (report_id,),
    ).fetchone()
    if not rep:
        conn.close()
        raise HTTPException(status_code=404, detail="Report not found")

    sections = cursor.execute(
        "SELECT section_order, section_type, section_title, page_start, page_end, clean_markdown FROM report_sections WHERE report_id = ? ORDER BY section_order",
        (report_id,),
    ).fetchall()
    conn.close()

    return {
        "report_id": rep["id"],
        "title": rep["title"],
        "audited_unit": rep["audited_unit"],
        "quality_score": rep["quality_score"],
        "full_markdown": rep["full_markdown"] or "",
        "sections": [dict(s) for s in sections],
    }


@app.get("/api/v1/companies")
def list_company_findings(limit: int = Query(default=50, ge=1, le=500)):
    """Returns consolidated companies and fraud typologies across all indexed reports."""
    conn = get_connection()
    cursor = conn.cursor()
    rows = cursor.execute(
        """
        SELECT
            COALESCE(e.cnpj_root, e.canonical_name) AS company_key,
            MAX(CASE WHEN e.entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE') THEN e.normalized_value END) AS cnpj,
            e.cnpj_root,
            MAX(e.entity_name) AS entity_name,
            MAX(e.canonical_name) AS canonical_name,
            COUNT(DISTINCT e.report_id) AS reports_count,
            SUM(CASE WHEN e.entity_role = 'ALVO_ACHADO' AND e.is_negated = 0 THEN 1 ELSE 0 END) AS findings_count,
            GROUP_CONCAT(DISTINCT e.infraction_category) AS fraud_typologies,
            GROUP_CONCAT(DISTINCT e.bracc_trail_group) AS bracc_trails,
            ROUND(MAX(e.monetary_amount_brl), 2) AS max_monetary_brl
        FROM report_entities e
        WHERE e.entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE', 'RAZAO_SOCIAL')
        GROUP BY COALESCE(e.cnpj_root, e.canonical_name)
        ORDER BY findings_count DESC, reports_count DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()
    return {"data": [dict(r) for r in rows], "count": len(rows)}


@app.post("/api/v1/search/hybrid")
def search_hybrid(req: HybridSearchRequest):
    conn = get_connection()
    results = hybrid_search(conn, req.query, limit=req.limit)
    conn.close()
    return {"query": req.query, "results": results}


@app.post("/api/v1/forensic/cross-check")
def forensic_cross_check(req: CrossCheckRequest):
    """
    Simultaneously executes cross-check on 4 layers:
    1. MATCH_1_CNPJ_EXACT (14 digits)
    2. MATCH_2_CNPJ_ROOT_8 (8 digits) -> Matches branches and auditor typos
    3. MATCH_3_CANONICAL_NAME (Canonical Corporate Name)
    4. MATCH_4_REVERSE_FTS_AND_CONTRACT (FTS5 Reverse linking + Contract matches)
    """
    conn = get_connection()
    cursor = conn.cursor()

    # Step 1: If reverse FTS is enabled, run on-demand linker for incoming vendors
    if req.enable_reverse_fts:
        vendors_payload = [{"cnpj": v.cnpj or "", "name": v.name or ""} for v in req.vendors if v.name]
        run_reverse_entity_linking(conn, vendors_payload)

    matches_result = []

    for v in req.vendors:
        vendor_matches = []
        raw_cnpj = (v.cnpj or "").replace(".", "").replace("/", "").replace("-", "").strip()
        v_name = v.name or ""
        v_contract = v.contract_number or ""
        canonical = canonicalize_company_name(v_name) if v_name else ""
        cnpj_root = raw_cnpj[:8] if len(raw_cnpj) >= 8 else ""

        # -------------------------------------------------------------------
        # Layer 1: MATCH_1_CNPJ_EXACT (14 digits exact)
        # -------------------------------------------------------------------
        if len(raw_cnpj) == 14:
            exact_rows = cursor.execute(
                """
                SELECT e.*, r.title, r.audited_unit, r.published_year
                FROM report_entities e
                JOIN reports r ON r.id = e.report_id
                WHERE e.normalized_value = ? AND e.entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE')
                """,
                (raw_cnpj,),
            ).fetchall()
            for r in exact_rows:
                vendor_matches.append({
                    "match_layer": "MATCH_1_CNPJ_EXACT",
                    "report_id": r["report_id"],
                    "report_title": r["title"],
                    "audited_unit": r["audited_unit"],
                    "year": r["published_year"],
                    "page_number": r["page_number"],
                    "entity_role": r["entity_role"],
                    "infraction_category": r["infraction_category"],
                    "bracc_trail_group": r["bracc_trail_group"],
                    "is_negated": bool(r["is_negated"]),
                    "snippet": r["context_snippet"],
                    "matched_value": r["normalized_value"],
                })

        # -------------------------------------------------------------------
        # Layer 2: MATCH_2_CNPJ_ROOT_8 (8 first digits)
        # -------------------------------------------------------------------
        if cnpj_root and not vendor_matches:
            root_rows = cursor.execute(
                """
                SELECT e.*, r.title, r.audited_unit, r.published_year
                FROM report_entities e
                JOIN reports r ON r.id = e.report_id
                WHERE e.cnpj_root = ? AND e.normalized_value != ?
                """,
                (cnpj_root, raw_cnpj),
            ).fetchall()
            for r in root_rows:
                vendor_matches.append({
                    "match_layer": "MATCH_2_CNPJ_ROOT_8",
                    "report_id": r["report_id"],
                    "report_title": r["title"],
                    "audited_unit": r["audited_unit"],
                    "year": r["published_year"],
                    "page_number": r["page_number"],
                    "entity_role": r["entity_role"],
                    "infraction_category": r["infraction_category"],
                    "bracc_trail_group": r["bracc_trail_group"],
                    "is_negated": bool(r["is_negated"]),
                    "snippet": r["context_snippet"],
                    "matched_value": f"Root Match: {r['cnpj_root']} (Divergent/Branch {r['normalized_value']})",
                })

        # -------------------------------------------------------------------
        # Layer 3: MATCH_3_CANONICAL_NAME (Canonical Corporate Name)
        # -------------------------------------------------------------------
        if canonical and not vendor_matches:
            canon_rows = cursor.execute(
                """
                SELECT e.*, r.title, r.audited_unit, r.published_year
                FROM report_entities e
                JOIN reports r ON r.id = e.report_id
                WHERE e.canonical_name = ?
                """,
                (canonical,),
            ).fetchall()
            for r in canon_rows:
                vendor_matches.append({
                    "match_layer": "MATCH_3_CANONICAL_NAME",
                    "report_id": r["report_id"],
                    "report_title": r["title"],
                    "audited_unit": r["audited_unit"],
                    "year": r["published_year"],
                    "page_number": r["page_number"],
                    "entity_role": r["entity_role"],
                    "infraction_category": r["infraction_category"],
                    "bracc_trail_group": r["bracc_trail_group"],
                    "is_negated": bool(r["is_negated"]),
                    "snippet": r["context_snippet"],
                    "matched_value": r["canonical_name"],
                })

        # -------------------------------------------------------------------
        # Layer 4: MATCH_4_REVERSE_FTS_AND_CONTRACT (Reverse FTS + Contract)
        # -------------------------------------------------------------------
        if not vendor_matches:
            # Check contract number match
            if v_contract:
                contract_rows = cursor.execute(
                    """
                    SELECT e.*, r.title, r.audited_unit, r.published_year
                    FROM report_entities e
                    JOIN reports r ON r.id = e.report_id
                    WHERE e.entity_type IN ('CONTRATO', 'PREGAO', 'PROCESSO_SEI', 'CONVENIO') AND (e.normalized_value LIKE ? OR e.raw_value LIKE ?)
                    """,
                    (f"%{v_contract}%", f"%{v_contract}%"),
                ).fetchall()
                for r in contract_rows:
                    vendor_matches.append({
                        "match_layer": "MATCH_4_REVERSE_FTS_AND_CONTRACT",
                        "report_id": r["report_id"],
                        "report_title": r["title"],
                        "audited_unit": r["audited_unit"],
                        "year": r["published_year"],
                        "page_number": r["page_number"],
                        "entity_role": r["entity_role"],
                        "infraction_category": r["infraction_category"],
                        "bracc_trail_group": r["bracc_trail_group"],
                        "is_negated": bool(r["is_negated"]),
                        "snippet": r["context_snippet"],
                        "matched_value": f"Contract instrument: {r['normalized_value']}",
                    })

        matches_result.append({
            "vendor": {
                "cnpj": v.cnpj,
                "name": v.name,
                "contract_number": v.contract_number,
            },
            "match_count": len(vendor_matches),
            "matches": vendor_matches,
        })

    conn.close()
    return {"results": matches_result, "total_vendors_queried": len(req.vendors)}
