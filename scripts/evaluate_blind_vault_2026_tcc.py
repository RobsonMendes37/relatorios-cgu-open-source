"""
Abertura Única e Imutável do Cofre Cego 2026 (Out-of-Time, Entity-Disjoint, No-CEIS)
para Validação Final do BR-ACC no TCC-2.

Regras invioláveis:
- Carrega o modelo congelado em 2022–2024 (br-acc/api/data/hybrid_ml_model_2022_2024.json)
  e valida seu SHA-256 contra o registro de congelamento antes de qualquer consulta.
- PROIBIDO re-treinar, ajustar hiperparâmetro C ou modificar pesos.
- Usa exatamente os alvos inéditos (entity-disjoint de 2022–2025) de 2026 (v2.2) no domínio PNCP
  e os 500 controles PNCP pré-reservados de forma disjunta na Fase 1.
- Executa inferência idêntica ao runtime da API via predict_hybrid_ml_risk().
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from dotenv import dotenv_values
from neo4j import GraphDatabase
from sklearn.metrics import roc_auc_score

SCRIPT_DIR = Path(__file__).resolve().parent
BASE_TCC = SCRIPT_DIR.parent.parent
BRACC_API_SRC = BASE_TCC / "br-acc" / "api" / "src"
for p in (str(SCRIPT_DIR), str(BRACC_API_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from bracc.services.tcc_diagnostic_service import diagnose_neighborhood
from bracc.services.tcc_hybrid_ml_service import (
    clear_hybrid_ml_cache,
    extract_structural_feature_vector,
    predict_hybrid_ml_risk,
)
from train_bracc_hybrid_ml_tcc import (
    eval_ranking_metrics,
    paired_bootstrap_delta_auc,
    strip_sanctions_for_no_ceis,
)

DB_PATH = BASE_TCC / "relatorios-cgu-open-source" / "data" / "cgu_lakehouse.db"
CYPHER_PATH = BASE_TCC / "br-acc" / "api" / "src" / "bracc" / "queries" / "tcc_diagnostico_entidade.cypher"
IN_MODEL_JSON = BASE_TCC / "br-acc" / "api" / "data" / "hybrid_ml_model_2022_2024.json"
IN_VAL_22_25_JSON = BASE_TCC / "relatorios-cgu-open-source" / "data" / "hybrid_ml_validation_2022_2025_tcc.json"
OUT_BLIND_2026_JSON = BASE_TCC / "relatorios-cgu-open-source" / "data" / "blind_vault_2026_final_tcc.json"


def _compute_risk_bands(y_true: np.ndarray, y_score: np.ndarray, thresholds: tuple[float, ...] = (15.0, 30.0, 40.0, 50.0)) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for th in thresholds:
        mask = y_score >= th
        n_flag = int(np.sum(mask))
        n_pos = int(np.sum(y_true[mask] == 1)) if n_flag > 0 else 0
        prec = round(100.0 * n_pos / n_flag, 1) if n_flag > 0 else None
        out[f"ge_{int(th)}"] = {
            "threshold": th,
            "n_flagged": n_flag,
            "n_targets": n_pos,
            "precision_pct": prec,
        }
    return out


def main() -> None:
    t0 = time.monotonic()

    val_22_25 = json.loads(IN_VAL_22_25_JSON.read_text(encoding="utf-8"))
    expected_sha = str(val_22_25["protocol"]["model_sha256"])
    actual_sha = hashlib.sha256(IN_MODEL_JSON.read_bytes()).hexdigest()
    assert actual_sha == expected_sha, (
        f"Violação de integridade do modelo congelado! esperado={expected_sha} obtido={actual_sha}"
    )

    model_cfg = json.loads(IN_MODEL_JSON.read_text(encoding="utf-8"))
    seen_2022_2025 = set(val_22_25["seen_2022_2025_target_cnpjs"])
    reserved_2026_controls = list(val_22_25["reserved_2026_controls"])
    assert len(reserved_2026_controls) == 500
    assert len(set(reserved_2026_controls)) == 500

    # 1. Carregar alvos confirmados v2.2 de 2026 em modo somente-leitura
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows_2026 = conn.execute(
        """
        SELECT DISTINCT j.cnpj
        FROM entity_llm_judgments j
        JOIN reports r ON r.id = j.report_id
        WHERE r.published_year = 2026
          AND j.prompt_version = 'v2.2'
          AND j.entity_role_llm IN ('ALVO_IRREGULARIDADE_CONFIRMADA', 'PARTICIPANTE_CONLUIO_COTACAO')
          AND j.cgu_status = 'CONFIRMADA'
          AND j.cnpj IS NOT NULL
        """
    ).fetchall()
    t_26_raw = {
        c
        for r in rows_2026
        for c in ["".join(ch for ch in str(r["cnpj"] or "") if ch.isdigit())]
        if len(c) == 14
    }
    t_26_disjoint = sorted(t_26_raw - seen_2022_2025)

    assert not (set(t_26_disjoint) & seen_2022_2025), "Vazamento entity-disjoint 2022–2025 vs 2026!"
    assert not (set(t_26_disjoint) & set(reserved_2026_controls)), "Contaminação entre alvos 2026 e controles reservados!"

    all_cgu = {
        "".join(ch for ch in str(r[0] or "") if ch.isdigit())
        for r in conn.execute(
            "SELECT DISTINCT normalized_value FROM report_entities WHERE entity_type IN ('CNPJ','CNPJ_DIGITO_DIVERGENTE') "
            "UNION SELECT DISTINCT cnpj FROM entity_llm_judgments"
        ).fetchall()
    }
    assert not (set(reserved_2026_controls) & all_cgu), "Contaminação CGU nos controles pré-reservados de 2026!"

    qv_2026 = conn.execute(
        """
        SELECT
            COUNT(*) AS total_judgments,
            SUM(CASE WHEN j.quote_verified = 1 THEN 1 ELSE 0 END) AS verified_quotes,
            COUNT(DISTINCT r.id) AS reports_count
        FROM entity_llm_judgments j
        JOIN reports r ON r.id = j.report_id
        WHERE r.published_year = 2026
          AND j.prompt_version = 'v2.2'
        """
    ).fetchone()
    conn.close()

    tot_j26 = int(qv_2026["total_judgments"] or 0)
    ver_q26 = int(qv_2026["verified_quotes"] or 0)

    # 2. Filtrar alvos 2026 inéditos no Neo4j / domínio PNCP
    env = dotenv_values(BASE_TCC / "br-acc" / ".env")
    driver = GraphDatabase.driver(
        env.get("NEO4J_URI", "bolt://127.0.0.1:7687"),
        auth=(env.get("NEO4J_USER", "neo4j"), env.get("NEO4J_PASSWORD", "changeme")),
    )
    cypher = CYPHER_PATH.read_text(encoding="utf-8")

    with driver.session(database=env.get("NEO4J_DATABASE", "neo4j")) as s:
        any_rows = s.run(
            "UNWIND $cnpjs AS cnpj MATCH (f:Fornecedor {cnpj: cnpj}) RETURN count(DISTINCT f.cnpj) AS n",
            cnpjs=t_26_disjoint,
        ).data()
        val_2026_neo4j_any = int(any_rows[0]["n"]) if any_rows else 0

        pncp_rows = s.run(
            """
            UNWIND $cnpjs AS cnpj
            MATCH (f:Fornecedor {cnpj: cnpj})
            WHERE EXISTS { (f)-[:ASSINOU]->(c:Contrato) WHERE c.fonte = 'PNCP' OR c.source = 'PNCP' }
            RETURN DISTINCT f.cnpj AS cnpj
            """,
            cnpjs=t_26_disjoint,
        ).data()
        targets_2026 = sorted(r["cnpj"] for r in pncp_rows)

    assert not (set(targets_2026) & seen_2022_2025)
    assert not (set(targets_2026) & set(reserved_2026_controls))

    clear_hybrid_ml_cache()
    all_cnpjs = targets_2026 + reserved_2026_controls

    def _score_entity(cnpj: str) -> tuple[str, dict[str, Any]]:
        with driver.session(database=env.get("NEO4J_DATABASE", "neo4j")) as s:
            records = [dict(r) for r in s.run(cypher, entity_id=cnpj).data()]

        rec_no_ceis_v3 = strip_sanctions_for_no_ceis(records, drop_bidding=False)
        rec_no_ceis_v2 = strip_sanctions_for_no_ceis(records, drop_bidding=True)
        rec_with_ceis_v2 = [dict(r, bidding_signals={}) for r in records]

        diag_v3 = diagnose_neighborhood(rec_no_ceis_v3)
        diag_v2 = diagnose_neighborhood(rec_no_ceis_v2)
        diag_ceis_v3 = diagnose_neighborhood(records)
        diag_ceis_v2 = diagnose_neighborhood(rec_with_ceis_v2)

        first = records[0] if records else {}
        center_props = first.get("center_props") or {}
        net_sig = first.get("network_signals") or {}
        bid_sig = first.get("bidding_signals") or {}

        seen_c: set[str] = set()
        n_c = 0
        n_d = 0
        n_cd = 0
        t_val = 0.0
        by_org: dict[str, float] = {}
        years: set[int] = set()
        for r in rec_no_ceis_v3:
            cid = r.get("c_id")
            cp = r.get("c_props") or {}
            ep = r.get("e_props") or {}
            if not cid:
                continue
            key = str(cp.get("id") or cid)
            if key in seen_c:
                continue
            seen_c.add(key)
            n_c += 1
            val = float(cp.get("valor_final") or 0.0)
            t_val += val
            ok = str(cp.get("orgao_cnpj") or cp.get("orgao_nome") or cp.get("ug_codigo") or "").strip()
            if ok:
                by_org[ok] = by_org.get(ok, 0.0) + val
            da = str(cp.get("data_assinatura") or "")[:10]
            dp = str(ep.get("data_publicacao") or "")[:10]
            if len(da) == 10 and da[:4].isdigit():
                years.add(int(da[:4]))
            elif len(dp) == 10 and dp[:4].isdigit():
                years.add(int(dp[:4]))
            if len(da) == 10 and len(dp) == 10:
                n_d += 1
                mod = str(ep.get("modalidade") or "").lower()
                obj = f"{cp.get('objeto') or ''} {ep.get('objeto') or ''}".lower()
                if any(k in mod for k in ("preg", "concorr", "tomada de pre", "convite")) and not any(
                    k in mod for k in ("dispensa", "inexigibilidade", "credenciamento")
                ) and not any(k in obj for k in ("ades", "carona")):
                    n_cd += 1

        max_org_share = (max(by_org.values()) / t_val) if (t_val > 0 and by_org) else 0.0
        ctx = {
            "total_contracts": n_c,
            "total_contracts_with_dates": n_d,
            "total_competitive_contracts_with_dates": n_cd,
            "total_value": t_val,
            "max_org_share": max_org_share,
            "active_years": len(years),
        }
        feats = extract_structural_feature_vector(
            diag_v3.anomalias,
            context_metrics=ctx,
            network_signals=net_sig,
            bidding_signals=bid_sig,
            f_props=center_props,
        )
        score_ml, _ = predict_hybrid_ml_risk(feats, model_path=IN_MODEL_JSON)
        assert score_ml is not None, f"Falha na inferência predict_hybrid_ml_risk para CNPJ {cnpj}"
        return cnpj, {
            "v2_no_ceis": float(diag_v2.score_ponderado),
            "v3_no_ceis": float(diag_v3.score_ponderado),
            "v2_with_ceis": float(diag_ceis_v2.score_ponderado),
            "v3_with_ceis": float(diag_ceis_v3.score_ponderado),
            "ml_score": float(score_ml),
            "trails_v3": [a.tipo for a in diag_v3.anomalias],
        }

    scored: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_score_entity, c): c for c in all_cnpjs}
        for fut in as_completed(futs):
            cnpj, res = fut.result()
            scored[cnpj] = res
    driver.close()

    y_26 = np.array([1] * len(targets_2026) + [0] * len(reserved_2026_controls), dtype=int)
    v2_26 = np.array([scored[c]["v2_no_ceis"] for c in all_cnpjs], dtype=float)
    v3_26 = np.array([scored[c]["v3_no_ceis"] for c in all_cnpjs], dtype=float)
    ml_26 = np.array([scored[c]["ml_score"] for c in all_cnpjs], dtype=float)
    ens_26 = 0.5 * v3_26 + 0.5 * ml_26

    v2_ceis_26 = np.array([scored[c]["v2_with_ceis"] for c in all_cnpjs], dtype=float)
    v3_ceis_26 = np.array([scored[c]["v3_with_ceis"] for c in all_cnpjs], dtype=float)
    ens_ceis_26 = 0.5 * v3_ceis_26 + 0.5 * ml_26

    def _bidding_rates(cnpjs: list[str]) -> dict[str, float]:
        trails = (
            "LICITANTE_UNICO_COMPETITIVO",
            "CANCELAMENTO_CONCORRENTE_EDITAL",
            "CO_VENCEDOR_RECORRENTE_COMPETITIVO",
            "PROPOSTA_NO_TETO_COMPETITIVO",
        )
        return {
            t: round(100.0 * sum(1 for c in cnpjs if t in scored[c]["trails_v3"]) / max(1, len(cnpjs)), 1)
            for t in trails
        }

    rt_26 = _bidding_rates(targets_2026)
    rc_26 = _bidding_rates(reserved_2026_controls)
    lifts_26 = {
        k: {
            "target_pct": rt_26[k],
            "control_pct": rc_26[k],
            "lift": round(rt_26[k] / rc_26[k], 2) if rc_26[k] > 0 else None,
        }
        for k in rt_26
    }

    report_2026 = {
        "protocol": {
            "eval_window": "2026 (BLIND VAULT SINGLE OPENING - out-of-time, entity-disjoint)",
            "prompt_version": "v2.2",
            "frozen_model_sha256": actual_sha,
            "frozen_model_sha256_verified": True,
            "regularization_C": model_cfg["regularization_C"],
            "vault_2026_opened_at_utc": datetime.now(timezone.utc).isoformat(),
            "no_ceis": True,
            "domain": "PNCP",
            "n_boot": 2000,
            "seed": 42,
        },
        "corpus_coverage_2026": {
            "reports_2026_with_judgments": int(qv_2026["reports_count"] or 0),
            "entity_judgments_2026": tot_j26,
            "quote_verified_count_2026": ver_q26,
            "quote_verified_pct_2026": round(100.0 * ver_q26 / max(1, tot_j26), 2),
            "raw_total_confirmed_targets_2026": len(t_26_raw),
            "raw_disjoint_targets_2026": len(t_26_disjoint),
            "neo4j_any_targets_2026": val_2026_neo4j_any,
            "neo4j_any_pct_2026": round(100.0 * val_2026_neo4j_any / max(1, len(t_26_disjoint)), 1),
            "pncp_targets_2026": len(targets_2026),
            "pncp_pct_2026": round(100.0 * len(targets_2026) / max(1, len(t_26_disjoint)), 1),
        },
        "sample_sizes": {
            "test_2026_targets_disjoint_pncp": len(targets_2026),
            "test_2026_controls_disjoint_pncp": len(reserved_2026_controls),
        },
        "test_2026_blind_vault_no_ceis": {
            "motor_v2_sem_enviou_proposta": eval_ranking_metrics(y_26, v2_26),
            "motor_v3_com_enviou_proposta": eval_ranking_metrics(y_26, v3_26),
            "ml_hibrido_l2_logreg": eval_ranking_metrics(y_26, ml_26),
            "ensemble_05_v3_05_ml": eval_ranking_metrics(y_26, ens_26),
        },
        "paired_comparisons_2026": {
            "v3_vs_v2": paired_bootstrap_delta_auc(y_26, v3_26, v2_26),
            "ensemble_vs_v2": paired_bootstrap_delta_auc(y_26, ens_26, v2_26),
            "ensemble_vs_v3": paired_bootstrap_delta_auc(y_26, ens_26, v3_26),
            "ml_vs_v2": paired_bootstrap_delta_auc(y_26, ml_26, v2_26),
            "ml_vs_v3": paired_bootstrap_delta_auc(y_26, ml_26, v3_26),
        },
        "with_ceis_sensitivity_2026": {
            "motor_v2_with_ceis_roc_auc": round(float(roc_auc_score(y_26, v2_ceis_26)), 4),
            "motor_v2_delta_ceis": round(float(roc_auc_score(y_26, v2_ceis_26) - roc_auc_score(y_26, v2_26)), 4),
            "motor_v3_with_ceis_roc_auc": round(float(roc_auc_score(y_26, v3_ceis_26)), 4),
            "motor_v3_delta_ceis": round(float(roc_auc_score(y_26, v3_ceis_26) - roc_auc_score(y_26, v3_26)), 4),
            "ensemble_with_ceis_roc_auc": round(float(roc_auc_score(y_26, ens_ceis_26)), 4),
            "ensemble_delta_ceis": round(float(roc_auc_score(y_26, ens_ceis_26) - roc_auc_score(y_26, ens_26)), 4),
        },
        "bidding_trail_rates_pct_2026": {
            "targets": rt_26,
            "controls": rc_26,
            "lifts": lifts_26,
        },
        "risk_band_precision_2026": {
            "ensemble": _compute_risk_bands(y_26, ens_26),
            "ml_hibrido_l2_logreg": _compute_risk_bands(y_26, ml_26),
            "motor_v3": _compute_risk_bands(y_26, v3_26),
        },
        "elapsed_s": round(time.monotonic() - t0, 1),
    }

    OUT_BLIND_2026_JSON.write_text(json.dumps(report_2026, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report_2026, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
