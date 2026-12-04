"""
Treino e Validação Temporal Estrita (Out-of-Time, Entity-Disjoint, No-CEIS)
da Camada Explicável de Aprendizado em Grafo Híbrido do BR-ACC.

Protocolo anti-vazamento:
- Treino / descoberta: EXCLUSIVAMENTE relatórios CGU de 2022–2024 (PNCP, prompt_version='v2.2'),
  com seleção de hiperparâmetro C via Stratified 5-Fold CV interno apenas em 2022–2024.
- Validação out-of-time: EXCLUSIVAMENTE relatórios CGU de 2025, com CNPJs
  estritamente disjuntos do treino (entity-disjoint) e controles aleatórios PNCP disjuntos.
- COFRE CEGO 2026: PROIBIDO consultar, listar ou pontuar entidades de 2026 neste script.
- ABLAÇÃO No-CEIS: sanções (CEIS/CNEP/CEPIM/Leniência) e sócios de empresas
  sancionadas são removidos integralmente antes de extrair scores e features ML,
  mantendo medição paralela de sensibilidade com sanções.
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
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.preprocessing import StandardScaler

BASE_TCC = Path(__file__).resolve().parent.parent.parent
BRACC_API_SRC = BASE_TCC / "br-acc" / "api" / "src"
if str(BRACC_API_SRC) not in sys.path:
    sys.path.insert(0, str(BRACC_API_SRC))

from bracc.services.tcc_diagnostic_service import diagnose_neighborhood
from bracc.services.tcc_hybrid_ml_service import (
    FEATURE_SPECS,
    extract_structural_feature_vector,
)

DB_PATH = BASE_TCC / "relatorios-cgu-open-source" / "data" / "cgu_lakehouse.db"
CYPHER_PATH = BASE_TCC / "br-acc" / "api" / "src" / "bracc" / "queries" / "tcc_diagnostico_entidade.cypher"
OUT_MODEL_JSON = BASE_TCC / "br-acc" / "api" / "data" / "hybrid_ml_model_2022_2024.json"
OUT_VAL_JSON = BASE_TCC / "relatorios-cgu-open-source" / "data" / "hybrid_ml_validation_2022_2025_tcc.json"

FEATURE_KEYS = [k for k, _ in FEATURE_SPECS]
FEATURE_LABELS = dict(FEATURE_SPECS)


def bootstrap_auc_ci(
    y_true: np.ndarray,
    y_score: np.ndarray,
    n_boot: int = 2000,
    seed: int = 42,
) -> tuple[float, float, float]:
    auc = float(roc_auc_score(y_true, y_score))
    rng = np.random.default_rng(seed)
    n = len(y_true)
    boots: list[float] = []
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        yt = y_true[idx]
        if yt.min() == yt.max():
            continue
        boots.append(float(roc_auc_score(yt, y_score[idx])))
    lo, hi = np.percentile(boots, [2.5, 97.5]) if boots else (auc, auc)
    return round(auc, 4), round(float(lo), 4), round(float(hi), 4)


def paired_bootstrap_delta_auc(
    y_true: np.ndarray,
    score_a: np.ndarray,
    score_b: np.ndarray,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Bootstrap pareado para diferença de ROC-AUC (score_a - score_b) com IC 95% e p-valor bicaudal."""
    obs_delta = float(roc_auc_score(y_true, score_a) - roc_auc_score(y_true, score_b))
    rng = np.random.default_rng(seed)
    n = len(y_true)
    diffs: list[float] = []
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        yt = y_true[idx]
        if yt.min() == yt.max():
            continue
        diffs.append(float(roc_auc_score(yt, score_a[idx]) - roc_auc_score(yt, score_b[idx])))
    arr = np.array(diffs, dtype=float)
    lo, hi = np.percentile(arr, [2.5, 97.5]) if len(arr) else (obs_delta, obs_delta)
    if len(arr):
        p_le = float(np.mean(arr <= 0.0))
        p_ge = float(np.mean(arr >= 0.0))
        p_val = min(1.0, 2.0 * min(p_le, p_ge))
    else:
        p_val = 1.0
    return {
        "delta_auc": round(obs_delta, 4),
        "ci95": [round(float(lo), 4), round(float(hi), 4)],
        "p_value": round(float(p_val), 4),
    }


