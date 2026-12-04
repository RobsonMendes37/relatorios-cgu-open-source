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
    prompt_version: Optional[str] = None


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

    llm_reports = cursor.execute("SELECT COUNT(DISTINCT report_id) as c FROM report_llm_extractions").fetchone()["c"]
    llm_entities = cursor.execute("SELECT COUNT(*) as c FROM entity_llm_judgments").fetchone()["c"]
    llm_targets = cursor.execute(
        "SELECT COUNT(*) as c FROM entity_llm_judgments WHERE entity_role_llm = 'ALVO_IRREGULARIDADE_CONFIRMADA' AND cgu_status = 'CONFIRMADA'"
    ).fetchone()["c"]
    llm_collusive = cursor.execute(
        "SELECT COUNT(*) as c FROM entity_llm_judgments WHERE entity_role_llm = 'PARTICIPANTE_CONLUIO_COTACAO' AND cgu_status = 'CONFIRMADA'"
    ).fetchone()["c"]
    llm_quotes_ok = cursor.execute(
        "SELECT COUNT(*) as c FROM entity_llm_judgments WHERE quote_verified = 1"
    ).fetchone()["c"]
    prompt_versions = [
        r["prompt_version"]
        for r in cursor.execute("SELECT DISTINCT prompt_version FROM entity_llm_judgments ORDER BY prompt_version DESC").fetchall()
    ]

    v53_row = cursor.execute(
        """
        SELECT
            COUNT(*) AS classified_entities,
            SUM(CASE WHEN v53_role = 'ALVO_ACHADO' THEN 1 ELSE 0 END) AS confirmed_targets,
            SUM(CASE WHEN v53_role = 'FORNECEDOR_COTACAO_REFERENCIA' THEN 1 ELSE 0 END) AS benign_quotes_filtered,
            SUM(CASE WHEN v53_role = 'EMITENTE_ATESTADO' THEN 1 ELSE 0 END) AS cert_issuers_filtered,
            SUM(CASE WHEN v53_role = 'ORGAO_PUBLICO' THEN 1 ELSE 0 END) AS public_organs_filtered,
            SUM(v53_coref_promoted) AS coref_promoted,
            SUM(v53_name_repaired) AS names_repaired
        FROM entity_deterministic_v53
        """
    ).fetchone()

    conn.close()
    return {
        "total_reports": total_reports,
        "indexed_reports": indexed_reports,
        "total_entities": total_entities,
        "total_tables": total_tables,
        "self_healed_reports": self_healed_count,
        "average_quality_score": round(avg_quality, 1),
        "deterministic_v53": {
            "classified_entities": int(v53_row["classified_entities"] or 0),
            "confirmed_targets": int(v53_row["confirmed_targets"] or 0),
            "benign_quotes_filtered": int(v53_row["benign_quotes_filtered"] or 0),
            "cert_issuers_filtered": int(v53_row["cert_issuers_filtered"] or 0),
            "public_organs_filtered": int(v53_row["public_organs_filtered"] or 0),
            "coref_promoted": int(v53_row["coref_promoted"] or 0),
            "names_repaired": int(v53_row["names_repaired"] or 0),
        },
        "llm_enrichment": {
            "enriched_reports": llm_reports,
            "judged_entities": llm_entities,
            "confirmed_targets": llm_targets,
            "collusive_quote_participants": llm_collusive,
            "quotes_verified": llm_quotes_ok,
            "prompt_versions": prompt_versions,
        },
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

    llm_ext_rows = cursor.execute(
        """
        SELECT prompt_version, model_id, key_alias, has_confirmed_irregularity, report_severity,
               executive_summary_forensic, findings_json, entities_json, recommendations_json,
               latency_ms, status, created_at
        FROM report_llm_extractions
        WHERE report_id = ?
        ORDER BY prompt_version DESC
        """,
        (report_id,),
    ).fetchall()

    llm_judg_rows = cursor.execute(
        """
        SELECT cnpj, prompt_version, entity_name, triage_model_id, judge_model_id,
               entity_role_llm, typologies_json, cgu_status, damage_brl, literal_quote,
               quote_verified, confidence, judge_reviewed, judge_overrode, judge_rationale,
               bracc_aligned_trails_json, created_at
        FROM entity_llm_judgments
        WHERE report_id = ?
        ORDER BY prompt_version DESC, cnpj ASC
        """,
        (report_id,),
    ).fetchall()

    conn.close()

    parsed_tables = []
    for t in tables:
        t_dict = dict(t)
        t_dict["headers"] = json.loads(t["headers_json"])
        t_dict["rows"] = json.loads(t["rows_json"])
        parsed_tables.append(t_dict)

    llm_extractions = []
    for ext in llm_ext_rows:
        ed = dict(ext)
        ed["findings"] = json.loads(ext["findings_json"] or "[]")
        ed["entities_cited"] = json.loads(ext["entities_json"] or "[]")
        ed["recommendations"] = json.loads(ext["recommendations_json"] or "[]")
        llm_extractions.append(ed)

    llm_judgments = []
    for j in llm_judg_rows:
        jd = dict(j)
        jd["typologies"] = json.loads(j["typologies_json"] or "[]")
        jd["bracc_aligned_trails"] = json.loads(j["bracc_aligned_trails_json"] or "[]")
        jd["quote_verified"] = bool(j["quote_verified"])
        jd["judge_reviewed"] = bool(j["judge_reviewed"])
        jd["judge_overrode"] = bool(j["judge_overrode"])
        llm_judgments.append(jd)

    rep_dict = dict(rep)
    rep_dict["quality_warnings"] = json.loads(rep["quality_warnings_json"] or "[]")

    return {
        "report": rep_dict,
        "pages": [dict(p) for p in pages],
        "sections": [dict(s) for s in sections],
        "tables": parsed_tables,
        "entities": [dict(e) for e in entities],
        "llm_extractions": llm_extractions,
        "llm_judgments": llm_judgments,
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


def _fetch_llm_judgment_for_match(
    cursor,
    report_id: int,
    cnpj_digits: Optional[str],
    prompt_version: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    digits = "".join(ch for ch in (cnpj_digits or "") if ch.isdigit())
    if len(digits) != 14:
        return None
    if prompt_version:
        row = cursor.execute(
            """
            SELECT cnpj, prompt_version, entity_name, triage_model_id, judge_model_id,
                   entity_role_llm, typologies_json, cgu_status, damage_brl, literal_quote,
                   quote_verified, confidence, judge_reviewed, judge_overrode, judge_rationale,
                   bracc_aligned_trails_json
            FROM entity_llm_judgments
            WHERE report_id = ? AND cnpj = ? AND prompt_version = ?
            """,
            (report_id, digits, prompt_version),
        ).fetchone()
    else:
        row = cursor.execute(
            """
            SELECT cnpj, prompt_version, entity_name, triage_model_id, judge_model_id,
                   entity_role_llm, typologies_json, cgu_status, damage_brl, literal_quote,
                   quote_verified, confidence, judge_reviewed, judge_overrode, judge_rationale,
                   bracc_aligned_trails_json
            FROM entity_llm_judgments
            WHERE report_id = ? AND cnpj = ?
            ORDER BY prompt_version DESC
            LIMIT 1
            """,
            (report_id, digits),
        ).fetchone()
    if not row:
        return None
    out = dict(row)
    out["typologies"] = json.loads(row["typologies_json"] or "[]")
    out["bracc_aligned_trails"] = json.loads(row["bracc_aligned_trails_json"] or "[]")
    out["quote_verified"] = bool(row["quote_verified"])
    out["judge_reviewed"] = bool(row["judge_reviewed"])
    out["judge_overrode"] = bool(row["judge_overrode"])
    return out


@app.get("/api/v1/llm/targets")
def list_llm_confirmed_targets(
    cnpj: Optional[str] = None,
    uf: Optional[str] = None,
    year: Optional[int] = None,
    role: Optional[str] = None,
    prompt_version: Optional[str] = None,
    quote_verified_only: bool = False,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """Exports LLM-verified fraud/irregularity targets from v_llm_confirmed_targets for external consumers and BR-ACC Audit."""
    conn = get_connection()
    cursor = conn.cursor()

    clauses = []
    params: List[Any] = []
    if cnpj:
        clean_c = "".join(ch for ch in cnpj if ch.isdigit())
        if len(clean_c) == 14:
            clauses.append("cnpj = ?")
            params.append(clean_c)
        elif len(clean_c) >= 8:
            clauses.append(" substr(cnpj, 1, 8) = ?")
            params.append(clean_c[:8])
    if uf:
        clauses.append("uf = ?")
        params.append(uf.upper())
    if year:
        clauses.append("published_year = ?")
        params.append(year)
    if role:
        clauses.append("entity_role_llm = ?")
        params.append(role.upper())
    if prompt_version:
        clauses.append("prompt_version = ?")
        params.append(prompt_version)
    if quote_verified_only:
        clauses.append("quote_verified = 1")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = cursor.execute(
        f"""
        SELECT *
        FROM v_llm_confirmed_targets
        {where_sql}
        ORDER BY damage_brl DESC, report_id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()
    conn.close()

    items = []
    for r in rows:
        d = dict(r)
        d["typologies"] = json.loads(r["typologies_json"] or "[]")
        d["bracc_aligned_trails"] = json.loads(r["bracc_aligned_trails_json"] or "[]")
        d["quote_verified"] = bool(r["quote_verified"])
        d["judge_reviewed"] = bool(r["judge_reviewed"])
        d["judge_overrode"] = bool(r["judge_overrode"])
        items.append(d)

    return {"data": items, "count": len(items), "offset": offset, "limit": limit}


@app.get("/api/v1/llm/company/{cnpj:path}")
def get_hybrid_company_dossier(cnpj: str, prompt_version: Optional[str] = None):
    """Returns the complete hybrid (Deterministic v5.2 + LLM v2.2) CGU audit dossier for a CNPJ or 8-digit root."""
    clean_digits = "".join(ch for ch in (cnpj or "") if ch.isdigit())
    if len(clean_digits) < 8:
        raise HTTPException(status_code=400, detail="Provide a valid 14-digit CNPJ or 8-digit CNPJ root.")
    root8 = clean_digits[:8]

    conn = get_connection()
    cursor = conn.cursor()

    det_rows = cursor.execute(
        """
        SELECT e.report_id, e.page_number, e.section_type, e.normalized_value, e.entity_name,
               e.entity_role, e.infraction_category, e.bracc_trail_group, e.is_negated,
               e.monetary_amount_brl, e.context_snippet, r.title, r.service_type,
               r.audited_unit, r.uf, r.published_date, r.published_year
        FROM report_entities e
        JOIN reports r ON r.id = e.report_id
        WHERE e.cnpj_root = ? OR e.normalized_value = ?
        ORDER BY r.published_year DESC, e.report_id DESC, e.page_number ASC
        """,
        (root8, clean_digits),
    ).fetchall()

    pv_clause = "AND j.prompt_version = ?" if prompt_version else ""
    pv_params = (root8, clean_digits, prompt_version) if prompt_version else (root8, clean_digits)
    llm_rows = cursor.execute(
        f"""
        SELECT j.*, r.title, r.service_type, r.audited_unit, r.uf, r.published_date, r.published_year
        FROM entity_llm_judgments j
        JOIN reports r ON r.id = j.report_id
        WHERE (substr(j.cnpj, 1, 8) = ? OR j.cnpj = ?)
          {pv_clause}
        ORDER BY j.prompt_version DESC, j.damage_brl DESC, j.report_id DESC
        """,
        pv_params,
    ).fetchall()

    v53_rows = cursor.execute(
        """
        SELECT v.*, r.title, r.service_type, r.audited_unit, r.uf, r.published_date, r.published_year
        FROM entity_deterministic_v53 v
        JOIN reports r ON r.id = v.report_id
        WHERE v.cnpj_root = ? OR v.cnpj = ?
        ORDER BY r.published_year DESC, v.report_id DESC
        """,
        (root8, clean_digits),
    ).fetchall()
    conn.close()

    v53_items = []
    for vr in v53_rows:
        vd = dict(vr)
        vd["v53_rule_trace"] = json.loads(vr["v53_rule_trace_json"] or "[]")
        vd["v53_coref_promoted"] = bool(vr["v53_coref_promoted"])
        vd["v53_name_repaired"] = bool(vr["v53_name_repaired"])
        v53_items.append(vd)

    llm_items = []
    aligned_trails = set()
    confirmed_cnt = 0
    collusive_cnt = 0
    benign_quote_cnt = 0
    max_damage = 0.0
    for r in llm_rows:
        d = dict(r)
        d["typologies"] = json.loads(r["typologies_json"] or "[]")
        trails = json.loads(r["bracc_aligned_trails_json"] or "[]")
        d["bracc_aligned_trails"] = trails
        aligned_trails.update(trails)
        d["quote_verified"] = bool(r["quote_verified"])
        d["judge_reviewed"] = bool(r["judge_reviewed"])
        d["judge_overrode"] = bool(r["judge_overrode"])
        if r["entity_role_llm"] == "ALVO_IRREGULARIDADE_CONFIRMADA" and r["cgu_status"] == "CONFIRMADA":
            confirmed_cnt += 1
        elif r["entity_role_llm"] == "PARTICIPANTE_CONLUIO_COTACAO" and r["cgu_status"] == "CONFIRMADA":
            collusive_cnt += 1
        elif r["entity_role_llm"] == "FORNECEDOR_COTACAO_REFERENCIA":
            benign_quote_cnt += 1
        max_damage = max(max_damage, float(r["damage_brl"] or 0.0))
        llm_items.append(d)

    return {
        "queried_cnpj": clean_digits,
        "cnpj_root": root8,
        "summary": {
            "deterministic_occurrences": len(det_rows),
            "llm_judgments_count": len(llm_items),
            "llm_confirmed_targets_count": confirmed_cnt,
            "llm_collusive_quotes_count": collusive_cnt,
            "llm_benign_quotes_count": benign_quote_cnt,
            "llm_max_damage_brl": round(max_damage, 2),
            "bracc_aligned_trails": sorted(aligned_trails),
        },
        "llm_judgments": llm_items,
        "deterministic_v53": v53_items,
        "deterministic_mentions": [dict(r) for r in det_rows],
    }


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

        llm_confirmed_for_vendor = 0
        for m in vendor_matches:
            cand_cnpj = raw_cnpj if len(raw_cnpj) == 14 else str(m.get("matched_value") or "")
            if "Branch " in cand_cnpj:
                cand_cnpj = cand_cnpj.split("Branch ")[-1].rstrip(")")
            llm_j = _fetch_llm_judgment_for_match(cursor, int(m["report_id"]), cand_cnpj, req.prompt_version)
            m["llm_judgment"] = llm_j
            if llm_j and llm_j.get("entity_role_llm") in (
                "ALVO_IRREGULARIDADE_CONFIRMADA",
                "PARTICIPANTE_CONLUIO_COTACAO",
            ) and llm_j.get("cgu_status") == "CONFIRMADA":
                llm_confirmed_for_vendor += 1

        matches_result.append({
            "vendor": {
                "cnpj": v.cnpj,
                "name": v.name,
                "contract_number": v.contract_number,
            },
            "match_count": len(vendor_matches),
            "llm_confirmed_targets_count": llm_confirmed_for_vendor,
            "matches": vendor_matches,
        })

    conn.close()
    return {"results": matches_result, "total_vendors_queried": len(req.vendors)}
