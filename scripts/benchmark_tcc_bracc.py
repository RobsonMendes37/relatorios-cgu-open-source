"""
Publication-Grade TCC Benchmark (v2.0): CGU Audit Lakehouse (17,659 reports) vs. Live BR-ACC Graph.

Upgrades over v1:
1. Strict company-level ground truth (entity_role='ALVO_ACHADO' AND is_negated=0) — eliminates
   report-level contamination from CONTEXTO_GERAL / AFASTADO_NEGACAO entities.
2. Stratified positive cohorts: CGU_ALVO_EXPLICITO, CGU_ALVO_APURACAO, CGU_ALVO_REINCIDENTE (>=2 reports).
3. Unbiased uniform federal control sample drawn across ALL rows of contratos.csv (excluding all
   60k+ CGU-mentioned CNPJs), sized to match positives cleanly (default n=1000).
4. Zero-temporal-leakage Ex-Ante evaluation: strips post-CGU anomalies (especially CEIS sanctions
   starting on/after earliest_cgu_date) and quantifies Early Warning lead time (median/IQR months).
5. Single-trail ablation (Lift, Odds Ratio, Fisher p-value per BR-ACC trail) + No-CEIS ablation.
6. Publication metrics: ROC-AUC with 95% Bootstrap CI (1,000x), PR-AUC (Average Precision),
   Lift@Top-5%/10%/20%, Mann-Whitney U, and 5-fold CV logistic upper-bound check.
7. Resumable JSONL API diagnostic cache (data/benchmark_tcc_cache.jsonl) for instant re-analysis.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sqlite3
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from typing import Any

from cgu_lakehouse.config import DATA_DIR, DB_PATH
from cgu_lakehouse.parsers.validators import is_public_organ_name, is_valid_cnpj

DEFAULT_BRACC_CONTRATOS = (
    Path(__file__).resolve().parent.parent.parent
    / "br-acc"
    / "etl"
    / "data"
    / "transparencia"
    / "contratos.csv"
)
DEFAULT_CACHE_PATH = DATA_DIR / "benchmark_tcc_cache.jsonl"
DEFAULT_OUTPUT_JSON = DATA_DIR / "benchmark_tcc_results.json"

EXCLUDED_PUBLIC_CNPJS = {
    "00000000000191",  # Banco do Brasil
    "00360305000104",  # Caixa Economica Federal
    "00394460000141",  # Ministerio da Fazenda
    "00394460005887",  # RFB
    "08829974000194",  # ICMBio
    "34028316000103",  # Correios
    "33000167000101",  # Petrobras
}

RE_BR_DATE = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
RE_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
RE_GRAPH_PUBLIC = re.compile(
    r"\b(?:PREFEITURA|MUNICIPIO\s+DE|FUNDO\s+MUNICIPAL|FUNDO\s+ESTADUAL|SECRETARIA\s+DE\s+ESTADO|"
    r"MINISTERIO|UNIVERSIDADE\s+FEDERAL|INSTITUTO\s+FEDERAL|TRIBUNAL|DEFENSORIA|"
    r"CAMARA\s+MUNICIPAL|GOVERNO\s+DO\s+ESTADO|AUTARQUIA|CONS[ÓO]RCIO\s+P[ÚU]BLICO)\b",
    re.IGNORECASE,
)

CARTEL_TRAILS = {
    "cartel_comunidades",
    "colusao_cartel_cluster_louvain",
    "conluio_propostas_socios_comuns",
    "cover_bidding",
    "triade_conluio_triangulo_licitatorio",
    "conluio_societario",
    "empresas_espelho",
}
ELECTORAL_TRAILS = {
    "conflito_interesses_doacao",
    "triangulo_doador_contratado",
    "candidato_contratou_fornecedor_campanha",
    "candidato_socio_contratado",
    "ciclos_financeiros",
}
SANCTION_TRAILS = {"INIDONEIDADE_CEIS", "sancao_cnep", "emenda_fornecedor_sancionado"}
PRICE_TRAILS = {"SOBREPRECO", "outliers_preco_compras", "jogo_planilha_aditivos", "estouro_aditivos"}
DEP_TRAILS = {
    "DEPENDENCIA_MUNICIPAL",
    "concentracao",
    "hiperconcentracao_orgao",
    "concentracao_orgao_fornecedor",
}


def parse_any_date(value: str | None) -> date | None:
    if not value:
        return None
    s = str(value).strip()
    m_br = RE_BR_DATE.search(s)
    if m_br:
        try:
            return date(int(m_br.group(3)), int(m_br.group(2)), int(m_br.group(1)))
        except ValueError:
            pass
    m_iso = RE_ISO_DATE.search(s)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass
    return None


def extract_anomaly_event_date(anom: dict[str, Any]) -> date | None:
    """Extracts the earliest/authoritative factual date for an anomaly item (for ex-ante filtering)."""
    det = anom.get("detalhes") or {}
    t = anom.get("tipo", "")
    if t == "INIDONEIDADE_CEIS":
        # Both sanction start and contract signing must precede CGU report for strict ex-ante
        d_sanc = parse_any_date(det.get("vigencia_sancao_inicio"))
        d_ass = parse_any_date(det.get("data_assinatura"))
        dates = [d for d in (d_sanc, d_ass) if d is not None]
        return max(dates) if dates else None

    for key in ("data_assinatura", "data_publicacao", "data_inicio", "data"):
        d = parse_any_date(det.get(key))
        if d is not None:
            return d

    # Fallback: look inside explicacao_fato for DD/MM/YYYY
    return parse_any_date(anom.get("explicacao_fato"))


def compute_weighted_score_from_anomalies(
    anoms: list[dict[str, Any]],
    exclude_sanctions: bool = False,
) -> tuple[float, str, dict[str, float]]:
    """
    Mirrors live BR-ACC compute_weighted_risk_score (0-100) so we can run exact ablations
    (ex-ante temporal cutoff and no-CEIS structural graph test).
    """
    if exclude_sanctions:
        anoms = [a for a in anoms if a.get("tipo") not in SANCTION_TRAILS]
    if not anoms:
        return 0.0, "BAIXO", {}

    counts: dict[str, int] = {}
    dispensa_fuga_count = 0
    inexig_fuga_count = 0
    max_sobrepreco_pct = 0.0

    for a in anoms:
        t = a.get("tipo", "")
        counts[t] = counts.get(t, 0) + 1
        det = a.get("detalhes") or {}
        if t == "FUGA_MODALIDADE":
            mod = str(det.get("modalidade") or "").lower()
            if "inexigibilidade" in mod:
                inexig_fuga_count += 1
            else:
                dispensa_fuga_count += 1
        elif t == "SOBREPRECO":
            try:
                pct = float(det.get("acrescimo_percentual") or 0.0)
                if pct > max_sobrepreco_pct:
                    max_sobrepreco_pct = pct
            except (ValueError, TypeError):
                pass

    score = 0.0
    breakdown: dict[str, float] = {}

    n_ceis = sum(counts.get(k, 0) for k in SANCTION_TRAILS)
    if n_ceis > 0:
        pts = min(65.0, 40.0 + (n_ceis - 1) * 5.0)
        score += pts
        breakdown["sancoes"] = pts

    n_sp = sum(counts.get(k, 0) for k in PRICE_TRAILS)
    if n_sp > 0:
        pts = min(45.0, 22.0 + (n_sp - 1) * 4.0 + (8.0 if max_sobrepreco_pct >= 50.0 else 0.0))
        score += pts
        breakdown["sobrepreco_aditivos"] = pts

    n_cartel = sum(counts.get(k, 0) for k in CARTEL_TRAILS)
    if n_cartel > 0:
        pts = min(40.0, 26.0 + (n_cartel - 1) * 7.0)
        score += pts
        breakdown["cartel_conluio"] = pts

    n_elec = sum(counts.get(k, 0) for k in ELECTORAL_TRAILS)
    if n_elec > 0:
        pts = min(35.0, 20.0 + (n_elec - 1) * 6.0)
        score += pts
        breakdown["conflito_ciclos"] = pts

    n_cron = counts.get("CRONOLOGIA_REVERSA", 0)
    pts_cron = 26.0 if n_cron >= 10 else (16.0 if n_cron >= 3 else (7.0 if n_cron >= 1 else 0.0))
    if pts_cron:
        score += pts_cron
        breakdown["cronologia_reversa"] = pts_cron

    n_rel = counts.get("EDITAL_RELAMPAGO", 0)
    pts_rel = 22.0 if n_rel >= 10 else (13.0 if n_rel >= 3 else (5.0 if n_rel >= 1 else 0.0))
    if pts_rel:
        score += pts_rel
        breakdown["edital_relampago"] = pts_rel

    if dispensa_fuga_count >= 10:
        pts_fuga = 20.0
    elif dispensa_fuga_count >= 3:
        pts_fuga = 12.0
    elif dispensa_fuga_count >= 1:
        pts_fuga = 4.0
    elif inexig_fuga_count >= 5:
        pts_fuga = 5.0
    else:
        pts_fuga = 0.0
    if pts_fuga:
        score += pts_fuga
        breakdown["fuga_dispensa"] = pts_fuga

    n_dep = sum(counts.get(k, 0) for k in DEP_TRAILS)
    if n_dep > 0:
        pts = min(18.0, 6.0 + (n_dep - 1) * 4.0)
        score += pts
        breakdown["concentracao"] = pts

    covered = (
        SANCTION_TRAILS
        | PRICE_TRAILS
        | CARTEL_TRAILS
        | ELECTORAL_TRAILS
        | DEP_TRAILS
        | {"CRONOLOGIA_REVERSA", "EDITAL_RELAMPAGO", "FUGA_MODALIDADE"}
    )
    other_trails = [k for k in counts if k not in covered]
    if other_trails:
        pts = min(24.0, len(other_trails) * 6.0)
        score += pts
        breakdown["outras_trilhas"] = pts

    distinct_types = len(counts)
    if distinct_types >= 6:
        score += 18.0
        breakdown["convergencia"] = 18.0
    elif distinct_types >= 4:
        score += 10.0
        breakdown["convergencia"] = 10.0

    score = min(100.0, round(score, 1))
    tier = "CRITICO" if score >= 55.0 else ("ALTO" if score >= 35.0 else ("MEDIO" if score >= 15.0 else "BAIXO"))
    return score, tier, breakdown


def fetch_diag(cnpj: str, base_url: str = "http://localhost:8000", timeout: int = 25) -> tuple[str, dict | None]:
    try:
        with urllib.request.urlopen(f"{base_url}/api/v1/tcc/diagnostico/{cnpj}", timeout=timeout) as r:
            return cnpj, json.loads(r.read().decode("utf-8"))
    except Exception:
        return cnpj, None


def load_cache(cache_path: Path) -> dict[str, dict]:
    cached: dict[str, dict] = {}
    if not cache_path.exists():
        return cached
    with open(cache_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                c = obj.get("cnpj")
                d = obj.get("diag")
                if c and isinstance(d, dict):
                    cached[c] = d
            except json.JSONDecodeError:
                continue
    return cached


def fetch_with_cache(
    cnpjs: list[str],
    cache: dict[str, dict],
    cache_path: Path,
    base_url: str,
    workers: int,
    label: str,
) -> dict[str, dict]:
    missing = [c for c in cnpjs if c not in cache]
    if missing:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        print(f"[{label}] Consultando {len(missing)} CNPJs na API BR-ACC ({len(cnpjs) - len(missing)} ja em cache)...", flush=True)
        t0 = time.monotonic()
        done = 0
        with open(cache_path, "a", encoding="utf-8") as out_f, ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(fetch_diag, c, base_url) for c in missing]
            for fut in as_completed(futs):
                c, d = fut.result()
                done += 1
                if d is not None:
                    cache[c] = d
                    out_f.write(json.dumps({"cnpj": c, "diag": d}, ensure_ascii=False) + "\n")
                    if done % 50 == 0:
                        out_f.flush()
                if done % 150 == 0 or done == len(missing):
                    rate = done / max(0.001, time.monotonic() - t0)
                    print(f"  [{label}] {done}/{len(missing)} ({rate:.2f} req/s)", flush=True)
            out_f.flush()
    else:
        print(f"[{label}] Todos os {len(cnpjs)} CNPJs carregados do cache local.", flush=True)

    return {c: cache[c] for c in cnpjs if c in cache}


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    n = a + b + c + d
    if n == 0:
        return 1.0
    r1, c1 = a + b, a + c
    denom = math.comb(n, r1)
    if denom == 0:
        return 1.0

    def hypergeom(x: int) -> float:
        return (math.comb(c1, x) * math.comb(n - c1, r1 - x)) / denom

    p_obs = hypergeom(a)
    lo, hi = max(0, r1 - (n - c1)), min(r1, c1)
    return min(1.0, sum(hypergeom(x) for x in range(lo, hi + 1) if hypergeom(x) <= p_obs + 1e-12))


def compute_auc_and_mwu(pos_scores: list[float], neg_scores: list[float]) -> tuple[float, float]:
    n1, n0 = len(pos_scores), len(neg_scores)
    if n1 == 0 or n0 == 0:
        return 0.5, 1.0
    # O((n1 + n0) log(n1 + n0)) rank-based Mann-Whitney U with tie correction
    tagged = [(s, 1) for s in pos_scores] + [(s, 0) for s in neg_scores]
    tagged.sort(key=lambda x: x[0])
    n = n1 + n0
    rank_sum_pos = 0.0
    tie_corr = 0.0
    i = 0
    while i < n:
        j = i + 1
        while j < n and tagged[j][0] == tagged[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        pos_in_group = sum(1 for k in range(i, j) if tagged[k][1] == 1)
        rank_sum_pos += avg_rank * pos_in_group
        t_size = j - i
        if t_size > 1:
            tie_corr += t_size * (t_size * t_size - 1)
        i = j

    u1 = rank_sum_pos - n1 * (n1 + 1) / 2.0
    auc = u1 / (n1 * n0)
    mu = n1 * n0 / 2.0
    var = (n1 * n0 / 12.0) * ((n + 1) - (tie_corr / (n * (n - 1)) if n > 1 else 0.0))
    sigma = math.sqrt(max(var, 0.0))
    z = (u1 - mu) / sigma if sigma > 0 else 0.0
    p_val = math.erfc(abs(z) / math.sqrt(2.0))
    return auc, p_val


def bootstrap_auc_ci(
    pos_scores: list[float],
    neg_scores: list[float],
    n_boot: int = 1000,
    seed: int = 42,
) -> tuple[float, float]:
    if not pos_scores or not neg_scores:
        return 0.5, 0.5
    rng = random.Random(seed)
    n1, n0 = len(pos_scores), len(neg_scores)
    aucs = []
    for _ in range(n_boot):
        p_s = [pos_scores[rng.randrange(n1)] for _ in range(n1)]
        n_s = [neg_scores[rng.randrange(n0)] for _ in range(n0)]
        a, _ = compute_auc_and_mwu(p_s, n_s)
        aucs.append(a)
    aucs.sort()
    return aucs[int(0.025 * n_boot)], aucs[int(0.975 * n_boot)]


def compute_pr_auc(pos_scores: list[float], neg_scores: list[float]) -> float:
    """Average Precision (step-function PR-AUC) with tie-aware grouping."""
    n1 = len(pos_scores)
    if n1 == 0 or not neg_scores:
        return 0.0
    combined = [(s, 1) for s in pos_scores] + [(s, 0) for s in neg_scores]
    combined.sort(key=lambda x: x[0], reverse=True)
    tp = 0
    fp = 0
    ap = 0.0
    prev_recall = 0.0
    i = 0
    total = len(combined)
    while i < total:
        j = i + 1
        while j < total and combined[j][0] == combined[i][0]:
            j += 1
        for k in range(i, j):
            if combined[k][1] == 1:
                tp += 1
            else:
                fp += 1
        recall = tp / n1
        precision = tp / (tp + fp)
        ap += (recall - prev_recall) * precision
        prev_recall = recall
        i = j
    return ap


def compute_topk_metrics(pos_scores: list[float], neg_scores: list[float], pcts=(0.05, 0.10, 0.20)) -> dict[str, dict]:
    """Computes Precision@Top-K%, Recall@Top-K%, and Lift@Top-K% on pooled ranking."""
    n1, n0 = len(pos_scores), len(neg_scores)
    total = n1 + n0
    if n1 == 0 or total == 0:
        return {}
    base_rate = n1 / total
    # Deterministic tie-breaking via score descending (average expected hits on tie boundary)
    combined = [(s, 1) for s in pos_scores] + [(s, 0) for s in neg_scores]
    rng = random.Random(42)
    rng.shuffle(combined)
    combined.sort(key=lambda x: x[0], reverse=True)

    out = {}
    for pct in pcts:
        k = max(1, int(round(total * pct)))
        hits = sum(lbl for _, lbl in combined[:k])
        prec = hits / k
        rec = hits / n1
        lift = prec / base_rate if base_rate > 0 else 0.0
        out[f"top_{int(pct * 100)}pct"] = {
            "k": k,
            "hits": hits,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "lift": round(lift, 3),
        }
    return out


def eval_binary_cut(pos_flags: list[bool], neg_flags: list[bool]) -> dict[str, Any]:
    n1, n0 = len(pos_flags), len(neg_flags)
    tp = sum(1 for x in pos_flags if x)
    fn = n1 - tp
    fp = sum(1 for x in neg_flags if x)
    tn = n0 - fp
    tpr = tp / n1 if n1 else 0.0
    fpr = fp / n0 if n0 else 0.0
    spec = 1.0 - fpr
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    f1 = (2 * prec * tpr / (prec + tpr)) if (prec + tpr) else 0.0
    lift = (tpr / fpr) if fpr > 0 else (float("inf") if tpr > 0 else 1.0)
    odds_ratio = ((tp + 0.5) * (tn + 0.5)) / ((fp + 0.5) * (fn + 0.5))
    p_fisher = fisher_exact_two_sided(tp, fn, fp, tn)
    return {
        "tp": tp,
        "n_pos": n1,
        "tpr": round(tpr, 4),
        "fp": fp,
        "n_neg": n0,
        "fpr": round(fpr, 4),
        "specificity": round(spec, 4),
        "precision": round(prec, 4),
        "f1": round(f1, 4),
        "lift": round(lift, 3) if math.isfinite(lift) else None,
        "odds_ratio": round(odds_ratio, 3),
        "fisher_p": p_fisher,
    }


def fit_l2_logistic_cv(
    pos_items: list[dict],
    neg_items: list[dict],
    feature_names: list[str],
    folds: int = 5,
    l2: float = 1.0,
) -> tuple[float, dict[str, float]]:
    """Pure-Python 5-fold stratified CV L2 Logistic Regression (data-driven ceiling check)."""
    if len(pos_items) < folds or len(neg_items) < folds or not feature_names:
        return 0.5, {}

    def extract_x(item: dict) -> list[float]:
        counts = item["trail_counts"]
        return [math.log1p(counts.get(fn, 0)) for fn in feature_names]

    rng = random.Random(42)
    pos_idx = list(range(len(pos_items)))
    neg_idx = list(range(len(neg_items)))
    rng.shuffle(pos_idx)
    rng.shuffle(neg_idx)

    X_all = [extract_x(it) for it in pos_items] + [extract_x(it) for it in neg_items]
    y_all = [1] * len(pos_items) + [0] * len(neg_items)

    # Fold assignment (stratified)
    fold_of = [0] * len(X_all)
    for idx_i, orig in enumerate(pos_idx):
        fold_of[orig] = idx_i % folds
    offset = len(pos_items)
    for idx_i, orig in enumerate(neg_idx):
        fold_of[offset + orig] = idx_i % folds

    d = len(feature_names)
    oof_pos: list[float] = []
    oof_neg: list[float] = []
    avg_w = [0.0] * d

    for f in range(folds):
        tr_idx = [i for i in range(len(X_all)) if fold_of[i] != f]
        te_idx = [i for i in range(len(X_all)) if fold_of[i] == f]

        # Standardize features on train fold
        means = [sum(X_all[i][j] for i in tr_idx) / len(tr_idx) for j in range(d)]
        stds = [
            math.sqrt(sum((X_all[i][j] - means[j]) ** 2 for i in tr_idx) / len(tr_idx)) or 1.0
            for j in range(d)
        ]

        w = [0.0] * d
        b = 0.0
        lr = 0.15
        n_tr = len(tr_idx)
        for _ in range(120):
            gw = [0.0] * d
            gb = 0.0
            for i in tr_idx:
                xi = [(X_all[i][j] - means[j]) / stds[j] for j in range(d)]
                z = b + sum(w[j] * xi[j] for j in range(d))
                z = max(-30.0, min(30.0, z))
                p = 1.0 / (1.0 + math.exp(-z))
                err = p - y_all[i]
                gb += err
                for j in range(d):
                    gw[j] += err * xi[j]
            b -= lr * (gb / n_tr)
            for j in range(d):
                w[j] -= lr * ((gw[j] / n_tr) + (l2 / n_tr) * w[j])

        for j in range(d):
            avg_w[j] += w[j] / folds

        for i in te_idx:
            xi = [(X_all[i][j] - means[j]) / stds[j] for j in range(d)]
            z = b + sum(w[j] * xi[j] for j in range(d))
            z = max(-30.0, min(30.0, z))
            p = 1.0 / (1.0 + math.exp(-z))
            if y_all[i] == 1:
                oof_pos.append(p)
            else:
                oof_neg.append(p)

    cv_auc, _ = compute_auc_and_mwu(oof_pos, oof_neg)
    weights_map = {fn: round(avg_w[j], 3) for j, fn in enumerate(feature_names)}
    return cv_auc, weights_map


def build_item_record(cnpj: str, diag: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    anoms = diag.get("anomalias") or []
    trail_counts: dict[str, int] = {}
    for a in anoms:
        t = a.get("tipo", "")
        if t == "FUGA_MODALIDADE":
            mod = str((a.get("detalhes") or {}).get("modalidade") or "").lower()
            sub_t = "FUGA_INEXIGIBILIDADE" if "inexigibilidade" in mod else "FUGA_DISPENSA"
            trail_counts[sub_t] = trail_counts.get(sub_t, 0) + 1
        trail_counts[t] = trail_counts.get(t, 0) + 1

    # Use live BR-ACC scores when available, falling back to local mirror
    bin_tier = diag.get("score_risco") or "BAIXO"
    w_score = float(diag.get("score_ponderado")) if "score_ponderado" in diag else compute_weighted_score_from_anomalies(anoms)[0]
    w_tier = diag.get("score_risco_calibrado") or ("CRITICO" if w_score >= 55 else ("ALTO" if w_score >= 35 else ("MEDIO" if w_score >= 15 else "BAIXO")))

    # Ablation 1: No-CEIS structural graph score
    no_ceis_score, no_ceis_tier, _ = compute_weighted_score_from_anomalies(anoms, exclude_sanctions=True)

    # Ablation 2: Strict Ex-Ante (zero temporal leakage before earliest CGU date)
    cgu_date: date | None = meta.get("earliest_cgu_date")
    ex_ante_anoms = []
    earliest_anom_date: date | None = None
    has_dated_before_cgu = False
    lead_days: int | None = None

    for a in anoms:
        ev_dt = extract_anomaly_event_date(a)
        if ev_dt is not None:
            if earliest_anom_date is None or ev_dt < earliest_anom_date:
                earliest_anom_date = ev_dt
            if cgu_date is not None:
                if ev_dt < cgu_date:
                    has_dated_before_cgu = True
                    ex_ante_anoms.append(a)
                # Else strictly excluded from ex-ante!
            else:
                ex_ante_anoms.append(a)
        else:
            # Undated snapshot structural trails: exclude sanctions (potential post-CGU leakage)
            if a.get("tipo") not in SANCTION_TRAILS:
                ex_ante_anoms.append(a)

    if cgu_date is not None and earliest_anom_date is not None:
        lead_days = (cgu_date - earliest_anom_date).days

    ex_ante_score, ex_ante_tier, _ = compute_weighted_score_from_anomalies(ex_ante_anoms)

    return {
        "cnpj": cnpj,
        "name": diag.get("target_name") or meta.get("name") or "",
        "meta": meta,
        "total_anomalias": len(anoms),
        "trail_counts": trail_counts,
        "bin_tier": bin_tier,
        "w_score": w_score,
        "w_tier": w_tier,
        "no_ceis_score": no_ceis_score,
        "no_ceis_tier": no_ceis_tier,
        "ex_ante_score": ex_ante_score,
        "ex_ante_tier": ex_ante_tier,
        "earliest_anom_date": earliest_anom_date.isoformat() if earliest_anom_date else None,
        "earliest_cgu_date": cgu_date.isoformat() if cgu_date else None,
        "has_dated_anom": earliest_anom_date is not None,
        "has_dated_before_cgu": has_dated_before_cgu,
        "lead_days": lead_days,
    }


def evaluate_cohort(
    cohort_name: str,
    pos_items: list[dict],
    neg_items: list[dict],
    use_ex_ante: bool = False,
) -> dict[str, Any]:
    pos_w = [it["ex_ante_score"] if use_ex_ante else it["w_score"] for it in pos_items]
    neg_w = [it["w_score"] for it in neg_items]

    pos_no_ceis = [it["no_ceis_score"] for it in pos_items]
    neg_no_ceis = [it["no_ceis_score"] for it in neg_items]

    auc_w, p_mwu = compute_auc_and_mwu(pos_w, neg_w)
    ci_lo, ci_hi = bootstrap_auc_ci(pos_w, neg_w, n_boot=1000, seed=42)
    pr_auc = compute_pr_auc(pos_w, neg_w)
    topk = compute_topk_metrics(pos_w, neg_w)

    auc_no_ceis, p_no_ceis = compute_auc_and_mwu(pos_no_ceis, neg_no_ceis)

    # Binary score (current BR-ACC CRITICO+ALTO vs Weighted >= 35 vs Weighted >= 55)
    bin_eval = eval_binary_cut(
        [it["bin_tier"] in ("CRITICO", "ALTO") for it in pos_items],
        [it["bin_tier"] in ("CRITICO", "ALTO") for it in neg_items],
    )
    w35_eval = eval_binary_cut(
        [s >= 35.0 for s in pos_w],
        [s >= 35.0 for s in neg_w],
    )
    w55_eval = eval_binary_cut(
        [s >= 55.0 for s in pos_w],
        [s >= 55.0 for s in neg_w],
    )
    no_ceis_35 = eval_binary_cut(
        [s >= 35.0 for s in pos_no_ceis],
        [s >= 35.0 for s in neg_no_ceis],
    )

    # Exposure-controlled check: subset where BOTH pos and neg have >= 1 anomaly in graph
    pos_act = [it["ex_ante_score"] if use_ex_ante else it["w_score"] for it in pos_items if it["total_anomalias"] > 0]
    neg_act = [it["w_score"] for it in neg_items if it["total_anomalias"] > 0]
    auc_act, p_act = compute_auc_and_mwu(pos_act, neg_act)

    # Early Warning stats
    dated_pos = [it for it in pos_items if it["has_dated_anom"] and it["lead_days"] is not None]
    early_hits = [it for it in dated_pos if it["has_dated_before_cgu"]]
    lead_days_positive = sorted([it["lead_days"] for it in early_hits if it["lead_days"] is not None and it["lead_days"] > 0])
    early_warning = {
        "n_with_dates": len(dated_pos),
        "n_before_cgu": len(early_hits),
        "pct_before_cgu": round(len(early_hits) / len(dated_pos) * 100.0, 2) if dated_pos else 0.0,
        "median_lead_days": int(statistics.median(lead_days_positive)) if lead_days_positive else None,
        "mean_lead_days": round(statistics.mean(lead_days_positive), 1) if lead_days_positive else None,
        "p25_lead_days": lead_days_positive[len(lead_days_positive) // 4] if len(lead_days_positive) >= 4 else None,
        "p75_lead_days": lead_days_positive[(3 * len(lead_days_positive)) // 4] if len(lead_days_positive) >= 4 else None,
    }

    return {
        "cohort": cohort_name,
        "n_pos": len(pos_items),
        "n_neg": len(neg_items),
        "mean_pos_score": round(statistics.mean(pos_w), 2) if pos_w else 0.0,
        "mean_neg_score": round(statistics.mean(neg_w), 2) if neg_w else 0.0,
        "median_pos_score": round(statistics.median(pos_w), 2) if pos_w else 0.0,
        "median_neg_score": round(statistics.median(neg_w), 2) if neg_w else 0.0,
        "roc_auc": round(auc_w, 4),
        "roc_auc_ci95": [round(ci_lo, 4), round(ci_hi, 4)],
        "mwu_p": p_mwu,
        "pr_auc": round(pr_auc, 4),
        "pr_baseline": round(len(pos_items) / max(1, len(pos_items) + len(neg_items)), 4),
        "topk": topk,
        "models": {
            "binary_current_CRITICO_ALTO": bin_eval,
            "weighted_ALTO_CRITICO_ge35": w35_eval,
            "weighted_CRITICO_ge55": w55_eval,
            "ablation_no_ceis_ge35": no_ceis_35,
        },
        "ablation_no_ceis": {
            "roc_auc": round(auc_no_ceis, 4),
            "mwu_p": p_no_ceis,
            "mean_pos": round(statistics.mean(pos_no_ceis), 2) if pos_no_ceis else 0.0,
            "mean_neg": round(statistics.mean(neg_no_ceis), 2) if neg_no_ceis else 0.0,
        },
        "exposure_controlled_active_only": {
            "n_pos": len(pos_act),
            "n_neg": len(neg_act),
            "roc_auc": round(auc_act, 4),
            "mwu_p": p_act,
            "mean_pos": round(statistics.mean(pos_act), 2) if pos_act else 0.0,
            "mean_neg": round(statistics.mean(neg_act), 2) if neg_act else 0.0,
        },
        "early_warning": early_warning,
    }


def compute_trail_ablation(pos_items: list[dict], neg_items: list[dict]) -> list[dict[str, Any]]:
    """Computes Lift, Odds Ratio, and Fisher p-value for every individual BR-ACC trail."""
    all_trails: set[str] = set()
    for it in pos_items + neg_items:
        all_trails.update(it["trail_counts"].keys())

    rows = []
    for t in sorted(all_trails):
        ev = eval_binary_cut(
            [it["trail_counts"].get(t, 0) > 0 for it in pos_items],
            [it["trail_counts"].get(t, 0) > 0 for it in neg_items],
        )
        if ev["tp"] + ev["fp"] < 5:
            continue
        rows.append({"trail": t, **ev})

    rows.sort(key=lambda r: (r["lift"] if r["lift"] is not None else 999.0), reverse=True)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Publication-Grade TCC Benchmark v2 (CGU Lakehouse vs BR-ACC)")
    parser.add_argument("--base-url", default="http://localhost:8000", help="BR-ACC API base URL")
    parser.add_argument("--control-size", type=int, default=1000, help="Uniform federal control sample size")
    parser.add_argument("--workers", type=int, default=10, help="Concurrent HTTP workers to BR-ACC API")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for control sampling")
    parser.add_argument("--cache-file", type=Path, default=DEFAULT_CACHE_PATH, help="Resumable JSONL cache path")
    parser.add_argument("--output-json", type=Path, default=DEFAULT_OUTPUT_JSON, help="Output JSON results path")
    parser.add_argument("--refresh-cache", action="store_true", help="Ignore existing cache file")
    args = parser.parse_args()

    if not DEFAULT_BRACC_CONTRATOS.exists():
        raise FileNotFoundError(f"BR-ACC contratos.csv not found at {DEFAULT_BRACC_CONTRATOS}")

    print("=== TCC Benchmark v2.0: CGU Lakehouse (17,659 relatorios) x BR-ACC Live Graph ===", flush=True)
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # 1. Collect ALL CGU CNPJs (to keep control group 100% uncontaminated!)
    all_cgu_cnpjs = {
        r[0]
        for r in conn.execute(
            """
            SELECT DISTINCT normalized_value
            FROM report_entities
            WHERE entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE')
              AND normalized_value IS NOT NULL
            """
        ).fetchall()
    }

    # 2. Collect strict ALVO_ACHADO (is_negated = 0) positive cohort with full metadata
    alvo_rows = conn.execute(
        """
        SELECT e.normalized_value AS cnpj, e.entity_name, e.infraction_category,
               e.report_id, r.published_date, r.service_type
        FROM report_entities e
        JOIN reports r ON r.id = e.report_id
        WHERE e.entity_type = 'CNPJ'
          AND e.entity_role = 'ALVO_ACHADO'
          AND e.is_negated = 0
          AND e.source_origin != 'REVERSE_BRACC_LINK'
          AND e.normalized_value IS NOT NULL
        """
    ).fetchall()
    conn.close()

    alvo_meta: dict[str, dict[str, Any]] = {}
    for r in alvo_rows:
        c = r["cnpj"]
        if c in EXCLUDED_PUBLIC_CNPJS or not is_valid_cnpj(c):
            continue
        nm = r["entity_name"] or ""
        if nm and is_public_organ_name(nm):
            continue
        entry = alvo_meta.setdefault(
            c,
            {
                "cnpj": c,
                "name": nm,
                "reports": set(),
                "is_apuracao": False,
                "categories": set(),
                "earliest_cgu_date": None,
            },
        )
        entry["reports"].add(r["report_id"])
        if str(r["service_type"] or "").startswith("Apura"):
            entry["is_apuracao"] = True
        if r["infraction_category"]:
            entry["categories"].add(r["infraction_category"])
        dt = parse_any_date(r["published_date"])
        if dt and (entry["earliest_cgu_date"] is None or dt < entry["earliest_cgu_date"]):
            entry["earliest_cgu_date"] = dt
        if not entry["name"] and nm:
            entry["name"] = nm

    # 3. Build unbiased uniform federal control pool across ENTIRE contratos.csv
    ctrl_pool: set[str] = set()
    with open(DEFAULT_BRACC_CONTRATOS, "r", encoding="latin-1", errors="ignore") as f:
        for row in csv.DictReader(f):
            c = "".join(ch for ch in (row.get("cnpj_contratada") or "") if ch.isdigit())
            if (
                len(c) == 14
                and c not in all_cgu_cnpjs
                and c not in EXCLUDED_PUBLIC_CNPJS
                and is_valid_cnpj(c)
            ):
                ctrl_pool.add(c)

    rng = random.Random(args.seed)
    ctrl_cnpjs = rng.sample(sorted(ctrl_pool), min(args.control_size, len(ctrl_pool)))
    alvo_cnpjs = sorted(alvo_meta.keys())

    print(
        f"Candidatos: ALVO_ACHADO privados={len(alvo_cnpjs)} | Pool Controle Federal (fora dos {len(all_cgu_cnpjs)} CNPJs CGU)={len(ctrl_pool)} -> amostra={len(ctrl_cnpjs)}",
        flush=True,
    )

    cache = {} if args.refresh_cache else load_cache(args.cache_file)
    if args.refresh_cache and args.cache_file.exists():
        args.cache_file.unlink()

    alvo_diags = fetch_with_cache(alvo_cnpjs, cache, args.cache_file, args.base_url, args.workers, "CGU_ALVO")
    ctrl_diags = fetch_with_cache(ctrl_cnpjs, cache, args.cache_file, args.base_url, args.workers, "CONTROLE")

    # 4. Filter to private entities actually present in Neo4j graph
    pos_all = []
    for c, d in alvo_diags.items():
        if not d.get("target_id"):
            continue
        if RE_GRAPH_PUBLIC.search(d.get("target_name") or alvo_meta[c]["name"] or ""):
            continue
        pos_all.append(build_item_record(c, d, alvo_meta[c]))

    neg_all = []
    for c, d in ctrl_diags.items():
        if not d.get("target_id"):
            continue
        if RE_GRAPH_PUBLIC.search(d.get("target_name") or ""):
            continue
        neg_all.append(build_item_record(c, d, {}))

    pos_apuracao = [it for it in pos_all if it["meta"].get("is_apuracao")]
    pos_reinc = [it for it in pos_all if len(it["meta"].get("reports") or ()) >= 2]

    # 5. Evaluate all cohorts + Ex-Ante zero-leakage + Trail ablation + 5-fold CV ceiling
    eval_alvo_full = evaluate_cohort("CGU_ALVO_EXPLICITO (Grafo Completo)", pos_all, neg_all, use_ex_ante=False)
    eval_alvo_exante = evaluate_cohort("CGU_ALVO_EXPLICITO (Estrito Ex-Ante)", pos_all, neg_all, use_ex_ante=True)
    eval_apuracao = evaluate_cohort("CGU_ALVO_APURACAO (Grafo Completo)", pos_apuracao, neg_all, use_ex_ante=False)
    eval_reinc = evaluate_cohort("CGU_ALVO_REINCIDENTE (>=2 relatorios)", pos_reinc, neg_all, use_ex_ante=False)

    trail_ablation = compute_trail_ablation(pos_all, neg_all)
    cv_features = [r["trail"] for r in trail_ablation if (r["tp"] + r["fp"]) >= 10]
    cv_auc, cv_weights = fit_l2_logistic_cv(pos_all, neg_all, cv_features, folds=5, l2=2.0)

    # Top-10 highest-scoring CGU ALVO examples
    top_cases = sorted(pos_all, key=lambda it: (it["w_score"], it["total_anomalias"]), reverse=True)[:10]
    top_cases_summary = [
        {
            "cnpj": it["cnpj"],
            "name": it["name"],
            "reports": sorted(list(it["meta"].get("reports") or ())),
            "w_score": it["w_score"],
            "ex_ante_score": it["ex_ante_score"],
            "total_anomalias": it["total_anomalias"],
            "lead_days": it["lead_days"],
            "top_trails": sorted(it["trail_counts"].items(), key=lambda kv: kv[1], reverse=True)[:5],
        }
        for it in top_cases
    ]

    results = {
        "generated_at": datetime.now().isoformat(),
        "sample_summary": {
            "all_cgu_cnpjs_excluded_from_control": len(all_cgu_cnpjs),
            "alvo_candidates": len(alvo_cnpjs),
            "alvo_in_neo4j": len(pos_all),
            "alvo_apuracao_in_neo4j": len(pos_apuracao),
            "alvo_reincidente_in_neo4j": len(pos_reinc),
            "control_pool_size": len(ctrl_pool),
            "control_sampled": len(ctrl_cnpjs),
            "control_in_neo4j": len(neg_all),
        },
        "cohorts": {
            "alvo_full": eval_alvo_full,
            "alvo_ex_ante": eval_alvo_exante,
            "alvo_apuracao": eval_apuracao,
            "alvo_reincidente": eval_reinc,
        },
        "trail_ablation": trail_ablation,
        "cv5_logistic_benchmark": {
            "features_used": len(cv_features),
            "oof_roc_auc": round(cv_auc, 4),
            "top_positive_weights": sorted(cv_weights.items(), key=lambda kv: kv[1], reverse=True)[:10],
            "top_negative_weights": sorted(cv_weights.items(), key=lambda kv: kv[1])[:5],
        },
        "top_cases": top_cases_summary,
    }

    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    # Pretty summary printout
    print("\n================ RESUMO DOS RESULTADOS (v2.0) ================")
    for key in ("alvo_full", "alvo_ex_ante", "alvo_apuracao", "alvo_reincidente"):
        ev = results["cohorts"][key]
        m_bin = ev["models"]["binary_current_CRITICO_ALTO"]
        m_35 = ev["models"]["weighted_ALTO_CRITICO_ge35"]
        m_55 = ev["models"]["weighted_CRITICO_ge55"]
        print(f"\n[{ev['cohort']}] n_pos={ev['n_pos']} vs n_neg={ev['n_neg']}")
        print(
            f"  Score Medio: Pos={ev['mean_pos_score']:.2f} vs Ctrl={ev['mean_neg_score']:.2f} | "
            f"ROC-AUC={ev['roc_auc']:.4f} (IC95% {ev['roc_auc_ci95'][0]:.4f}-{ev['roc_auc_ci95'][1]:.4f}) | "
            f"PR-AUC={ev['pr_auc']:.4f} (base={ev['pr_baseline']:.4f}) | MWU p={ev['mwu_p']:.3e}"
        )
        print(
            f"  Binario Atual (CRIT+ALTO): TPR={m_bin['tpr']*100:.1f}% | Spec={m_bin['specificity']*100:.1f}% | "
            f"Lift={m_bin['lift']}x | Fisher p={m_bin['fisher_p']:.3e}"
        )
        print(
            f"  Ponderado (>=35 pts):      TPR={m_35['tpr']*100:.1f}% | Spec={m_35['specificity']*100:.1f}% | "
            f"Lift={m_35['lift']}x | Fisher p={m_35['fisher_p']:.3e}"
        )
        print(
            f"  Ponderado (>=55 pts):      TPR={m_55['tpr']*100:.1f}% | Spec={m_55['specificity']*100:.1f}% | "
            f"Lift={m_55['lift']}x | Fisher p={m_55['fisher_p']:.3e}"
        )
        tk10 = ev["topk"].get("top_10pct", {})
        tk20 = ev["topk"].get("top_20pct", {})
        print(
            f"  Ranking Top-10%: Prec={tk10.get('precision', 0)*100:.1f}%, Lift={tk10.get('lift', 0)}x | "
            f"Top-20%: Prec={tk20.get('precision', 0)*100:.1f}%, Lift={tk20.get('lift', 0)}x"
        )
        ew = ev["early_warning"]
        if ew["n_with_dates"]:
            print(
                f"  Early Warning: {ew['n_before_cgu']}/{ew['n_with_dates']} ({ew['pct_before_cgu']}%) antes da CGU | "
                f"Mediana={ew['median_lead_days']} dias (IQR {ew['p25_lead_days']}-{ew['p75_lead_days']} dias)"
            )
        nc = ev["ablation_no_ceis"]
        ec = ev["exposure_controlled_active_only"]
        print(
            f"  Ablacao Sem CEIS: AUC={nc['roc_auc']:.4f} (p={nc['mwu_p']:.3e}) | "
            f"Ativos (>=1 anom): AUC={ec['roc_auc']:.4f} (p={ec['mwu_p']:.3e}, n={ec['n_pos']} vs {ec['n_neg']})"
        )

    print(f"\n[CV-5 Logistic Ceiling] OOF ROC-AUC = {cv_auc:.4f} ({len(cv_features)} trilhas)")
    print("Top Trilhas por Lift Individual (ALVO_EXPLICITO vs Controle):")
    for r in trail_ablation[:12]:
        print(
            f"  {r['trail']:38s} | Pos={r['tp']:4d}/{r['n_pos']} ({r['tpr']*100:5.1f}%) | "
            f"Ctrl={r['fp']:4d}/{r['n_neg']} ({r['fpr']*100:5.1f}%) | Lift={str(r['lift']):>6s}x | p={r['fisher_p']:.3e}"
        )
    print(f"\nResultados completos salvos em: {args.output_json}")


if __name__ == "__main__":
    main()
