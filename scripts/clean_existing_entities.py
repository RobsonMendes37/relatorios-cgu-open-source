"""
Cleans up existing report_entities in data/cgu_lakehouse.db:
- Strips leading noise from raw_value, entity_name, and canonical_name
- Removes invalid entities matching false-positive adjectives (limitada, resposta a sa, etc.)
- Re-canonicalizes
"""
import sqlite3
import re
from pathlib import Path

from src.cgu_lakehouse.parsers.validators import (
    clean_company_raw_name,
    canonicalize_company_name,
    RE_COMPANY_BY_SUFFIX,
    RE_COMPANY_BY_PREFIX,
)

DB_PATH = Path("data/cgu_lakehouse.db")

INVALID_TERMS = {
    "trabalho de revisao limitada",
    "realizacao limitada",
    "possuem capacidade limitada",
    "capacidade limitada",
    "resposta a sa",
    "por meio da sa",
    "da sa",
    "a sa",
    "02 pb ref a sa",
    "deste relatorio em relacao ao caso concreto da rlam resposta a sa",
    "que contribuiram para a formacao de opiniao dos auditores resposta a sa",
}

def clean_database_entities():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT id, entity_type, raw_value, entity_name FROM report_entities WHERE entity_type = 'RAZAO_SOCIAL'")
    rows = cursor.fetchall()
    print(f"Auditing {len(rows)} RAZAO_SOCIAL entities...")

    deleted_count = 0
    updated_count = 0

    for r in rows:
        raw = r["raw_value"] or ""
        cleaned = clean_company_raw_name(raw)
        canon = canonicalize_company_name(cleaned)

        # Check if it matches invalid terms
        if canon in INVALID_TERMS or "resposta a sa" in canon or canon.endswith("limitada") and len(canon.split()) <= 2 and canon not in ("empresa limitada",):
            cursor.execute("DELETE FROM report_entities WHERE id = ?", (r["id"],))
            deleted_count += 1
            continue

        if cleaned != raw:
            cursor.execute(
                """
                UPDATE report_entities
                SET raw_value = ?,
                    entity_name = ?,
                    normalized_value = ?,
                    canonical_name = ?
                WHERE id = ?
                """,
                (cleaned, cleaned, canon, canon, r["id"]),
            )
            updated_count += 1

    conn.commit()
    conn.close()
    print(f"Cleaned entities: {updated_count} updated, {deleted_count} false positives removed.")

if __name__ == "__main__":
    clean_database_entities()
