"""
Ablação Diagnóstica de Porte Financeiro vs. Trilhas Normativas/Competitivas (2022–2025).

Protocolo estrito anti-vazamento:
- Usa EXCLUSIVAMENTE as partições de treino (2022–2024, CV-5) e validação out-of-time
  entity-disjoint (2025), idênticas às de train_bracc_hybrid_ml_tcc.py.
- COFRE CEGO 2026: PROIBIDO consultar, listar ou pontuar entidades de 2026.
- NÃO altera hybrid_ml_model_2022_2024.json nem hybrid_ml_validation_2022_2025_tcc.json.
"""

from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
from dotenv import dotenv_values
from neo4j import GraphDatabase
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.preprocessing import StandardScaler

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from train_bracc_hybrid_ml_tcc import (
    BASE_TCC,
    CYPHER_PATH,
    FEATURE_KEYS,
    diagnose_neighborhood,
    eval_ranking_metrics,
    extract_structural_feature_vector,
    load_strict_temporal_targets,
    paired_bootstrap_delta_auc,
    strip_sanctions_for_no_ceis,
)

OUT_ABLATION_JSON = (
    BASE_TCC / "relatorios-cgu-open-source" / "data" / "ablation_size_vs_trails_2022_2025_tcc.json"
)


def fit_and_eval_subset(
    X_tr_full: np.ndarray,
    y_tr: np.ndarray,
    X_val_full: np.ndarray,
    y_val: np.ndarray,
    feat_subset: list[str],
    fixed_c: float | None = 0.05,
) -> tuple[dict[str, Any], np.ndarray, np.ndarray]:
    idx = [FEATURE_KEYS.index(k) for k in feat_subset]
    X_tr = X_tr_full[:, idx]
    X_val = X_val_full[:, idx]

    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    c_candidates = (fixed_c,) if fixed_c is not None else (0.01, 0.05, 0.1, 0.25, 0.5, 1.0)
    best_c = c_candidates[0]
    best_auc = -1.0
    best_oof = np.zeros(len(y_tr), dtype=float)

    for cand_c in c_candidates:
        oof = np.zeros(len(y_tr), dtype=float)
        for tr_i, te_i in cv.split(X_tr, y_tr):
            sc = StandardScaler().fit(X_tr[tr_i])
            clf = LogisticRegression(C=cand_c, class_weight="balanced", max_iter=1000, random_state=42)
            clf.fit(sc.transform(X_tr[tr_i]), y_tr[tr_i])
            oof[te_i] = clf.predict_proba(sc.transform(X_tr[te_i]))[:, 1]
        auc_c = float(roc_auc_score(y_tr, oof))
        if auc_c > best_auc:
            best_auc = auc_c
            best_c = cand_c
            best_oof = oof

    scaler = StandardScaler().fit(X_tr)
    clf_final = LogisticRegression(C=best_c, class_weight="balanced", max_iter=1000, random_state=42)
    clf_final.fit(scaler.transform(X_tr), y_tr)
    val_probs = clf_final.predict_proba(scaler.transform(X_val))[:, 1]

    res = {
        "n_features": len(feat_subset),
        "features": feat_subset,
        "selected_C": best_c,
        "train_2022_2024_cv5": eval_ranking_metrics(y_tr, best_oof * 100.0),
        "val_2025_out_of_time": eval_ranking_metrics(y_val, val_probs * 100.0),
    }
    return res, best_oof * 100.0, val_probs * 100.0


