"""
Reproducible TCC Benchmark: CGU Audit Lakehouse vs. Live BR-ACC Graph Backend.
Compares BR-ACC's current Binary Risk Rule Score against a Calibrated Weighted
Composite Score (0-100) across CGU-audited companies present in Neo4j vs. a
random federal contractor control group.
"""

import csv
import json
import math
import random
import re
import sqlite3
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from cgu_lakehouse.config import DB_PATH
from cgu_lakehouse.parsers.validators import is_valid_cnpj, is_public_organ_name

DEFAULT_BRACC_CONTRATOS = (
    Path(__file__).resolve().parent.parent.parent
    / "br-acc"
    / "etl"
    / "data"
    / "transparencia"
    / "contratos.csv"
)

EXCLUDED_PUBLIC_CNPJS = {
    "00000000000191",  # Banco do Brasil
    "00360305000104",  # Caixa Economica Federal
    "00394460000141",  # Ministerio da Fazenda
    "00394460005887",  # RFB
    "08829974000194",  # ICMBio
}

RE_BR_DATE = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
RE_GRAPH_PUBLIC = re.compile(
    r"\b(?:PREFEITURA|MUNICIPIO\s+DE|FUNDO\s+MUNICIPAL|FUNDO\s+ESTADUAL|SECRETARIA\s+DE\s+ESTADO|"
    r"MINISTERIO|UNIVERSIDADE\s+FEDERAL|INSTITUTO\s+FEDERAL|TRIBUNAL|DEFENSORIA|CAMARA\s+MUNICIPAL|GOVERNO\s+DO\s+ESTADO)\b",
    re.IGNORECASE,
)


def parse_br_date(value: str | None):
    if not value:
        return None
    m = RE_BR_DATE.search(str(value))
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).date()
    except ValueError:
        return None


def compute_weighted_score(diag: dict) -> tuple[float, str, dict]:
    """
    Calibrated Forensic Composite Score (0-100):
    Weights legal materiality (active CEIS/CNEP sanctions, price overcharges, cartels),
    distinguishes Dispensa vs Inexigibilidade, and requires recurrence for formal/procedural
    PNCP anomalies (Cronologia Reversa, Edital Relampago) to prevent baseline saturation.
    """
    anoms = diag.get("anomalias") or []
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
            pct = float(det.get("acrescimo_percentual") or 0.0)
            if pct > max_sobrepreco_pct:
                max_sobrepreco_pct = pct

    score = 0.0
    breakdown = {}

    n_ceis = counts.get("INIDONEIDADE_CEIS", 0) + counts.get("sancao_cnep", 0) + counts.get("emenda_fornecedor_sancionado", 0)
    if n_ceis > 0:
        pts = min(65.0, 40.0 + (n_ceis - 1) * 5.0)
        score += pts
        breakdown["sancoes"] = pts

    n_sp = counts.get("SOBREPRECO", 0) + counts.get("outliers_preco_compras", 0) + counts.get("jogo_planilha_aditivos", 0) + counts.get("estouro_aditivos", 0)
    if n_sp > 0:
        pts = min(45.0, 22.0 + (n_sp - 1) * 4.0 + (8.0 if max_sobrepreco_pct >= 50.0 else 0.0))
        score += pts
        breakdown["sobrepreco_aditivos"] = pts

    cartel_types = (
        "cartel_comunidades", "colusao_cartel_cluster_louvain", "conluio_propostas_socios_comuns",
        "cover_bidding", "triade_conluio_triangulo_licitatorio", "conluio_societario", "empresas_espelho",
    )
    n_cartel = sum(counts.get(k, 0) for k in cartel_types)
    if n_cartel > 0:
        pts = min(40.0, 26.0 + (n_cartel - 1) * 7.0)
        score += pts
        breakdown["cartel_conluio"] = pts

    electoral_types = (
        "conflito_interesses_doacao", "triangulo_doador_contratado",
        "candidato_contratou_fornecedor_campanha", "candidato_socio_contratado", "ciclos_financeiros",
    )
    n_elec = sum(counts.get(k, 0) for k in electoral_types)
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

    n_dep = counts.get("DEPENDENCIA_MUNICIPAL", 0) + counts.get("concentracao", 0) + counts.get("hiperconcentracao_orgao", 0) + counts.get("concentracao_orgao_fornecedor", 0)
    if n_dep > 0:
        pts = min(18.0, 6.0 + (n_dep - 1) * 4.0)
        score += pts
        breakdown["concentracao"] = pts

    covered = {
        "INIDONEIDADE_CEIS", "sancao_cnep", "emenda_fornecedor_sancionado", "SOBREPRECO",
        "outliers_preco_compras", "jogo_planilha_aditivos", "estouro_aditivos", "CRONOLOGIA_REVERSA",
        "EDITAL_RELAMPAGO", "FUGA_MODALIDADE", "DEPENDENCIA_MUNICIPAL", "concentracao",
        "hiperconcentracao_orgao", "concentracao_orgao_fornecedor",
    } | set(cartel_types) | set(electoral_types)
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