def eval_ranking_metrics(
    y_true: np.ndarray,
    y_score: np.ndarray,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    auc, ci_lo, ci_hi = bootstrap_auc_ci(y_true, y_score, n_boot=n_boot, seed=seed)
    pr_auc = float(average_precision_score(y_true, y_score))
    base_rate = float(y_true.mean())
    order = np.argsort(-y_score, kind="mergesort")
    metrics: dict[str, Any] = {
        "roc_auc": auc,
        "roc_auc_ci95": [ci_lo, ci_hi],
        "pr_auc": round(pr_auc, 4),
    }
    for pct in (5, 10, 20):
        k = max(1, int(len(y_true) * pct / 100.0))
        prec = float(y_true[order[:k]].mean())
        metrics[f"lift_{pct}"] = round(prec / base_rate if base_rate > 0 else 0.0, 2)
        metrics[f"prec_{pct}_pct"] = round(prec * 100.0, 1)
    return metrics


def load_strict_temporal_targets() -> tuple[list[str], list[str], list[str], set[str], dict[str, Any]]:
    """Carrega alvos v2.2 de 2022–2024 e 2025 estritamente disjuntos, sem jamais consultar 2026."""
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    def _fetch_year_range(yr_min: int, yr_max: int) -> set[str]:
        assert yr_max <= 2025, "Cofre de 2026 bloqueado: proibido acessar published_year >= 2026!"
        rows = conn.execute(
            """
            SELECT DISTINCT j.cnpj, r.published_year
            FROM entity_llm_judgments j
            JOIN reports r ON r.id = j.report_id
            WHERE r.published_year BETWEEN ? AND ?
              AND j.prompt_version = 'v2.2'
              AND j.entity_role_llm IN ('ALVO_IRREGULARIDADE_CONFIRMADA', 'PARTICIPANTE_CONLUIO_COTACAO')
              AND j.cgu_status = 'CONFIRMADA'
              AND j.cnpj IS NOT NULL
            """,
            (yr_min, yr_max),
        ).fetchall()
        out: set[str] = set()
        for r in rows:
            assert int(r["published_year"]) <= 2025
            c = "".join(ch for ch in str(r["cnpj"] or "") if ch.isdigit())
            if len(c) == 14:
                out.add(c)
        return out

    t_22_24 = _fetch_year_range(2022, 2024)
    t_25_raw = _fetch_year_range(2025, 2025)
    t_25_disjoint = t_25_raw - t_22_24
    assert not (t_22_24 & t_25_disjoint), "Violação entity-disjoint entre 2022–2024 e 2025!"

    seen_2022_2025 = sorted(t_22_24 | t_25_raw)

    # Estatísticas agregadas de qualidade literal v2.2 em 2022–2025 (cofre 2026 intacto)
    qv_row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_judgments,
            SUM(CASE WHEN j.quote_verified = 1 THEN 1 ELSE 0 END) AS verified_quotes,
            COUNT(DISTINCT r.id) AS reports_count
        FROM entity_llm_judgments j
        JOIN reports r ON r.id = j.report_id
        WHERE r.published_year BETWEEN 2022 AND 2025
          AND j.prompt_version = 'v2.2'
        """
    ).fetchone()
    tot_j = int(qv_row["total_judgments"] or 0)
    ver_q = int(qv_row["verified_quotes"] or 0)
    corpus_stats: dict[str, Any] = {
        "reports_2022_2025_with_judgments": int(qv_row["reports_count"] or 0),
        "entity_judgments_2022_2025": tot_j,
        "quote_verified_count_2022_2025": ver_q,
        "quote_verified_pct_2022_2025": round(100.0 * ver_q / max(1, tot_j), 2),
        "train_raw_count": len(t_22_24),
        "val25_raw_total_count": len(t_25_raw),
        "val25_raw_disjoint_count": len(t_25_disjoint),
    }

    # Lista global anônima apenas para garantir que controles aleatórios nunca apareçam na CGU
    all_cgu = {
        "".join(ch for ch in str(r[0] or "") if ch.isdigit())
        for r in conn.execute(
            "SELECT DISTINCT normalized_value FROM report_entities WHERE entity_type IN ('CNPJ','CNPJ_DIGITO_DIVERGENTE') "
            "UNION SELECT DISTINCT cnpj FROM entity_llm_judgments"
        ).fetchall()
    }
    conn.close()
    return sorted(t_22_24), sorted(t_25_disjoint), seen_2022_2025, all_cgu, corpus_stats


def strip_sanctions_for_no_ceis(records: list[dict[str, Any]], *, drop_bidding: bool = False) -> list[dict[str, Any]]:
    """Remove sanções (No-CEIS) e opcionalmente bidding_signals para ablação limpa."""
    cleaned: list[dict[str, Any]] = []
    for row in records:
        r = dict(row)
        r["sancoes"] = []
        net = dict(r.get("network_signals") or {})
        net["shared_sanctioned_firms"] = []
        r["network_signals"] = net
        if drop_bidding:
            r["bidding_signals"] = {}
        cleaned.append(r)
    return cleaned


def main() -> None:
    t0 = time.monotonic()
    train_raw, val25_raw, seen_2022_2025, all_cgu_cnpjs, corpus_stats = load_strict_temporal_targets()

    env = dotenv_values(BASE_TCC / "br-acc" / ".env")
    driver = GraphDatabase.driver(
        env.get("NEO4J_URI", "bolt://127.0.0.1:7687"),
        auth=(env.get("NEO4J_USER", "neo4j"), env.get("NEO4J_PASSWORD", "changeme")),
    )
    cypher = CYPHER_PATH.read_text(encoding="utf-8")

    with driver.session(database=env.get("NEO4J_DATABASE", "neo4j")) as s:
        def _count_neo4j_any(cnpjs: list[str]) -> int:
            rows = s.run(
                """
                UNWIND $cnpjs AS cnpj
                MATCH (f:Fornecedor {cnpj: cnpj})
                RETURN count(DISTINCT f.cnpj) AS n
                """,
                cnpjs=cnpjs,
            ).data()
            return int(rows[0]["n"]) if rows else 0

        def _filter_pncp(cnpjs: list[str]) -> list[str]:
            rows = s.run(
                """
                UNWIND $cnpjs AS cnpj
                MATCH (f:Fornecedor {cnpj: cnpj})
                WHERE EXISTS { (f)-[:ASSINOU]->(c:Contrato) WHERE c.fonte = 'PNCP' OR c.source = 'PNCP' }
                RETURN DISTINCT f.cnpj AS cnpj
                """,
                cnpjs=cnpjs,
            ).data()
            return sorted(r["cnpj"] for r in rows)

        train_any_n = _count_neo4j_any(train_raw)
        val_any_n = _count_neo4j_any(val25_raw)
        train_targets = _filter_pncp(train_raw)
        val_targets = _filter_pncp(val25_raw)
        assert not (set(train_targets) & set(val_targets)), "Contaminação entity-disjoint pós-PNCP!"

        corpus_stats.update(
            {
                "train_2022_2024_neo4j_any": train_any_n,
                "train_2022_2024_neo4j_any_pct": round(100.0 * train_any_n / max(1, len(train_raw)), 1),
                "train_2022_2024_pncp": len(train_targets),
                "train_2022_2024_pncp_pct": round(100.0 * len(train_targets) / max(1, len(train_raw)), 1),
                "val_2025_disjoint_neo4j_any": val_any_n,
                "val_2025_disjoint_neo4j_any_pct": round(100.0 * val_any_n / max(1, len(val25_raw)), 1),
                "val_2025_disjoint_pncp": len(val_targets),
                "val_2025_disjoint_pncp_pct": round(100.0 * len(val_targets) / max(1, len(val25_raw)), 1),
            }
        )

        # Amostragem uniforme estratificada por prefixo CNPJ sobre todos os 100 prefixos
        rng = np.random.default_rng(42)
        prefixes = [f"{i:02d}" for i in range(100)]
        rng.shuffle(prefixes)
        sampled_ctrls: list[str] = []
        seen_ctrls: set[str] = set()
        for px in prefixes:
            rows = s.run(
                """
                MATCH (f:Fornecedor)
                WHERE f.cnpj STARTS WITH $px AND size(f.cnpj) = 14
                WITH f LIMIT 160
                WHERE EXISTS { (f)-[:ASSINOU]->(c:Contrato) WHERE c.fonte = 'PNCP' OR c.source = 'PNCP' }
                RETURN f.cnpj AS cnpj LIMIT 30
                """,
                px=px,
            ).data()
            for r in rows:
                c = r["cnpj"]
                if c not in all_cgu_cnpjs and c not in seen_ctrls:
                    seen_ctrls.add(c)
                    sampled_ctrls.append(c)

        assert len(sampled_ctrls) >= 2000, f"Amostra de controles insuficiente: {len(sampled_ctrls)} < 2000"
        rng.shuffle(sampled_ctrls)
        train_controls = sampled_ctrls[:1000]
        val_controls = sampled_ctrls[1000:1500]
        reserved_2026_controls = sampled_ctrls[1500:2000]

        assert not (set(train_controls) & set(val_controls))
        assert not (set(train_controls) & set(reserved_2026_controls))
        assert not (set(val_controls) & set(reserved_2026_controls))

    print(
        f"Cohorts PNCP (vault 2026 LOCKED): "
        f"TRAIN 2022–2024 targets={len(train_targets)} vs controls={len(train_controls)} | "
        f"VAL 2025 entity-disjoint targets={len(val_targets)} vs controls={len(val_controls)} | "
        f"RESERVED 2026 controls={len(reserved_2026_controls)} (unscored)"
    )

    all_cnpjs = sorted(set(train_targets) | set(train_controls) | set(val_targets) | set(val_controls))
    assert not (set(all_cnpjs) & set(reserved_2026_controls))

    def _extract_entity(cnpj: str) -> tuple[str, dict[str, Any]]:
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
        return cnpj, {
            "v2_no_ceis": float(diag_v2.score_ponderado),
            "v3_no_ceis": float(diag_v3.score_ponderado),
            "v2_with_ceis": float(diag_ceis_v2.score_ponderado),
            "v3_with_ceis": float(diag_ceis_v3.score_ponderado),
            "trails_v3": [a.tipo for a in diag_v3.anomalias],
            "features": [feats[k] for k in FEATURE_KEYS],
        }

    extracted: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_extract_entity, c): c for c in all_cnpjs}
        for fut in as_completed(futs):
            cnpj, res = fut.result()
            extracted[cnpj] = res
    driver.close()

    def _build_arrays(pos_cnpjs: list[str], neg_cnpjs: list[str]):
        c_list = pos_cnpjs + neg_cnpjs
        y = np.array([1] * len(pos_cnpjs) + [0] * len(neg_cnpjs), dtype=int)
        X = np.array([extracted[c]["features"] for c in c_list], dtype=float)
        v2 = np.array([extracted[c]["v2_no_ceis"] for c in c_list], dtype=float)
        v3 = np.array([extracted[c]["v3_no_ceis"] for c in c_list], dtype=float)
        v2_ceis = np.array([extracted[c]["v2_with_ceis"] for c in c_list], dtype=float)
        v3_ceis = np.array([extracted[c]["v3_with_ceis"] for c in c_list], dtype=float)
        return y, X, v2, v3, v2_ceis, v3_ceis

    y_tr, X_tr, v2_tr, v3_tr, v2_ceis_tr, v3_ceis_tr = _build_arrays(train_targets, train_controls)
    y_val, X_val, v2_val, v3_val, v2_ceis_val, v3_ceis_val = _build_arrays(val_targets, val_controls)

    # Selecionar hiperparâmetro C ESTRITAMENTE via 5-fold CV no treino 2022–2024 (nunca olhar para 2025!)
    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    best_c = 0.25
    best_cv_auc = -1.0
    best_oof_probs = np.zeros(len(y_tr), dtype=float)
    cv_c_grid: dict[str, float] = {}
    for cand_c in (0.01, 0.05, 0.1, 0.25, 0.5, 1.0):
        oof = np.zeros(len(y_tr), dtype=float)
        for tr_idx, te_idx in cv.split(X_tr, y_tr):
            sc = StandardScaler().fit(X_tr[tr_idx])
            clf = LogisticRegression(C=cand_c, class_weight="balanced", max_iter=1000, random_state=42)
            clf.fit(sc.transform(X_tr[tr_idx]), y_tr[tr_idx])
            oof[te_idx] = clf.predict_proba(sc.transform(X_tr[te_idx]))[:, 1]
        auc_c = float(roc_auc_score(y_tr, oof))
        cv_c_grid[str(cand_c)] = round(auc_c, 4)
        if auc_c > best_cv_auc:
            best_cv_auc = auc_c
            best_c = cand_c
            best_oof_probs = oof

    # Ajustar modelo final em 100% do treino 2022–2024 com o melhor C selecionado no CV interno
    scaler = StandardScaler().fit(X_tr)
    clf_final = LogisticRegression(C=best_c, class_weight="balanced", max_iter=1000, random_state=42)
    clf_final.fit(scaler.transform(X_tr), y_tr)

    ml_val_probs = clf_final.predict_proba(scaler.transform(X_val))[:, 1] * 100.0
    ml_tr_oof_100 = best_oof_probs * 100.0
    ens_tr = 0.5 * v3_tr + 0.5 * ml_tr_oof_100
    ens_val = 0.5 * v3_val + 0.5 * ml_val_probs

    ens_ceis_tr = 0.5 * v3_ceis_tr + 0.5 * ml_tr_oof_100
    ens_ceis_val = 0.5 * v3_ceis_val + 0.5 * ml_val_probs

    frozen_at_utc = datetime.now(timezone.utc).isoformat()
    # Exportar modelo JSON puro (zero dependência de numpy/sklearn na API)
    model_artifact = {
        "model_type": "l2_logistic_regression_standardized",
        "trained_window": "2022-2024",
        "prompt_version": "v2.2",
        "frozen_at_utc": frozen_at_utc,
        "vault_2026_locked": True,
        "no_ceis": True,
        "regularization_C": best_c,
        "train_n_targets": len(train_targets),
        "train_n_controls": len(train_controls),
        "features": FEATURE_KEYS,
        "means": [round(float(m), 8) for m in scaler.mean_],
        "scales": [round(float(s), 8) for s in scaler.scale_],
        "weights": [round(float(w), 8) for w in clf_final.coef_[0]],
        "intercept": round(float(clf_final.intercept_[0]), 8),
    }
    OUT_MODEL_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_MODEL_JSON.write_text(json.dumps(model_artifact, indent=2, ensure_ascii=False), encoding="utf-8")
    model_sha256 = hashlib.sha256(OUT_MODEL_JSON.read_bytes()).hexdigest()

    # Ranking de coeficientes padronizados para interpretabilidade
    coef_table = sorted(
        [
            {
                "feature": k,
                "label": FEATURE_LABELS[k],
                "standardized_coef": round(float(w), 4),
            }
            for k, w in zip(FEATURE_KEYS, clf_final.coef_[0])
        ],
        key=lambda x: abs(x["standardized_coef"]),
        reverse=True,
    )

    # Prevalência das 4 novas trilhas ENVIOU_PROPOSTA no treino vs validação
    def _bidding_rates(cnpjs: list[str]) -> dict[str, Any]:
        trails = (
            "LICITANTE_UNICO_COMPETITIVO",
            "CANCELAMENTO_CONCORRENTE_EDITAL",
            "CO_VENCEDOR_RECORRENTE_COMPETITIVO",
            "PROPOSTA_NO_TETO_COMPETITIVO",
        )
        return {
            t: round(100.0 * sum(1 for c in cnpjs if t in extracted[c]["trails_v3"]) / max(1, len(cnpjs)), 1)
            for t in trails
        }

    def _lift_table(t_cnpjs: list[str], c_cnpjs: list[str]) -> dict[str, Any]:
        rt = _bidding_rates(t_cnpjs)
        rc = _bidding_rates(c_cnpjs)
        return {
            k: {
                "target_pct": rt[k],
                "control_pct": rc[k],
                "lift": round(rt[k] / rc[k], 2) if rc[k] > 0 else None,
            }
            for k in rt
        }

    report = {
        "protocol": {
            "train_window": "2022-2024",
            "val_window": "2025 (out-of-time, entity-disjoint)",
            "prompt_version": "v2.2",
            "vault_2026_locked": True,
            "no_ceis": True,
            "domain": "PNCP",
            "n_boot": 2000,
            "seed": 42,
            "selected_C_via_2022_2024_cv": best_c,
            "cv_roc_auc_by_C": cv_c_grid,
            "frozen_at_utc": frozen_at_utc,
            "model_sha256": model_sha256,
        },
        "corpus_coverage_2022_2025": corpus_stats,
        "sample_sizes": {
            "train_targets_2022_2024": len(train_targets),
            "train_controls_pncp": len(train_controls),
            "val_2025_targets_disjoint": len(val_targets),
            "val_2025_controls_disjoint": len(val_controls),
            "reserved_2026_controls_count": len(reserved_2026_controls),
        },
        "train_target_cnpjs_count": len(train_targets),
        "val_2025_target_cnpjs_count": len(val_targets),
        "train_2022_2024_cv5_no_ceis": {
            "motor_v2_sem_enviou_proposta": eval_ranking_metrics(y_tr, v2_tr),
            "motor_v3_com_enviou_proposta": eval_ranking_metrics(y_tr, v3_tr),
            "ml_hibrido_l2_logreg_oof": eval_ranking_metrics(y_tr, ml_tr_oof_100),
            "ensemble_05_v3_05_ml_oof": eval_ranking_metrics(y_tr, ens_tr),
        },
        "val_2025_out_of_time_entity_disjoint_no_ceis": {
            "motor_v2_sem_enviou_proposta": eval_ranking_metrics(y_val, v2_val),
            "motor_v3_com_enviou_proposta": eval_ranking_metrics(y_val, v3_val),
            "ml_hibrido_l2_logreg": eval_ranking_metrics(y_val, ml_val_probs),
            "ensemble_05_v3_05_ml": eval_ranking_metrics(y_val, ens_val),
        },
        "paired_comparisons": {
            "train_2022_2024_cv5": {
                "v3_vs_v2": paired_bootstrap_delta_auc(y_tr, v3_tr, v2_tr),
                "ensemble_vs_v2": paired_bootstrap_delta_auc(y_tr, ens_tr, v2_tr),
                "ensemble_vs_v3": paired_bootstrap_delta_auc(y_tr, ens_tr, v3_tr),
            },
            "val_2025_entity_disjoint": {
                "v3_vs_v2": paired_bootstrap_delta_auc(y_val, v3_val, v2_val),
                "ensemble_vs_v2": paired_bootstrap_delta_auc(y_val, ens_val, v2_val),
                "ensemble_vs_v3": paired_bootstrap_delta_auc(y_val, ens_val, v3_val),
            },
        },
        "with_ceis_sensitivity": {
            "train_2022_2024": {
                "motor_v2_with_ceis_roc_auc": round(float(roc_auc_score(y_tr, v2_ceis_tr)), 4),
                "motor_v2_delta_ceis": round(float(roc_auc_score(y_tr, v2_ceis_tr) - roc_auc_score(y_tr, v2_tr)), 4),
                "motor_v3_with_ceis_roc_auc": round(float(roc_auc_score(y_tr, v3_ceis_tr)), 4),
                "motor_v3_delta_ceis": round(float(roc_auc_score(y_tr, v3_ceis_tr) - roc_auc_score(y_tr, v3_tr)), 4),
                "ensemble_with_ceis_roc_auc": round(float(roc_auc_score(y_tr, ens_ceis_tr)), 4),
                "ensemble_delta_ceis": round(float(roc_auc_score(y_tr, ens_ceis_tr) - roc_auc_score(y_tr, ens_tr)), 4),
            },
            "val_2025": {
                "motor_v2_with_ceis_roc_auc": round(float(roc_auc_score(y_val, v2_ceis_val)), 4),
                "motor_v2_delta_ceis": round(float(roc_auc_score(y_val, v2_ceis_val) - roc_auc_score(y_val, v2_val)), 4),
                "motor_v3_with_ceis_roc_auc": round(float(roc_auc_score(y_val, v3_ceis_val)), 4),
                "motor_v3_delta_ceis": round(float(roc_auc_score(y_val, v3_ceis_val) - roc_auc_score(y_val, v3_val)), 4),
                "ensemble_with_ceis_roc_auc": round(float(roc_auc_score(y_val, ens_ceis_val)), 4),
                "ensemble_delta_ceis": round(float(roc_auc_score(y_val, ens_ceis_val) - roc_auc_score(y_val, ens_val)), 4),
            },
        },
        "bidding_trail_rates_pct": {
            "train_targets": _bidding_rates(train_targets),
            "train_controls": _bidding_rates(train_controls),
            "val_2025_targets": _bidding_rates(val_targets),
            "val_2025_controls": _bidding_rates(val_controls),
            "train_lifts": _lift_table(train_targets, train_controls),
            "val_2025_lifts": _lift_table(val_targets, val_controls),
        },
        "top_ml_coefficients": coef_table[:15],
        "reserved_2026_controls": reserved_2026_controls,
        "seen_2022_2025_target_cnpjs": seen_2022_2025,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    OUT_VAL_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    # Imprimir resumo compacto sem despejar listas extensas de CNPJs
    summary_out = {k: v for k, v in report.items() if k not in ("reserved_2026_controls", "seen_2022_2025_target_cnpjs")}
    print(json.dumps(summary_out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