def main() -> None:
    t0 = time.monotonic()
    train_raw, val25_raw, _seen, all_cgu_cnpjs, _stats = load_strict_temporal_targets()

    env = dotenv_values(BASE_TCC / "br-acc" / ".env")
    driver = GraphDatabase.driver(
        env.get("NEO4J_URI", "bolt://127.0.0.1:7687"),
        auth=(env.get("NEO4J_USER", "neo4j"), env.get("NEO4J_PASSWORD", "changeme")),
    )
    cypher = CYPHER_PATH.read_text(encoding="utf-8")

    with driver.session(database=env.get("NEO4J_DATABASE", "neo4j")) as s:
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

        train_targets = _filter_pncp(train_raw)
        val_targets = _filter_pncp(val25_raw)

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

        rng.shuffle(sampled_ctrls)
        train_controls = sampled_ctrls[:1000]
        val_controls = sampled_ctrls[1000:1500]

    all_cnpjs = sorted(set(train_targets) | set(train_controls) | set(val_targets) | set(val_controls))

    def _extract_entity(cnpj: str) -> tuple[str, list[float]]:
        with driver.session(database=env.get("NEO4J_DATABASE", "neo4j")) as s:
            records = [dict(r) for r in s.run(cypher, entity_id=cnpj).data()]
        rec_no_ceis_v3 = strip_sanctions_for_no_ceis(records, drop_bidding=False)
        diag_v3 = diagnose_neighborhood(rec_no_ceis_v3)
        first = records[0] if records else {}
        center_props = first.get("center_props") or {}
        net_sig = first.get("network_signals") or {}
        bid_sig = first.get("bidding_signals") or {}

        seen_c: set[str] = set()
        n_c = n_d = n_cd = 0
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
        return cnpj, [feats[k] for k in FEATURE_KEYS]

    extracted: dict[str, list[float]] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_extract_entity, c): c for c in all_cnpjs}
        for fut in as_completed(futs):
            cnpj, vec = fut.result()
            extracted[cnpj] = vec
    driver.close()

    y_tr = np.array([1] * len(train_targets) + [0] * len(train_controls), dtype=int)
    X_tr = np.array([extracted[c] for c in (train_targets + train_controls)], dtype=float)
    y_val = np.array([1] * len(val_targets) + [0] * len(val_controls), dtype=int)
    X_val = np.array([extracted[c] for c in (val_targets + val_controls)], dtype=float)

    porte_2 = ["log_avg_val", "log_n_contracts"]
    escala_5 = ["log_avg_val", "log_n_contracts", "log_val_propostas", "log_n_comp_editais", "active_years"]
    sem_porte_25 = [k for k in FEATURE_KEYS if k not in porte_2]
    apenas_trilhas_rede_22 = [k for k in FEATURE_KEYS if k not in escala_5]

    subsets = {
        "porte_2_c005": (porte_2, 0.05),
        "porte_2_cvC": (porte_2, None),
        "escala_5_cvC": (escala_5, None),
        "sem_porte_25_cvC": (sem_porte_25, None),
        "apenas_trilhas_rede_22_cvC": (apenas_trilhas_rede_22, None),
        "completo_27_c005": (FEATURE_KEYS, 0.05),
    }

    results: dict[str, Any] = {}
    scores_tr: dict[str, np.ndarray] = {}
    scores_val: dict[str, np.ndarray] = {}

    for name, (cols, c_fix) in subsets.items():
        res, s_tr, s_val = fit_and_eval_subset(X_tr, y_tr, X_val, y_val, cols, fixed_c=c_fix)
        results[name] = res
        scores_tr[name] = s_tr
        scores_val[name] = s_val

    paired = {
        "train_2022_2024_cv5": {
            "completo_vs_porte_2_c005": paired_bootstrap_delta_auc(
                y_tr, scores_tr["completo_27_c005"], scores_tr["porte_2_c005"]
            ),
            "completo_vs_porte_2_cvC": paired_bootstrap_delta_auc(
                y_tr, scores_tr["completo_27_c005"], scores_tr["porte_2_cvC"]
            ),
            "completo_vs_escala_5_cvC": paired_bootstrap_delta_auc(
                y_tr, scores_tr["completo_27_c005"], scores_tr["escala_5_cvC"]
            ),
            "completo_vs_trilhas_rede_22": paired_bootstrap_delta_auc(
                y_tr, scores_tr["completo_27_c005"], scores_tr["apenas_trilhas_rede_22_cvC"]
            ),
        },
        "val_2025_out_of_time": {
            "completo_vs_porte_2_c005": paired_bootstrap_delta_auc(
                y_val, scores_val["completo_27_c005"], scores_val["porte_2_c005"]
            ),
            "completo_vs_porte_2_cvC": paired_bootstrap_delta_auc(
                y_val, scores_val["completo_27_c005"], scores_val["porte_2_cvC"]
            ),
            "completo_vs_escala_5_cvC": paired_bootstrap_delta_auc(
                y_val, scores_val["completo_27_c005"], scores_val["escala_5_cvC"]
            ),
            "completo_vs_trilhas_rede_22": paired_bootstrap_delta_auc(
                y_val, scores_val["completo_27_c005"], scores_val["apenas_trilhas_rede_22_cvC"]
            ),
        },
    }

    report = {
        "protocol": {
            "train_window": "2022-2024 (CV-5)",
            "val_window": "2025 (out-of-time, entity-disjoint)",
            "vault_2026_locked": True,
            "no_ceis": True,
            "n_train": {"targets": len(train_targets), "controls": len(train_controls)},
            "n_val_2025": {"targets": len(val_targets), "controls": len(val_controls)},
        },
        "subsets": results,
        "paired_bootstrap": paired,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }

    OUT_ABLATION_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