def fetch_diag(cnpj: str, base_url: str = "http://localhost:8000") -> tuple[str, dict | None]:
    try:
        with urllib.request.urlopen(f"{base_url}/api/v1/tcc/diagnostico/{cnpj}", timeout=15) as r:
            return cnpj, json.loads(r.read().decode("utf-8"))
    except Exception:
        return cnpj, None


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    n = a + b + c + d
    r1, c1 = a + b, a + c

    def hypergeom(x: int) -> float:
        return (math.comb(c1, x) * math.comb(n - c1, r1 - x)) / math.comb(n, r1)

    p_obs = hypergeom(a)
    lo, hi = max(0, r1 - (n - c1)), min(r1, c1)
    return sum(hypergeom(x) for x in range(lo, hi + 1) if hypergeom(x) <= p_obs + 1e-12)


def compute_auc_and_mwu(pos_scores: list[float], neg_scores: list[float]) -> tuple[float, float]:
    n1, n0 = len(pos_scores), len(neg_scores)
    if n1 == 0 or n0 == 0:
        return 0.5, 1.0
    wins = sum(1.0 if p > n else (0.5 if p == n else 0.0) for p in pos_scores for n in neg_scores)
    auc = wins / (n1 * n0)
    mu = n1 * n0 / 2.0
    sigma = math.sqrt(n1 * n0 * (n1 + n0 + 1) / 12.0)
    z = (wins - mu) / sigma if sigma > 0 else 0.0
    return auc, math.erfc(abs(z) / math.sqrt(2.0))


def main():
    if not DEFAULT_BRACC_CONTRATOS.exists():
        print(f"BR-ACC contratos.csv not found at {DEFAULT_BRACC_CONTRATOS}")
        return

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT e.normalized_value as cnpj, e.entity_name, e.entity_role, e.infraction_category,
               e.report_id, r.published_date, r.has_confirmed_irregularity
        FROM report_entities e
        JOIN reports r ON r.id = e.report_id
        WHERE e.entity_type = 'CNPJ'
          AND e.source_origin != 'REVERSE_BRACC_LINK'
          AND e.normalized_value IS NOT NULL
        """
    ).fetchall()
    conn.close()

    cgu_meta: dict[str, dict] = {}
    for r in rows:
        c = r["cnpj"]
        if c in EXCLUDED_PUBLIC_CNPJS or not is_valid_cnpj(c):
            continue
        nm = r["entity_name"] or ""
        if nm and is_public_organ_name(nm):
            continue
        entry = cgu_meta.setdefault(c, {"cnpj": c, "name": nm, "reports": set(), "has_irreg": 0, "is_alvo": 0, "earliest_cgu_date": None})
        entry["reports"].add(r["report_id"])
        if r["has_confirmed_irregularity"]:
            entry["has_irreg"] = 1
        if r["entity_role"] == "ALVO_ACHADO":
            entry["is_alvo"] = 1
        dt = parse_br_date(r["published_date"])
        if dt and (entry["earliest_cgu_date"] is None or dt < entry["earliest_cgu_date"]):
            entry["earliest_cgu_date"] = dt
        if not entry["name"] and nm:
            entry["name"] = nm

    random.seed(123)
    pool = set()
    with open(DEFAULT_BRACC_CONTRATOS, "r", encoding="latin-1", errors="ignore") as f:
        for row in csv.DictReader(f):
            c = "".join(ch for ch in (row.get("cnpj_contratada") or "") if ch.isdigit())
            if len(c) == 14 and c not in cgu_meta and c not in EXCLUDED_PUBLIC_CNPJS and is_valid_cnpj(c):
                pool.add(c)
                if len(pool) >= 5000:
                    break
    ctrl_cnpjs = random.sample(sorted(pool), min(120, len(pool)))

    cgu_diags, ctrl_diags = {}, {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for f in as_completed([ex.submit(fetch_diag, c) for c in sorted(cgu_meta)]):
            c, d = f.result()
            if d:
                cgu_diags[c] = d
        for f in as_completed([ex.submit(fetch_diag, c) for c in ctrl_cnpjs]):
            c, d = f.result()
            if d:
                ctrl_diags[c] = d

    cgu_confirmed = []
    for c, d in cgu_diags.items():
        if not d.get("target_id") or RE_GRAPH_PUBLIC.search(d.get("target_name") or cgu_meta[c]["name"] or ""):
            continue
        if cgu_meta[c]["has_irreg"] == 1 or cgu_meta[c]["is_alvo"] == 1:
            sw, tw, brk = compute_weighted_score(d)
            cgu_confirmed.append((c, d, cgu_meta[c], sw, tw, brk))

    ctrl_items = []
    for c, d in ctrl_diags.items():
        if not d.get("target_id") or RE_GRAPH_PUBLIC.search(d.get("target_name") or ""):
            continue
        sw, tw, brk = compute_weighted_score(d)
        ctrl_items.append((c, d, {}, sw, tw, brk))

    p_w = sum(1 for *_, sw, _, _ in cgu_confirmed if sw >= 55.0)
    n_w = sum(1 for *_, sw, _, _ in ctrl_items if sw >= 55.0)
    auc, mwu_p = compute_auc_and_mwu([x[3] for x in cgu_confirmed], [x[3] for x in ctrl_items])
    print(f"CGU Confirmados={len(cgu_confirmed)} vs Controle={len(ctrl_items)}")
    print(f"CRITICO ESTRITO (>=55 pts): CGU={p_w}/{len(cgu_confirmed)} ({p_w/max(len(cgu_confirmed),1)*100:.1f}%) | Ctrl={n_w}/{len(ctrl_items)} ({n_w/max(len(ctrl_items),1)*100:.1f}%) | AUC={auc:.3f} | Mann-Whitney p={mwu_p:.5f}")


if __name__ == "__main__":
    main()
