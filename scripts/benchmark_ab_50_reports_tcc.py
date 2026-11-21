#!/usr/bin/env python3
"""Comprehensive 4-Way Scientific Benchmark & Ablation for the TCC across 50 Stratified CGU Reports.

Compares on the exact same 50 reports (199 entities):
1. Deterministic v5.2 (Legacy Regex baseline)
2. Deterministic v5.3 (3 Non-AI Upgrades: quote/cert filter, pre-CNPJ public-organ guard, acronym coreference)
3. LLM v2.2 (Flash-Lite: gemini-3.5-flash-lite + gemini-3.1-flash-lite)
4. LLM v2.2-top (100% Top Flash Models in Digest + Triage + Adversarial Judge: gemini-3-flash-preview + gemini-3.6-flash)
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.cgu_lakehouse.database.db import get_connection

DEFAULT_50_REPORT_IDS = [
    2018452, 1811701, 2012274, 865256, 1977660, 860082, 2001175, 1809376, 1546830, 1526243,
    1511360, 1719123, 1555475, 1526245, 1511381, 1304966, 1142100, 1864036, 1774720, 1760957,
    1675062, 1675055, 1646449, 1632551, 1629935, 1580908, 1530712, 1529765, 1526246, 1488527,
    1136803, 1582723, 1540445, 1530705, 1526242, 1467450, 1134883, 1607371, 1533850, 1530700,
    1530153, 1497069, 1488525, 1355049, 1766823, 1622183, 1607407, 1734062, 1596880, 1531850,
]

TARGET_ROLES = {"ALVO_IRREGULARIDADE_CONFIRMADA", "PARTICIPANTE_CONLUIO_COTACAO"}


def _binary_metrics(preds: List[bool], truths: List[bool]) -> Dict[str, Any]:
    tp = sum(1 for p, t in zip(preds, truths) if p and t)
    fp = sum(1 for p, t in zip(preds, truths) if p and not t)
    fn = sum(1 for p, t in zip(preds, truths) if not p and t)
    tn = sum(1 for p, t in zip(preds, truths) if not p and not t)
    total = max(1, tp + fp + fn + tn)
    prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    spec = tn / (tn + fp) if (tn + fp) > 0 else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    acc = (tp + tn) / total
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "specificity": round(spec, 4),
        "f1": round(f1, 4),
        "accuracy": round(acc, 4),
    }


def _cohens_kappa(labels_a: List[Any], labels_b: List[Any]) -> float:
    n = len(labels_a)
    if n == 0:
        return 0.0
    po = sum(1 for a, b in zip(labels_a, labels_b) if a == b) / n
    ca = Counter(labels_a)
    cb = Counter(labels_b)
    all_cats = set(ca.keys()) | set(cb.keys())
    pe = sum((ca[c] / n) * (cb[c] / n) for c in all_cats)
    if abs(1.0 - pe) < 1e-9:
        return 1.0
    return round((po - pe) / (1.0 - pe), 4)


def run_benchmark(
    conn: sqlite3.Connection,
    report_ids: List[int],
    lite_version: str = "v2.2",
    top_version: str = "v2.2-top",
) -> Dict[str, Any]:
    placeholders = ",".join("?" for _ in report_ids)
    rows = conn.execute(
        f"""
        SELECT
            v.report_id,
            r.title,
            r.service_type,
            r.uf,
            r.published_year,
            v.cnpj,
            v.v52_entity_name,
            v.v53_entity_name,
            v.v52_role,
            v.v53_role,
            v.v53_infraction_category,
            v.v53_coref_promoted,
            v.v53_name_repaired,
            jl.entity_name AS lite_name,
            jl.triage_model_id AS lite_triage_model,
            jl.judge_model_id AS lite_judge_model,
            jl.entity_role_llm AS lite_role,
            jl.cgu_status AS lite_status,
            jl.damage_brl AS lite_damage,
            jl.literal_quote AS lite_quote,
            jl.quote_verified AS lite_qv,
            jl.confidence AS lite_conf,
            jl.judge_reviewed AS lite_jrev,
            jl.judge_overrode AS lite_jovr,
            jl.judge_rationale AS lite_jrat,
            jl.typologies_json AS lite_typologies,
            jt.entity_name AS top_name,
            jt.triage_model_id AS top_triage_model,
            jt.judge_model_id AS top_judge_model,
            jt.entity_role_llm AS top_role,
            jt.cgu_status AS top_status,
            jt.damage_brl AS top_damage,
            jt.literal_quote AS top_quote,
            jt.quote_verified AS top_qv,
            jt.confidence AS top_conf,
            jt.judge_reviewed AS top_jrev,
            jt.judge_overrode AS top_jovr,
            jt.judge_rationale AS top_jrat,
            jt.typologies_json AS top_typologies
        FROM entity_deterministic_v53 v
        JOIN reports r ON r.id = v.report_id
        JOIN entity_llm_judgments jl
          ON jl.report_id = v.report_id AND jl.cnpj = v.cnpj AND jl.prompt_version = ?
        JOIN entity_llm_judgments jt
          ON jt.report_id = v.report_id AND jt.cnpj = v.cnpj AND jt.prompt_version = ?
        WHERE v.report_id IN ({placeholders})
        ORDER BY v.report_id ASC, v.cnpj ASC
        """,
        (lite_version, top_version, *report_ids),
    ).fetchall()

    digest_rows = conn.execute(
        f"""
        SELECT
            dl.report_id,
            dl.model_id AS lite_digest_model,
            dl.has_confirmed_irregularity AS lite_has_irreg,
            dl.report_severity AS lite_severity,
            dl.latency_ms AS lite_latency_ms,
            dt.model_id AS top_digest_model,
            dt.has_confirmed_irregularity AS top_has_irreg,
            dt.report_severity AS top_severity,
            dt.latency_ms AS top_latency_ms
        FROM report_llm_extractions dl
        JOIN report_llm_extractions dt
          ON dt.report_id = dl.report_id AND dt.prompt_version = ?
        WHERE dl.prompt_version = ?
          AND dl.report_id IN ({placeholders})
        ORDER BY dl.report_id ASC
        """,
        (top_version, lite_version, *report_ids),
    ).fetchall()

    p_v52 = [r["v52_role"] == "ALVO_ACHADO" for r in rows]
    p_v53 = [r["v53_role"] == "ALVO_ACHADO" for r in rows]
    p_lite = [r["lite_role"] in TARGET_ROLES and r["lite_status"] == "CONFIRMADA" for r in rows]
    p_top = [r["top_role"] in TARGET_ROLES and r["top_status"] == "CONFIRMADA" for r in rows]

    p_lite_alvo_only = [r["lite_role"] == "ALVO_IRREGULARIDADE_CONFIRMADA" and r["lite_status"] == "CONFIRMADA" for r in rows]
    p_top_alvo_only = [r["top_role"] == "ALVO_IRREGULARIDADE_CONFIRMADA" and r["top_status"] == "CONFIRMADA" for r in rows]

    lite_roles = [r["lite_role"] for r in rows]
    top_roles = [r["top_role"] for r in rows]
    lite_statuses = [r["lite_status"] for r in rows]
    top_statuses = [r["top_status"] for r in rows]

    n_ent = max(1, len(rows))
    n_rep = max(1, len(digest_rows))

    bin_agree = sum(1 for a, b in zip(p_lite, p_top) if a == b) / n_ent
    role_agree = sum(1 for a, b in zip(lite_roles, top_roles) if a == b) / n_ent
    status_agree = sum(1 for a, b in zip(lite_statuses, top_statuses) if a == b) / n_ent
    sev_agree = sum(1 for d in digest_rows if d["lite_severity"] == d["top_severity"]) / n_rep

    disagreements = []
    for r, b_l, b_t in zip(rows, p_lite, p_top):
        if b_l != b_t or r["lite_role"] != r["top_role"]:
            disagreements.append({
                "report_id": r["report_id"],
                "service_type": r["service_type"],
                "cnpj": r["cnpj"],
                "entity_name": r["top_name"] or r["lite_name"] or r["v53_entity_name"],
                "v52_role": r["v52_role"],
                "v53_role": r["v53_role"],
                "lite_role": r["lite_role"],
                "lite_status": r["lite_status"],
                "top_role": r["top_role"],
                "top_status": r["top_status"],
                "binary_target_changed": b_l != b_t,
                "lite_quote": (r["lite_quote"] or "")[:180],
                "top_quote": (r["top_quote"] or "")[:180],
                "top_judge_rationale": (r["top_jrat"] or "")[:220],
            })

    full_v53_totals = dict(
        conn.execute(
            """
            SELECT
                COUNT(*) AS total_entities,
                COUNT(DISTINCT report_id) AS total_reports,
                SUM(CASE WHEN v53_role = 'ALVO_ACHADO' THEN 1 ELSE 0 END) AS alvo_achado,
                SUM(CASE WHEN v53_role = 'FORNECEDOR_COTACAO_REFERENCIA' THEN 1 ELSE 0 END) AS cotacao_referencia,
                SUM(CASE WHEN v53_role = 'EMITENTE_ATESTADO' THEN 1 ELSE 0 END) AS emitente_atestado,
                SUM(CASE WHEN v53_role = 'ORGAO_PUBLICO' THEN 1 ELSE 0 END) AS orgao_publico,
                SUM(CASE WHEN v53_role = 'AFASTADO_NEGACAO' THEN 1 ELSE 0 END) AS afastado_negacao,
                SUM(CASE WHEN v53_role = 'CITADO_EM_DEFESA' THEN 1 ELSE 0 END) AS citado_defesa,
                SUM(CASE WHEN v53_role = 'CONTEXTO_GERAL' THEN 1 ELSE 0 END) AS contexto_geral,
                SUM(v53_coref_promoted) AS coref_promoted,
                SUM(v53_name_repaired) AS names_repaired
            FROM entity_deterministic_v53
            """
        ).fetchone()
    )

    return {
        "sample_size": {
            "reports_matched": len({r["report_id"] for r in rows}),
            "digests_matched": len(digest_rows),
            "entities_matched": len(rows),
            "service_types": dict(Counter(r["service_type"] for r in rows)),
        },
        "ablation_vs_top_gold_standard": {
            "v5_2_vs_top": _binary_metrics(p_v52, p_top),
            "v5_3_vs_top": _binary_metrics(p_v53, p_top),
            "v2_2_lite_vs_top": _binary_metrics(p_lite, p_top),
            "v2_2_lite_vs_top_strict_alvo_only": _binary_metrics(p_lite_alvo_only, p_top_alvo_only),
        },
        "ablation_vs_lite_silver_standard": {
            "v5_2_vs_lite": _binary_metrics(p_v52, p_lite),
            "v5_3_vs_lite": _binary_metrics(p_v53, p_lite),
        },
        "inter_model_agreement_lite_vs_top": {
            "binary_target_agreement_pct": round(100.0 * bin_agree, 2),
            "binary_cohens_kappa": _cohens_kappa(p_lite, p_top),
            "exact_8role_agreement_pct": round(100.0 * role_agree, 2),
            "exact_8role_cohens_kappa": _cohens_kappa(lite_roles, top_roles),
            "cgu_status_agreement_pct": round(100.0 * status_agree, 2),
            "cgu_status_cohens_kappa": _cohens_kappa(lite_statuses, top_statuses),
            "digest_severity_agreement_pct": round(100.0 * sev_agree, 2),
            "digest_severity_cohens_kappa": _cohens_kappa(
                [d["lite_severity"] for d in digest_rows],
                [d["top_severity"] for d in digest_rows],
            ),
        },
        "forensic_quality_and_models": {
            "v2_2_flash_lite": {
                "confirmed_targets": sum(1 for x in p_lite if x),
                "alvo_irregularidade": sum(1 for r in rows if r["lite_role"] == "ALVO_IRREGULARIDADE_CONFIRMADA" and r["lite_status"] == "CONFIRMADA"),
                "participante_conluio": sum(1 for r in rows if r["lite_role"] == "PARTICIPANTE_CONLUIO_COTACAO" and r["lite_status"] == "CONFIRMADA"),
                "quote_verified_count": sum(int(r["lite_qv"] or 0) for r in rows),
                "quote_verified_pct": round(100.0 * sum(int(r["lite_qv"] or 0) for r in rows) / n_ent, 2),
                "judge_reviewed_count": sum(int(r["lite_jrev"] or 0) for r in rows),
                "judge_overrode_count": sum(int(r["lite_jovr"] or 0) for r in rows),
                "avg_confidence": round(sum(float(r["lite_conf"] or 0.0) for r in rows) / n_ent, 4),
                "avg_digest_latency_ms": round(sum(int(d["lite_latency_ms"] or 0) for d in digest_rows) / n_rep, 1),
                "triage_models_used": dict(Counter(r["lite_triage_model"] for r in rows)),
                "judge_models_used": dict(Counter(r["lite_judge_model"] for r in rows if r["lite_judge_model"])),
                "role_distribution": dict(Counter(lite_roles)),
            },
            "v2_2_top_models": {
                "confirmed_targets": sum(1 for x in p_top if x),
                "alvo_irregularidade": sum(1 for r in rows if r["top_role"] == "ALVO_IRREGULARIDADE_CONFIRMADA" and r["top_status"] == "CONFIRMADA"),
                "participante_conluio": sum(1 for r in rows if r["top_role"] == "PARTICIPANTE_CONLUIO_COTACAO" and r["top_status"] == "CONFIRMADA"),
                "quote_verified_count": sum(int(r["top_qv"] or 0) for r in rows),
                "quote_verified_pct": round(100.0 * sum(int(r["top_qv"] or 0) for r in rows) / n_ent, 2),
                "judge_reviewed_count": sum(int(r["top_jrev"] or 0) for r in rows),
                "judge_overrode_count": sum(int(r["top_jovr"] or 0) for r in rows),
                "avg_confidence": round(sum(float(r["top_conf"] or 0.0) for r in rows) / n_ent, 4),
                "avg_digest_latency_ms": round(sum(int(d["top_latency_ms"] or 0) for d in digest_rows) / n_rep, 1),
                "triage_models_used": dict(Counter(r["top_triage_model"] for r in rows)),
                "judge_models_used": dict(Counter(r["top_judge_model"] for r in rows if r["top_judge_model"])),
                "role_distribution": dict(Counter(top_roles)),
            },
        },
        "v53_full_lakehouse_totals": full_v53_totals,
        "disagreements_count": len(disagreements),
        "binary_disagreements_count": sum(1 for d in disagreements if d["binary_target_changed"]),
        "disagreements": disagreements,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="4-Way TCC Benchmark on 50 Stratified CGU Reports")
    parser.add_argument("--db-path", default=str(ROOT / "data" / "cgu_lakehouse.db"))
    parser.add_argument("--report-ids", default=",".join(str(x) for x in DEFAULT_50_REPORT_IDS))
    parser.add_argument("--lite-version", default="v2.2")
    parser.add_argument("--top-version", default="v2.2-top")
    parser.add_argument("--out-json", default=str(ROOT / "data" / "benchmark_ab_50_tcc.json"))
    args = parser.parse_args()

    rids = [int(x.strip()) for x in args.report_ids.split(",") if x.strip()]
    conn = get_connection(args.db_path)
    try:
        res = run_benchmark(conn, rids, lite_version=args.lite_version, top_version=args.top_version)
        out_p = Path(args.out_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: v for k, v in res.items() if k != "disagreements"}, ensure_ascii=False, indent=2))
        print(f"\nSaved full benchmark JSON ({len(res['disagreements'])} disagreements) to {out_p}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
