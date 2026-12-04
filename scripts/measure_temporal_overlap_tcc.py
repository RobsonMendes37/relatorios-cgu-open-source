"""
Prova Empírica da Defasagem de Auditoria (Audit Lag) e da Intersecção Temporal CGU ∩ PNCP.

Gera `data/temporal_overlap_audit_lag_tcc.json` com:
1. Distribuição anual de contratos no Neo4j por fonte (PNCP, PNCP+TRANSPARENCIA, MIDES, TRANSPARENCIA).
2. Defasagem empírica (published_year - ano mediano de contrato/licitação citado no texto) nos relatórios e-Aud/CGU.
3. Sobreposição anual e consolidada entre alvos determinísticos v5.3 (`ALVO_ACHADO`), Neo4j e PNCP.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np
from dotenv import dotenv_values
from neo4j import GraphDatabase

BASE_TCC = Path(__file__).resolve().parent.parent.parent
DEFAULT_DB = BASE_TCC / "relatorios-cgu-open-source" / "data" / "cgu_lakehouse.db"
DEFAULT_OUT = BASE_TCC / "relatorios-cgu-open-source" / "data" / "temporal_overlap_audit_lag_tcc.json"

PAT_PROC_YEAR = re.compile(
    r"(?:contrat[oa]|preg[aã]o|licita[çc][aã]o|dispensa|inexigibilidade|concorr[eê]ncia|tomada\s+de\s+pre[çc]os|conv[eê]nio|edital|processo)\s*"
    r"(?:eletr[oô]nico\s*)?(?:n[º°o\.]*\s*)?\d{1,6}\s*/\s*(20[0-2]\d)",
    re.IGNORECASE,
)


def _summarize_lags(lags: list[int]) -> dict[str, Any]:
    if not lags:
        return {"n": 0, "mean": None, "median": None, "iqr": [None, None], "p90": None}
    arr = np.array(lags, dtype=float)
    return {
        "n": int(len(arr)),
        "mean": round(float(arr.mean()), 2),
        "median": round(float(np.median(arr)), 1),
        "iqr": [round(float(np.percentile(arr, 25)), 1), round(float(np.percentile(arr, 75)), 1)],
        "p90": round(float(np.percentile(arr, 90)), 1),
    }


def compute_temporal_overlap(db_path: Path, env_path: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    conn = sqlite3.connect(str(db_path))

    # 1. Empirical Audit Lag from reports text (2016-2026)
    reports_total_by_yr: Counter[int] = Counter()
    lags_all: list[int] = []
    lags_by_pub: dict[int, list[int]] = defaultdict(list)
    med_years_by_pub: dict[int, list[int]] = defaultdict(list)

    for py_raw, exs, md in conn.execute(
        """
        SELECT published_year, executive_summary, full_markdown
        FROM reports
        WHERE published_year BETWEEN 2016 AND 2026
          AND (full_markdown IS NOT NULL OR executive_summary IS NOT NULL)
        """
    ).fetchall():
        py = int(py_raw)
        reports_total_by_yr[py] += 1
        txt = (exs or "") + "\n" + (md or "")[:25000]
        yrs = [int(m) for m in PAT_PROC_YEAR.findall(txt) if 2005 <= int(m) <= py]
        if yrs:
            med_y = int(round(float(np.median(yrs))))
            lag = py - med_y
            lags_all.append(lag)
            lags_by_pub[py].append(lag)
            med_years_by_pub[py].append(med_y)

    # Reports with >= 1 extracted entity by year
    reports_with_entities_by_yr = {
        int(py): int(cnt)
        for py, cnt in conn.execute(
            """
            SELECT r.published_year, COUNT(DISTINCT r.id)
            FROM reports r
            JOIN report_entities e ON e.report_id = r.id
            WHERE r.published_year BETWEEN 2016 AND 2026
            GROUP BY r.published_year
            ORDER BY r.published_year
            """
        ).fetchall()
    }

    # All ALVO_ACHADO from entity_deterministic_v53
    cnpjs_by_yr: dict[int, set[str]] = defaultdict(set)
    for py_raw, raw_cnpj in conn.execute(
        """
        SELECT r.published_year, e.cnpj
        FROM entity_deterministic_v53 e
        JOIN reports r ON r.id = e.report_id
        WHERE e.v53_role = 'ALVO_ACHADO' AND r.published_year BETWEEN 2016 AND 2026
        """
    ).fetchall():
        c = "".join(ch for ch in str(raw_cnpj or "") if ch.isdigit())
        if len(c) == 14:
            cnpjs_by_yr[int(py_raw)].add(c)
    conn.close()

    # 2. Neo4j contracts by source x year & v53 ALVO_ACHADO overlap
    env = dotenv_values(env_path)
    driver = GraphDatabase.driver(
        env.get("NEO4J_URI", "bolt://localhost:7687"),
        auth=(env.get("NEO4J_USER", "neo4j"), env.get("NEO4J_PASSWORD", "changeme")),
    )
    contracts_by_source_year: dict[str, dict[str, int]] = defaultdict(dict)
    totals_by_source: Counter[str] = Counter()
    all_alvos = sorted({c for cs in cnpjs_by_yr.values() for c in cs})

    with driver.session(database=env.get("NEO4J_DATABASE", "neo4j")) as s:
        src_year_rows = s.run(
            """
            MATCH (c:Contrato)
            WHERE c.data_assinatura IS NOT NULL
            WITH coalesce(c.fonte, c.source, 'OUTRO') AS fonte, left(toString(c.data_assinatura), 4) AS ano
            WHERE ano >= '2014' AND ano <= '2026'
            RETURN fonte, ano, count(*) AS n
            ORDER BY fonte, ano
            """
        ).data()
        for r in src_year_rows:
            contracts_by_source_year[str(r["fonte"])][str(r["ano"])] = int(r["n"])

        src_tot_rows = s.run(
            "MATCH (c:Contrato) RETURN coalesce(c.fonte, c.source, 'OUTRO') AS fonte, count(*) AS n"
        ).data()
        for r in src_tot_rows:
            totals_by_source[str(r["fonte"])] = int(r["n"])

        fornecedor_count = int(s.run("MATCH (f:Fornecedor) RETURN count(f) AS n").single()["n"])
        contrato_count = int(s.run("MATCH (c:Contrato) RETURN count(c) AS n").single()["n"])

        neo_map = {
            r["cnpj"]: dict(r)
            for r in s.run(
                """
                UNWIND $cs AS cnpj
                OPTIONAL MATCH (f:Fornecedor {cnpj: cnpj})
                OPTIONAL MATCH (f)-[:ASSINOU]->(c:Contrato)
                WITH cnpj, f IS NOT NULL AS in_neo4j,
                     count(DISTINCT CASE WHEN toUpper(coalesce(c.fonte, c.source, '')) CONTAINS 'PNCP' THEN c END) AS n_pncp,
                     count(DISTINCT CASE WHEN toUpper(coalesce(c.fonte, c.source, '')) CONTAINS 'MIDES' THEN c END) AS n_mides,
                     count(DISTINCT CASE WHEN toUpper(coalesce(c.fonte, c.source, '')) CONTAINS 'TRANSP' THEN c END) AS n_transp
                RETURN cnpj, in_neo4j, n_pncp, n_mides, n_transp
                """,
                cs=all_alvos,
            )
        }
    driver.close()

    # Build audit lag summaries
    lag_per_year = {}
    for py in sorted(reports_total_by_yr):
        stats = _summarize_lags(lags_by_pub[py])
        med_yrs = med_years_by_pub[py]
        pct_2021 = round(100.0 * sum(1 for y in med_yrs if y >= 2021) / len(med_yrs), 1) if med_yrs else 0.0
        pct_2024 = round(100.0 * sum(1 for y in med_yrs if y >= 2024) / len(med_yrs), 1) if med_yrs else 0.0
        lag_per_year[str(py)] = {
            "total_reports": int(reports_total_by_yr[py]),
            "reports_with_entities": reports_with_entities_by_yr.get(py, 0),
            **stats,
            "pct_med_contract_ge_2021": pct_2021,
            "pct_med_contract_ge_2024": pct_2024,
        }

    def _period_lag(y_min: int, y_max: int) -> dict[str, Any]:
        combined = [x for y in range(y_min, y_max + 1) for x in lags_by_pub[y]]
        return _summarize_lags(combined)

    # Build v5.3 ALVO_ACHADO x Neo4j / PNCP overlap
    overlap_per_year = {}
    for py in sorted(cnpjs_by_yr):
        cs = cnpjs_by_yr[py]
        in_n = sum(1 for c in cs if neo_map[c]["in_neo4j"])
        in_p = sum(1 for c in cs if neo_map[c]["n_pncp"] > 0)
        in_m = sum(1 for c in cs if neo_map[c]["n_mides"] > 0)
        in_t = sum(1 for c in cs if neo_map[c]["n_transp"] > 0)
        overlap_per_year[str(py)] = {
            "unique_alvos": len(cs),
            "in_neo4j": in_n,
            "in_neo4j_pct": round(100.0 * in_n / len(cs), 1),
            "in_pncp": in_p,
            "in_pncp_pct": round(100.0 * in_p / len(cs), 1),
            "in_mides": in_m,
            "in_mides_pct": round(100.0 * in_m / len(cs), 1),
            "in_transparencia": in_t,
            "in_transparencia_pct": round(100.0 * in_t / len(cs), 1),
        }

    overlap_periods = {}
    for label, yrs in [
        ("2016-2020", range(2016, 2021)),
        ("2021-2026", range(2021, 2027)),
        ("2022-2026", range(2022, 2027)),
        ("2023-2026", range(2023, 2027)),
    ]:
        u = set().union(*(cnpjs_by_yr[y] for y in yrs))
        in_n = sum(1 for c in u if neo_map[c]["in_neo4j"])
        in_p = sum(1 for c in u if neo_map[c]["n_pncp"] > 0)
        overlap_periods[label] = {
            "unique_alvos": len(u),
            "in_neo4j": in_n,
            "in_neo4j_pct": round(100.0 * in_n / max(1, len(u)), 1),
            "in_pncp": in_p,
            "in_pncp_pct": round(100.0 * in_p / max(1, len(u)), 1),
        }

    return {
        "neo4j_summary": {
            "fornecedores": fornecedor_count,
            "contratos_total": contrato_count,
            "totals_by_source": dict(totals_by_source),
            "contracts_by_source_year": dict(contracts_by_source_year),
        },
        "cgu_audit_lag": {
            "global_2016_2026": _summarize_lags(lags_all),
            "period_2016_2020": _period_lag(2016, 2020),
            "period_2022_2026": _period_lag(2022, 2026),
            "period_2023_2026": _period_lag(2023, 2026),
            "by_published_year": lag_per_year,
        },
        "cgu_v53_overlap": {
            "by_published_year": overlap_per_year,
            "periods": overlap_periods,
        },
        "elapsed_s": round(time.monotonic() - t0, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure empirical CGU audit lag and PNCP temporal overlap.")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB)
    parser.add_argument("--env-path", type=Path, default=BASE_TCC / "br-acc" / ".env")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    payload = compute_temporal_overlap(args.db_path, args.env_path)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
