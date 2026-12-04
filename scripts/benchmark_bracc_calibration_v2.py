"""
Benchmark Científico Antes vs. Depois da Recalibração v2 do BR-ACC + Integração CGU Lakehouse.

Avalia:
1. Os 50 relatórios estratificados (v2.2-top: 67 alvos únicos vs 110 não-alvos privados):
   - Taxa de disparo Antes vs Depois nas 4 trilhas corrigidas (DEPENDENCIA_MUNICIPAL, CRONOLOGIA_REVERSA, FUGA_MODALIDADE, EDITAL_RELAMPAGO).
   - Casamento de motivos (bracc_aligned_trails vs trilhas reais disparadas no grafo).
   - Fechamento de cobertura operacional (include_cgu=True vs include_cgu=False).
2. Coorte Populacional Case-Control (todos os alvos Wave 1 v2.2 no Neo4j vs 1.000 controles aleatórios do Neo4j):
   - ROC-AUC (Bootstrap 95% CI), PR-AUC (Average Precision), Lift@Top-5/10/20% e ablação Sem-Sanções (No-CEIS).
   - Comparação: BR-ACC Antigo vs BR-ACC v2 Calibrado (ao vivo) vs Teto Graph-ML 5-fold CV (L2-LogReg + HistGBDT sem sanções).
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
from dotenv import dotenv_values
from neo4j import GraphDatabase
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

BASE_TCC = Path(__file__).resolve().parent.parent.parent
DB_PATH = BASE_TCC / "relatorios-cgu-open-source" / "data" / "cgu_lakehouse.db"
OUT_JSON = BASE_TCC / "relatorios-cgu-open-source" / "data" / "benchmark_bracc_calibration_v2.json"

OLD_TRAIL_RATES_50_BASELINE = {
    "DEPENDENCIA_MUNICIPAL": {"targets_pct": 78.9, "non_targets_pct": 78.4},
    "CRONOLOGIA_REVERSA": {"targets_pct": 55.3, "non_targets_pct": 50.0},
    "FUGA_MODALIDADE": {"targets_pct": 34.2, "non_targets_pct": 50.0},
    "EDITAL_RELAMPAGO": {"targets_pct": 31.6, "non_targets_pct": 39.2},
    "motif_exact_pct": 41.9,
    "motif_semantic_pct": 48.4,
    "coverage_pct": 56.7,
}

SANCTION_TRAIL_TYPES = {
    "INIDONEIDADE_CEIS",
    "SANCAO_HISTORICA_CGU",
    "sancao_cnep",
    "sancao_cepim",
    "emenda_fornecedor_sancionado",
    "ACORDO_LENIENCIA",
}

SEMANTIC_TRAIL_BUCKETS = {
    "SOBREPRECO": "PRICE",
    "ADITIVO_EXCESSIVO": "PRICE",
    "outliers_preco_compras": "PRICE",
    "jogo_planilha_aditivos": "PRICE",
    "estouro_aditivos": "PRICE",
    "aditivo_precoce": "PRICE",
    "EDITAL_RELAMPAGO": "TIMING_PROC",
    "CRONOLOGIA_REVERSA": "TIMING_PROC",
    "cronologia": "TIMING_PROC",
    "licitante_unico": "DIRECT_COLLUSION",
    "desclassificacao_menor_preco": "DIRECT_COLLUSION",
    "cartel_comunidades": "CARTEL_NET",
    "colusao_cartel_cluster_louvain": "CARTEL_NET",
    "CONLUIO_PROPOSTAS_SOCIOS_COMUNS": "CARTEL_NET",
    "conluio_propostas_socios_comuns": "CARTEL_NET",
    "cover_bidding": "CARTEL_NET",
    "conluio_societario": "CARTEL_NET",
    "empresas_espelho": "CARTEL_NET",
    "SOCIO_EMPRESA_SANCIONADA": "SHELL_NET",
    "ENDERECO_COMPARTILHADO": "SHELL_NET",
    "CAPITAL_SOCIAL_IRRISORIO": "SHELL_NET",
    "EMPRESA_BEBE": "SHELL_NET",
    "INCOMPATIBILIDADE_CNAE": "SHELL_NET",
    "DEPENDENCIA_MUNICIPAL": "CONCENTRATION",
    "dependencia": "CONCENTRATION",
    "concentracao": "CONCENTRATION",
    "FUGA_MODALIDADE": "DIRECT_AWARD",
    "FUGA_DISPENSA": "DIRECT_AWARD",
    "modalidade": "DIRECT_AWARD",
    "FRACIONAMENTO_DESPESA": "DIRECT_AWARD",
    "fracionamento_mesmo_dia": "DIRECT_AWARD",
    "inexigibilidade": "DIRECT_AWARD",
    "inexigibilidade_recorrente": "DIRECT_AWARD",
    "carona_srp": "DIRECT_AWARD",
    "INIDONEIDADE_CEIS": "SANCTION",
    "SANCAO_HISTORICA_CGU": "SANCTION",
    "sancao_cnep": "SANCTION",
    "sancao_cepim": "SANCTION",
    "SOCIO_SERVIDOR_PEP": "CONFLICT",
    "EMENDA_PARLAMENTAR_ALVO": "EMENDA",
    "emenda_fornecedor_sancionado": "EMENDA",
    "triangulacao_emendas": "EMENDA",
    "DOADOR_ELEITORAL_CONTRATADO": "CONFLICT",
}


def bootstrap_auc_ci(y_true: np.ndarray, y_score: np.ndarray, n_boot: int = 1000, seed: int = 42) -> tuple[float, float, float]:
    auc = float(roc_auc_score(y_true, y_score))
    rng = np.random.default_rng(seed)
    n = len(y_true)
    boots = []
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        yt = y_true[idx]
        if yt.min() == yt.max():
            continue
        boots.append(float(roc_auc_score(yt, y_score[idx])))
    lo, hi = np.percentile(boots, [2.5, 97.5]) if boots else (auc, auc)
    return round(auc, 4), round(float(lo), 4), round(float(hi), 4)


def eval_ranking_metrics(y_true: np.ndarray, y_score: np.ndarray) -> dict[str, Any]:
    auc, ci_lo, ci_hi = bootstrap_auc_ci(y_true, y_score)
    pr_auc = float(average_precision_score(y_true, y_score))
    base_rate = float(y_true.mean())
    order = np.argsort(-y_score, kind="mergesort")
    lifts = {}
    for pct in (5, 10, 20):
        k = max(1, int(len(y_true) * pct / 100.0))
        prec = float(y_true[order[:k]].mean())
        lifts[f"lift_{pct}"] = round(prec / base_rate if base_rate > 0 else 0.0, 2)
        lifts[f"prec_{pct}_pct"] = round(prec * 100.0, 1)
    return {
        "roc_auc": auc,
        "roc_auc_ci95": [ci_lo, ci_hi],
        "pr_auc": round(pr_auc, 4),
        **lifts,
    }


def load_cgu_cohorts() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], set[str], set[str]]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    def _collect(pv: str):
        rows = conn.execute(
            """
            SELECT cnpj, entity_name, entity_role_llm, cgu_status,
                   typologies_json, bracc_aligned_trails_json, damage_brl
            FROM entity_llm_judgments
            WHERE prompt_version = ?
            """,
            (pv,),
        ).fetchall()
        tgts: dict[str, dict[str, Any]] = {}
        ntgts: dict[str, dict[str, Any]] = {}
        for r in rows:
            c = "".join(ch for ch in str(r["cnpj"] or "") if ch.isdigit())
            if len(c) != 14 or r["entity_role_llm"] == "ORGAO_PUBLICO":
                continue
            is_t = r["entity_role_llm"] in (
                "ALVO_IRREGULARIDADE_CONFIRMADA",
                "PARTICIPANTE_CONLUIO_COTACAO",
            ) and r["cgu_status"] == "CONFIRMADA"
            bucket = tgts if is_t else ntgts
            rec = bucket.setdefault(
                c,
                {
                    "cnpj": c,
                    "name": r["entity_name"] or "",
                    "typologies": set(),
                    "aligned_trails": set(),
                },
            )
            rec["typologies"].update(json.loads(r["typologies_json"] or "[]"))
            rec["aligned_trails"].update(json.loads(r["bracc_aligned_trails_json"] or "[]"))
        for c in list(ntgts.keys()):
            if c in tgts:
                del ntgts[c]
        return tgts, ntgts

    t_top, n_top = _collect("v2.2-top")
    t_w1, _ = _collect("v2.2")
    all_cgu = {
        "".join(ch for ch in str(r[0] or "") if ch.isdigit())
        for r in conn.execute("SELECT DISTINCT cnpj FROM entity_llm_judgments UNION SELECT DISTINCT normalized_value FROM report_entities WHERE entity_type LIKE 'CNPJ%'").fetchall()
    }
    conn.close()
    return t_top, n_top, set(t_w1.keys()), all_cgu


def fetch_diag(base_url: str, cnpj: str, include_cgu: bool) -> dict[str, Any]:
    qs = urllib.parse.urlencode({"include_cgu": str(include_cgu).lower()})
    req = urllib.request.Request(f"{base_url.rstrip('/')}/api/v1/tcc/diagnostico/{cnpj}?{qs}")
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark BR-ACC v2 Calibration & CGU Integration")
    parser.add_argument("--bracc-url", default="http://127.0.0.1:8000")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--pop-controls", type=int, default=1000)
    parser.add_argument("--fifty-only", action="store_true", help="Atualiza apenas o bloco fifty_report_benchmark preservando population_case_control existente.")
    args = parser.parse_args()

    t0 = time.monotonic()
    t_top, n_top, w1_targets, all_cgu_cnpjs = load_cgu_cohorts()
    print(f"50-report v2.2-top: targets={len(t_top)}, non_targets={len(n_top)} | Wave1 targets={len(w1_targets)}")

    # 1. Live query 50-report benchmark CNPJs against BR-ACC (include_cgu=true returns BOTH score_ponderado & cgu_lakehouse)
    top_cnpjs = sorted(set(t_top) | set(n_top))
    top_live: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(fetch_diag, args.bracc_url, c, True): c for c in top_cnpjs}
        for fut in as_completed(futs):
            c = futs[fut]
            top_live[c] = fut.result()

    # Evaluate 50-report v2.2-top coverage, noise rates, and motif match
    tgt_in_neo4j = [
        c for c in t_top
        if (top_live[c].get("target_labels") or [])
        and "CGU_Lakehouse" not in (top_live[c].get("target_labels") or [])
    ]
    ntgt_in_neo4j = [
        c for c in n_top
        if (top_live[c].get("target_labels") or [])
        and "CGU_Lakehouse" not in (top_live[c].get("target_labels") or [])
    ]
    tgt_op_covered = [c for c in t_top if (top_live[c].get("score_operacional_com_cgu") or 0.0) > 0.0 or top_live[c].get("cgu_lakehouse")]

    def trail_rate(cnpjs: list[str], trail: str) -> float:
        if not cnpjs:
            return 0.0
        hits = sum(1 for c in cnpjs if any(a["tipo"] == trail for a in (top_live[c].get("anomalias") or [])))
        return round(100.0 * hits / len(cnpjs), 1)

    new_trail_rates = {
        tr: {
            "targets_pct": trail_rate(tgt_in_neo4j, tr),
            "non_targets_pct": trail_rate(ntgt_in_neo4j, tr),
        }
        for tr in ("DEPENDENCIA_MUNICIPAL", "CRONOLOGIA_REVERSA", "FUGA_MODALIDADE", "EDITAL_RELAMPAGO")
    }

    with_any_trail = [c for c in tgt_in_neo4j if len(top_live[c].get("anomalias") or []) > 0]
    exact_match = 0
    semantic_match = 0
    for c in with_any_trail:
        fired = {a["tipo"] for a in (top_live[c].get("anomalias") or [])}
        aligned = t_top[c]["aligned_trails"]
        if fired & aligned:
            exact_match += 1
        fired_b = {SEMANTIC_TRAIL_BUCKETS.get(x) for x in fired} - {None}
        aligned_b = {SEMANTIC_TRAIL_BUCKETS.get(x) for x in aligned} - {None}
        if fired_b & aligned_b:
            semantic_match += 1

    fifty_block = {
        "targets_total": len(t_top),
        "targets_in_neo4j": len(tgt_in_neo4j),
        "targets_operational_with_cgu": len(tgt_op_covered),
        "coverage_before_pct": OLD_TRAIL_RATES_50_BASELINE["coverage_pct"],
        "coverage_operational_after_pct": round(100.0 * len(tgt_op_covered) / max(1, len(t_top)), 1),
        "non_targets_in_neo4j": len(ntgt_in_neo4j),
        "noise_rates_before": OLD_TRAIL_RATES_50_BASELINE,
        "noise_rates_after": new_trail_rates,
        "targets_with_any_bracc_trail": len(with_any_trail),
        "motif_exact_match_pct": round(100.0 * exact_match / max(1, len(with_any_trail)), 1),
        "motif_semantic_match_pct": round(100.0 * semantic_match / max(1, len(with_any_trail)), 1),
    }

    if args.fifty_only and OUT_JSON.exists():
        existing = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        existing["fifty_report_benchmark"] = fifty_block
        OUT_JSON.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(existing, indent=2, ensure_ascii=False))
        return

    # 2. Population Case-Control Cohort in Neo4j
    env = dotenv_values(BASE_TCC / "br-acc" / ".env")
    driver = GraphDatabase.driver(
        env.get("NEO4J_URI", "bolt://localhost:7687"),
        auth=(env.get("NEO4J_USER", "neo4j"), env.get("NEO4J_PASSWORD", "changeme")),
    )
    with driver.session(database=env.get("NEO4J_DATABASE", "neo4j")) as s:
        w1_found = [
            r["cnpj"]
            for r in s.run("UNWIND $cnpjs AS c MATCH (f:Fornecedor {cnpj: c}) RETURN DISTINCT c AS cnpj", cnpjs=sorted(w1_targets))
        ]
        pop_controls = [
            r["cnpj"]
            for r in s.run(
                """
                MATCH (f:Fornecedor)
                WHERE f.cnpj IS NOT NULL AND size(f.cnpj) = 14
                  AND right(f.cnpj, 2) IN ['07', '19', '31', '53', '73']
                WITH f LIMIT $scan_lim
                MATCH (f)-[:ASSINOU]->(c:Contrato)
                WITH DISTINCT f.cnpj AS cnpj LIMIT $lim
                RETURN cnpj
                """,
                scan_lim=args.pop_controls * 2,
                lim=args.pop_controls,
            )
            if r["cnpj"] not in all_cgu_cnpjs
        ]
        cohort_cnpjs = sorted(set(w1_found) | set(pop_controls))

        # Fetch raw graph properties for apples-to-apples OLD engine comparison & Graph-ML features
        raw_q = """
        UNWIND $cnpjs AS cnpj
        MATCH (f:Fornecedor {cnpj: cnpj})
        OPTIONAL MATCH (f)-[:ASSINOU]->(c:Contrato)
          WHERE coalesce(c.flag_outlier_extremo, false) = false
            AND coalesce(c.valor_final, 0) < 1000000000.0
        OPTIONAL MATCH (c)-[:GERADO_POR]->(e:Edital)
        WITH f, cnpj, collect(DISTINCT CASE WHEN c IS NOT NULL THEN {
            val_fin: coalesce(c.valor_final, 0.0),
            val_ini: coalesce(c.valor_inicial, 0.0),
            val_est: coalesce(e.valor_estimado, 0.0),
            dt_ass: c.data_assinatura,
            dt_pub: e.data_publicacao,
            mod: e.modalidade,
            orgao: coalesce(c.orgao_cnpj, c.orgao_nome, c.ug_codigo, ''),
            qtd_adit: coalesce(c.qtd_aditivos, 0)
        } ELSE NULL END) AS contratos
        OPTIONAL MATCH (f)-[:POSSUI_SANCAO]->(s1:Sancao_CEIS)
        WITH f, cnpj, contratos,
             collect(DISTINCT CASE WHEN s1 IS NOT NULL THEN {dt_i: s1.data_inicio, dt_f: s1.data_fim} ELSE NULL END) AS ceis_list
        OPTIONAL MATCH (p:Person)-[:SOCIO_DE]->(f)
        OPTIONAL MATCH (p)-[:SOCIO_DE]->(of:Fornecedor) WHERE of <> f
        OPTIONAL MATCH (of)-[:POSSUI_SANCAO|POSSUI_SANCAO_CNEP|POSSUI_SANCAO_CEPIM]->(os)
        OPTIONAL MATCH (p)-[:EH_SERVIDOR_FEDERAL|EH_PESSOA_EXPOSTA_POLITICAMENTE|EH_SERVIDOR_PUNIDO]->(pub)
        OPTIONAL MATCH (p)-[:FILIADO_A]->(pm)
        OPTIONAL MATCH (p)-[:REALIZOU_DOACAO_ELEITORAL]->(sd)
        OPTIONAL MATCH (em:Emenda_Parlamentar)-[:DESTINADA_A]->(f)
        RETURN cnpj, f.capital_social AS cap, contratos, ceis_list,
               count(DISTINCT os) AS partner_sanc, count(DISTINCT pub) AS partner_pub,
               count(DISTINCT pm) AS partner_fil, count(DISTINCT sd) AS partner_doa,
               count(DISTINCT em) AS n_emendas
        """
        raw_recs = {r["cnpj"]: dict(r) for r in s.run(raw_q, cnpjs=cohort_cnpjs)}
    driver.close()

    # Live BR-ACC v2 diagnostics for entire population cohort (include_cgu=false -> zero CGU leakage!)
    pop_live: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(fetch_diag, args.bracc_url, c, False): c for c in cohort_cnpjs}
        for fut in as_completed(futs):
            c = futs[fut]
            pop_live[c] = fut.result()

    # Import mirror no-sanction scorer from BR-ACC diagnostic module directly for exact No-CEIS ablation
    bracc_src = str(BASE_TCC / "br-acc" / "api" / "src")
    if bracc_src not in sys.path:
        sys.path.insert(0, bracc_src)
    from bracc.services.tcc_diagnostic_service import AnomalyItem, compute_weighted_risk_score

    def _pd(v: Any) -> date | None:
        if not v:
            return None
        s_v = str(v).strip()
        if len(s_v) >= 10:
            try:
                return date.fromisoformat(s_v[:10])
            except ValueError:
                return None
        return None

    y_list, s_old_full, s_old_noceis, s_new_full, s_new_noceis = [], [], [], [], []
    X_ml = []

    for cnpj in cohort_cnpjs:
        r = raw_recs.get(cnpj)
        live = pop_live.get(cnpj)
        if not r or not live:
            continue
        cs = [c for c in r["contratos"] if c is not None]
        if not cs and cnpj not in w1_targets:
            continue

        is_t = 1 if cnpj in w1_targets else 0
        n_c = len(cs)
        tot_val = sum(float(c["val_fin"] or 0.0) for c in cs)
        max_val = max((float(c["val_fin"] or 0.0) for c in cs), default=0.0)
        by_org = defaultdict(float)
        disp_oy = defaultdict(lambda: [0, 0.0])
        n_cdates = n_cron_old = n_cron_comp = n_rel_old = n_rel_comp = n_fuga_old = n_fuga_disp = n_inex = n_disp = n_sp = n_adit25 = n_adit_any = n_ceis_dur = 0
        years = set()
        ceis_list = [x for x in (r["ceis_list"] or []) if x is not None]
        for c in cs:
            val = float(c["val_fin"] or 0.0)
            org = (c["orgao"] or "").strip() or "UNKNOWN"
            by_org[org] += val
            mod = str(c["mod"] or "").lower()
            is_comp = "preg" in mod or "concorr" in mod
            is_disp = "dispensa" in mod
            is_inex = "inexigibilidade" in mod
            if is_disp:
                n_disp += 1
            if is_inex:
                n_inex += 1
            da, dp = _pd(c["dt_ass"]), _pd(c["dt_pub"])
            yr = da.year if da else (dp.year if dp else None)
            if yr:
                years.add(yr)
            if da and dp:
                if is_comp:
                    n_cdates += 1
                d = (da - dp).days
                if d < 0:
                    n_cron_old += 1
                    if is_comp and d >= -90:
                        n_cron_comp += 1
                elif 0 <= d <= 3:
                    n_rel_old += 1
                    if is_comp:
                        n_rel_comp += 1
            if da and ceis_list:
                for si in ceis_list:
                    di, df = _pd(si.get("dt_i")), _pd(si.get("dt_f"))
                    if di and di <= da and (df is None or df >= da):
                        n_ceis_dur += 1
                        break
            ve, vi = float(c["val_est"] or 0.0), float(c["val_ini"] or 0.0)
            if ve > 0 and val > ve * 1.25:
                n_sp += 1
            if vi > 0 and val > vi * 1.25:
                n_adit25 += 1
            if int(c["qtd_adit"] or 0) > 0:
                n_adit_any += 1
            vev = val if val > 0 else ve
            if (is_disp or is_inex) and vev > 108040.82:
                n_fuga_old += 1
            if is_disp and vev > 108040.82:
                n_fuga_disp += 1
            if is_disp and org != "UNKNOWN" and yr:
                disp_oy[(org, yr)][0] += 1
                disp_oy[(org, yr)][1] += vev

        n_orgs = len([k for k in by_org if k != "UNKNOWN"])
        max_ov = max(by_org.values()) if by_org else 0.0
        max_sh = max_ov / tot_val if tot_val > 0 else 0.0
        n_frac = sum(1 for _, (cnt, vs) in disp_oy.items() if cnt >= 2 and vs > 108040.82)
        cap = float(r["cap"] or 0.0)
        cap_ratio = (tot_val / cap) if (cap > 0 and tot_val > 0) else 0.0

        # OLD BR-ACC score (exact formula prior to calibration)
        old_nc = 0.0
        if n_sp > 0:
            old_nc += min(45.0, 22.0 + (n_sp - 1) * 4.0)
        old_nc += 26.0 if n_cron_old >= 10 else (16.0 if n_cron_old >= 3 else (7.0 if n_cron_old >= 1 else 0.0))
        old_nc += 22.0 if n_rel_old >= 10 else (13.0 if n_rel_old >= 3 else (5.0 if n_rel_old >= 1 else 0.0))
        n_fuga_disp_old = max(0, n_fuga_old - n_inex)
        old_nc += 20.0 if n_fuga_disp_old >= 10 else (12.0 if n_fuga_disp_old >= 3 else (4.0 if n_fuga_disp_old >= 1 else 0.0))
        if n_c >= 2 and tot_val >= 100000.0:
            old_nc += 6.0
        old_full = min(100.0, old_nc + (min(65.0, 40.0 + (n_ceis_dur - 1) * 5.0) if n_ceis_dur > 0 else 0.0))
        old_nc = min(100.0, old_nc)

        # Live NEW BR-ACC v2 score + exact No-Sanctions ablation from live anomalies
        new_full = float(live.get("score_ponderado") or 0.0)
        live_anoms_nosanc = [
            AnomalyItem.model_validate(a)
            for a in (live.get("anomalias") or [])
            if a.get("tipo") not in SANCTION_TRAIL_TYPES
        ]
        # Compute live sanction deduction cleanly when sanction points exist in score_detalhes
        det = live.get("score_detalhes") or {}
        if "sancoes" in det and len(live_anoms_nosanc) == 0:
            new_nc = round(float(det.get("materialidade_concentrada") or 0.0), 1)
        elif "sancoes" not in det:
            new_nc = new_full
        else:
            # Subtract sanction + convergence difference conservatively using exact recomputation
            ctx_m = {
                "total_contracts": n_c,
                "total_contracts_with_dates": n_c,
                "total_competitive_contracts_with_dates": n_cdates,
                "total_value": tot_val,
                "max_org_value": max_ov,
                "max_org_share": max_sh,
                "active_years": len(years),
            }
            new_nc, _, _ = compute_weighted_risk_score(live_anoms_nosanc, context_metrics=ctx_m)

        y_list.append(is_t)
        s_old_full.append(old_full)
        s_old_noceis.append(old_nc)
        s_new_full.append(new_full)
        s_new_noceis.append(new_nc)
        X_ml.append([
            math.log1p(n_c), math.log1p(tot_val), math.log1p(max_val),
            math.log1p(n_orgs), max_sh, math.log1p(max_ov),
            n_cron_comp / (n_cdates + 5.0), n_rel_comp / (n_cdates + 5.0),
            n_fuga_disp / (n_c + 4.0), n_disp / (n_c + 4.0), math.log1p(n_frac),
            n_sp / (n_c + 4.0), n_adit25 / (n_c + 4.0), math.log1p(n_adit_any),
            math.log1p(r["n_emendas"]), r["partner_sanc"], r["partner_pub"],
            r["partner_fil"], r["partner_doa"], math.log1p(cap_ratio),
            len(years), new_nc,
        ])

    ya = np.array(y_list, dtype=int)
    X = np.array(X_ml, dtype=float)
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    ml_results = {}
    for mname, clf in [
        ("ml_l2_logreg_no_ceis", make_pipeline(StandardScaler(), LogisticRegression(C=0.3, max_iter=1000))),
        ("ml_random_forest_no_ceis", RandomForestClassifier(n_estimators=200, max_depth=5, min_samples_leaf=8, random_state=42)),
        ("ml_hist_gbdt_no_ceis", HistGradientBoostingClassifier(max_depth=3, min_samples_leaf=15, learning_rate=0.05, max_iter=100, random_state=42)),
    ]:
        oof = np.zeros(len(ya))
        for tr, va in skf.split(X, ya):
            clf.fit(X[tr], ya[tr])
            oof[va] = clf.predict_proba(X[va])[:, 1]
        ml_results[mname] = eval_ranking_metrics(ya, oof)

    payload = {
        "fifty_report_benchmark": fifty_block,
        "population_case_control": {
            "targets_count": int(ya.sum()),
            "controls_count": int(len(ya) - ya.sum()),
            "old_bracc_full": eval_ranking_metrics(ya, np.array(s_old_full)),
            "old_bracc_no_ceis": eval_ranking_metrics(ya, np.array(s_old_noceis)),
            "new_bracc_v2_full": eval_ranking_metrics(ya, np.array(s_new_full)),
            "new_bracc_v2_no_ceis": eval_ranking_metrics(ya, np.array(s_new_noceis)),
            **ml_results,
        },
        "elapsed_s": round(time.monotonic() - t0, 1),
    }

    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
