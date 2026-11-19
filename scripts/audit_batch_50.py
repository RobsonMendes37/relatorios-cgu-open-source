"""
Audit script for CGU Lakehouse Batch 50
Extracts forensic statistics, quality scores, entity metrics, and error points.
"""
import sqlite3
import json
from collections import Counter
from pathlib import Path

DB_PATH = Path("data/cgu_lakehouse.db")

def run_audit():
    if not DB_PATH.exists():
        print(f"Database not found at {DB_PATH}")
        return

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # 1. Total overview
    cursor.execute("SELECT status, count(*) as c FROM ingestion_jobs GROUP BY status")
    jobs_summary = {row["status"]: row["c"] for row in cursor.fetchall()}

    cursor.execute("SELECT count(*) FROM reports WHERE status = 'INDEXED'")
    processed_count = cursor.fetchone()[0]

    cursor.execute("SELECT count(*) FROM reports")
    total_catalog = cursor.fetchone()[0]

    print("=" * 60)
    print(f"CGU LAKEHOUSE BATCH AUDIT (Indexed: {processed_count} / Total Catalog: {total_catalog})")
    print("=" * 60)
    print(f"Jobs: {jobs_summary}")

    # 2. Level 2-6 metrics
    cursor.execute("SELECT count(*) FROM report_pages")
    total_pages = cursor.fetchone()[0]

    cursor.execute("SELECT section_type, count(*) as c FROM report_sections GROUP BY section_type ORDER BY c DESC")
    sections_by_type = {row["section_type"]: row["c"] for row in cursor.fetchall()}
    total_sections = sum(sections_by_type.values())

    cursor.execute("SELECT count(*), sum(row_count), sum(sum_monetary_brl) FROM report_tables")
    tab_count, total_rows, total_brl = cursor.fetchone()
    total_brl = total_brl or 0.0

    cursor.execute("SELECT count(*) FROM report_embeddings")
    total_embeddings = cursor.fetchone()[0]

    cursor.execute("SELECT entity_type, count(*) as c FROM report_entities GROUP BY entity_type ORDER BY c DESC")
    entities_by_type = {row["entity_type"]: row["c"] for row in cursor.fetchall()}
    total_entities = sum(entities_by_type.values())

    cursor.execute("SELECT count(*) FROM report_entities WHERE is_negated = 1")
    negated_count = cursor.fetchone()[0]

    cursor.execute("SELECT count(*) FROM report_entities WHERE entity_role = 'CITADO_EM_DEFESA'")
    defense_count = cursor.fetchone()[0]

    cursor.execute("SELECT count(*) FROM report_entities WHERE entity_type = 'CNPJ_DIGITO_DIVERGENTE'")
    divergente_count = cursor.fetchone()[0]

    print("\n--- 6-LEVEL DECOMPOSITION METRICS ---")
    print(f"L1 Reports Processed: {processed_count}")
    print(f"L2 Pages Extracted:   {total_pages} (avg {total_pages/max(processed_count, 1):.1f} pág/rel)")
    print(f"L3 Sections Detected: {total_sections} (avg {total_sections/max(processed_count, 1):.1f} sec/rel)")
    for st, c in sections_by_type.items():
        print(f"    - {st}: {c}")
    print(f"L4 Tables Extracted:   {tab_count} (total rows: {total_rows}, total BRL: R$ {total_brl:,.2f})")
    print(f"L5 Entities Extracted: {total_entities} (avg {total_entities/max(processed_count, 1):.1f} ent/rel)")
    for et, c in entities_by_type.items():
        print(f"    - {et}: {c}")
    print(f"    * Flags: Negadas={negated_count}, Em Defesa={defense_count}, CNPJ Divergente={divergente_count}")
    print(f"L6 Embeddings:         {total_embeddings}")

    # 3. Quality score distribution & Warnings
    cursor.execute("SELECT quality_score, quality_warnings_json, id, title, page_count FROM reports WHERE status = 'INDEXED'")
    reports = cursor.fetchall()

    scores = [r["quality_score"] for r in reports]
    avg_score = sum(scores) / max(len(scores), 1)
    
    score_100 = sum(1 for s in scores if s == 100)
    score_80_99 = sum(1 for s in scores if 80 <= s < 100)
    score_50_79 = sum(1 for s in scores if 50 <= s < 80)
    score_below_50 = sum(1 for s in scores if s < 50)

    print("\n--- QUALITY SCORE DISTRIBUTION ---")
    print(f"Média: {avg_score:.1f}% (Min: {min(scores) if scores else 0}%, Max: {max(scores) if scores else 0}%)")
    print(f"Score 100%:    {score_100} ({score_100/max(len(scores),1)*100:.1f}%)")
    print(f"Score 80-99%:  {score_80_99} ({score_80_99/max(len(scores),1)*100:.1f}%)")
    print(f"Score 50-79%:  {score_50_79} ({score_50_79/max(len(scores),1)*100:.1f}%)")
    print(f"Score < 50%:   {score_below_50} ({score_below_50/max(len(scores),1)*100:.1f}%)")

    # Warnings breakdown
    all_warnings = Counter()
    for r in reports:
        w_json = r["quality_warnings_json"]
        if w_json:
            try:
                w_list = json.loads(w_json)
                for w in w_list:
                    if isinstance(w, dict):
                        code = w.get("type", "UNKNOWN")
                    else:
                        code = str(w).split(":")[0].strip()
                    all_warnings[code] += 1
            except Exception:
                pass

    print("\n--- WARNINGS OCCURRENCE ---")
    for code, count in all_warnings.most_common():
        print(f"    - {code}: {count} ocorrências")

    # Reports with score < 80%
    low_score_reports = [r for r in reports if r["quality_score"] < 80]
    print(f"\n--- RELATÓRIOS COM SCORE < 80% ({len(low_score_reports)}) ---")
    for r in low_score_reports:
        title_str = r['title'] or "Sem Título"
        print(f"ID #{r['id']} ({r['page_count']} pág) - Score: {r['quality_score']}%")
        print(f"   Título: {title_str[:80]}...")
        print(f"   Avisos: {r['quality_warnings_json']}")

    # 4. Sample entities check
    print("\n--- SAMPLE ENTITIES FOR AUDIT ---")
    cursor.execute("SELECT entity_type, raw_value, normalized_value, cnpj_root, is_negated, entity_role FROM report_entities WHERE entity_type = 'CNPJ' LIMIT 10")
    print("CNPJs:")
    for r in cursor.fetchall():
        print(f"   {r['raw_value']} (root={r['cnpj_root']}) neg={r['is_negated']} role={r['entity_role']}")

    cursor.execute("SELECT raw_value, normalized_value FROM report_entities WHERE entity_type = 'RAZAO_SOCIAL' LIMIT 15")
    print("\nRazões Sociais:")
    for r in cursor.fetchall():
        print(f"   {r['raw_value']} -> {r['normalized_value']}")

    cursor.execute("SELECT entity_type, raw_value, normalized_value FROM report_entities WHERE entity_type IN ('CONTRATO', 'PREGAO', 'PROCESSO_SEI', 'CONVENIO') LIMIT 15")
    print("\nProcessos / Contratos / Pregões:")
    for r in cursor.fetchall():
        print(f"   [{r['entity_type']}] {r['raw_value']}")

    conn.close()

if __name__ == "__main__":
    run_audit()
