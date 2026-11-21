#!/usr/bin/env python3
"""Non-destructive deterministic v5.3 reclassification and v5.2 vs v5.3 vs LLM v2.2 ablation benchmark."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.cgu_lakehouse.database.db import get_connection
from src.cgu_lakehouse.parsers.deterministic_v53 import backfill_reports_v53


def _compute_binary_metrics(tp: int, fp: int, fn: int, tn: int) -> Dict[str, Any]:
    prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    acc = (tp + tn) / (tp + fp + fn + tn) if (tp + fp + fn + tn) > 0 else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
        "accuracy": round(acc, 4),
    }


def evaluate_v52_vs_v53(
    conn: sqlite3.Connection,
    prompt_version: str = "v2.2",
    show_errors: int = 0,
) -> Dict[str, Any]:
    """Computes confusion matrices, P/R/F1/Acc, pillar impact, and role breakdown against LLM judgments."""
    rows = conn.execute(
        """
        SELECT
            v.report_id,
            v.cnpj,
            v.v52_entity_name,
            v.v53_entity_name,
            v.v52_role,
            v.v53_role,
            v.v53_infraction_category,
            v.v53_coref_promoted,
            v.v53_name_repaired,
            v.v53_evidence_page,
            v.v53_evidence_snippet,
            v.v53_rule_trace_json,
            j.entity_name AS llm_name,
            j.entity_role_llm,
            j.cgu_status,
            j.literal_quote,
            j.typologies_json
        FROM entity_llm_judgments j
        JOIN entity_deterministic_v53 v
          ON v.report_id = j.report_id AND v.cnpj = j.cnpj
        WHERE j.prompt_version = ?
        ORDER BY v.report_id ASC, v.cnpj ASC
        """,
        (prompt_version,),
    ).fetchall()

    # Standard target: ALVO_IRREGULARIDADE_CONFIRMADA or PARTICIPANTE_CONLUIO_COTACAO with cgu_status == CONFIRMADA
    c52 = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    c53 = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    # Strict sensitivity: only ALVO_IRREGULARIDADE_CONFIRMADA with cgu_status == CONFIRMADA
    s52 = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    s53 = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}

    role_matrix: Dict[str, int] = {}
    impact = {
        "judged_entities": len(rows),
        "judged_reports": len({r["report_id"] for r in rows}),
        "fp_eliminated": 0,
        "fn_recovered": 0,
        "regressed_fp": 0,
        "regressed_fn": 0,
        "coref_promoted": 0,
        "name_repaired": 0,
        "orgaos_publicos_isolados": 0,
        "cotacoes_referencia_filtradas": 0,
        "emitentes_atestado_filtrados": 0,
    }
    fp_examples: List[Dict[str, Any]] = []
    fn_examples: List[Dict[str, Any]] = []

    for r in rows:
        truth_comb = r["entity_role_llm"] in ("ALVO_IRREGULARIDADE_CONFIRMADA", "PARTICIPANTE_CONLUIO_COTACAO") and r["cgu_status"] == "CONFIRMADA"
        truth_alvo = r["entity_role_llm"] == "ALVO_IRREGULARIDADE_CONFIRMADA" and r["cgu_status"] == "CONFIRMADA"
        p52 = r["v52_role"] == "ALVO_ACHADO"
        p53 = r["v53_role"] == "ALVO_ACHADO"

        for bucket, truth, pred in ((c52, truth_comb, p52), (c53, truth_comb, p53), (s52, truth_alvo, p52), (s53, truth_alvo, p53)):
            if pred and truth:
                bucket["tp"] += 1
            elif pred and not truth:
                bucket["fp"] += 1
            elif not pred and truth:
                bucket["fn"] += 1
            else:
                bucket["tn"] += 1

        if p52 and not truth_comb and not p53:
            impact["fp_eliminated"] += 1
        if not p52 and truth_comb and p53:
            impact["fn_recovered"] += 1
        if not p52 and not truth_comb and p53:
            impact["regressed_fp"] += 1
        if p52 and truth_comb and not p53:
            impact["regressed_fn"] += 1

        if r["v53_coref_promoted"]:
            impact["coref_promoted"] += 1
        if r["v53_name_repaired"]:
            impact["name_repaired"] += 1
        if r["v53_role"] == "ORGAO_PUBLICO":
            impact["orgaos_publicos_isolados"] += 1
        elif r["v53_role"] == "FORNECEDOR_COTACAO_REFERENCIA":
            impact["cotacoes_referencia_filtradas"] += 1
        elif r["v53_role"] == "EMITENTE_ATESTADO":
            impact["emitentes_atestado_filtrados"] += 1

        mat_key = f"{r['entity_role_llm']} | {r['v53_role']}"
        role_matrix[mat_key] = role_matrix.get(mat_key, 0) + 1

        if p53 and not truth_comb:
            fp_examples.append({
                "report_id": r["report_id"],
                "cnpj": r["cnpj"],
                "v53_name": r["v53_entity_name"],
                "llm_name": r["llm_name"],
                "llm_role": r["entity_role_llm"],
                "cgu_status": r["cgu_status"],
                "cat": r["v53_infraction_category"],
                "rules": json.loads(r["v53_rule_trace_json"] or "[]"),
                "snip": (r["v53_evidence_snippet"] or "")[:180],
                "lq": (r["literal_quote"] or "")[:160],
            })
        elif not p53 and truth_comb:
            fn_examples.append({
                "report_id": r["report_id"],
                "cnpj": r["cnpj"],
                "v53_name": r["v53_entity_name"],
                "llm_name": r["llm_name"],
                "v53_role": r["v53_role"],
                "llm_role": r["entity_role_llm"],
                "typologies": json.loads(r["typologies_json"] or "[]"),
                "rules": json.loads(r["v53_rule_trace_json"] or "[]"),
                "snip": (r["v53_evidence_snippet"] or "")[:160],
                "lq": (r["literal_quote"] or "")[:180],
            })

    summary_v53_all = dict(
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

    out = {
        "prompt_version": prompt_version,
        "impact_on_judged_set": impact,
        "metrics_combined_targets": {
            "v5_2": _compute_binary_metrics(**c52),
            "v5_3": _compute_binary_metrics(**c53),
        },
        "metrics_strict_alvo_only": {
            "v5_2": _compute_binary_metrics(**s52),
            "v5_3": _compute_binary_metrics(**s53),
        },
        "llm_vs_v53_breakdown": dict(sorted(role_matrix.items(), key=lambda kv: -kv[1])),
        "v53_database_totals": summary_v53_all,
        "fp_examples": fp_examples[:show_errors] if show_errors > 0 else [],
        "fn_examples": fn_examples[:show_errors] if show_errors > 0 else [],
    }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Non-destructive v5.3 reclassification and ablation benchmark.")
    parser.add_argument("--db-path", default=str(ROOT / "data" / "cgu_lakehouse.db"))
    parser.add_argument("--judged-only", action="store_true", help="Reclassify only reports with LLM judgments.")
    parser.add_argument("--all", action="store_true", help="Reclassify all reports containing CNPJs.")
    parser.add_argument("--eval-only", action="store_true", help="Only evaluate v5.2 vs v5.3 against LLM judgments.")
    parser.add_argument("--prompt-version", default="v2.2")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--show-errors", type=int, default=15)
    parser.add_argument("--save-report", default=None)
    args = parser.parse_args()

    conn = get_connection(args.db_path)
    try:
        t0 = time.perf_counter()
        backfill_stats = {"reports_processed": 0, "entities_written": 0}

        if not args.eval_only:
            if args.judged_only:
                report_ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT report_id FROM entity_llm_judgments WHERE prompt_version = ? ORDER BY report_id ASC",
                        (args.prompt_version,),
                    ).fetchall()
                ]
            else:
                # Default to --all if neither --judged-only nor --eval-only is passed
                report_ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT report_id FROM report_entities WHERE entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE') ORDER BY report_id ASC"
                    ).fetchall()
                ]
            backfill_stats = backfill_reports_v53(conn, report_ids, batch_size=args.batch_size)

        elapsed_s = round(time.perf_counter() - t0, 2)
        report = evaluate_v52_vs_v53(conn, prompt_version=args.prompt_version, show_errors=args.show_errors)
        report["backfill"] = {**backfill_stats, "elapsed_s": elapsed_s}

        print(f"=== Deterministic v5.3 Reclassification ({elapsed_s}s) ===")
        print(f"Backfill: {backfill_stats}")
        m_comb = report["metrics_combined_targets"]
        print("\n--- Ablation vs LLM v2.2 (ALVO + PARTICIPANTE_CONLUIO confirmed) ---")
        print(f"  v5.2: {m_comb['v5_2']}")
        print(f"  v5.3: {m_comb['v5_3']}")
        m_strict = report["metrics_strict_alvo_only"]
        print("\n--- Sensitivity (ALVO_IRREGULARIDADE_CONFIRMADA only) ---")
        print(f"  v5.2: {m_strict['v5_2']}")
        print(f"  v5.3: {m_strict['v5_3']}")
        print(f"\n--- Impact & Pillar Counts (judged set) ---\n  {report['impact_on_judged_set']}")
        print(f"\n--- Full v5.3 Table Totals ---\n  {report['v53_database_totals']}")
        print("\n--- LLM Role vs v5.3 Breakdown ---")
        for k, v in report["llm_vs_v53_breakdown"].items():
            print(f"  {k}: {v}")

        if report["fp_examples"]:
            print(f"\n--- Remaining v5.3 False Positives (up to {args.show_errors}) ---")
            for ex in report["fp_examples"]:
                print(" ", ex)
        if report["fn_examples"]:
            print(f"\n--- Remaining v5.3 False Negatives (up to {args.show_errors}) ---")
            for ex in report["fn_examples"]:
                print(" ", ex)

        if args.save_report:
            out_path = Path(args.save_report)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\nSaved evaluation report to {out_path}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
