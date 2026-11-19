"""
Recalibrate Quality Scores and Audit Warnings for all indexed reports
using the improved rules (regex precision and bounded phantom penalties).
"""
import sqlite3
import json
from pathlib import Path

from src.cgu_lakehouse.parsers.sanity_auditor import audit_and_self_heal_report
from src.cgu_lakehouse.parsers.table_extractor import RE_TABLE_MENTION

DB_PATH = Path("data/cgu_lakehouse.db")

def recalibrate():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT id FROM reports WHERE status = 'INDEXED'")
    reports = cursor.fetchall()
    print(f"Recalibrating {len(reports)} indexed reports...")

    for r in reports:
        rep_id = r["id"]

        # 1. Update mentions_table_in_text for each page of this report using updated RE_TABLE_MENTION
        pages = cursor.execute(
            "SELECT id, page_text FROM report_pages WHERE report_id = ?",
            (rep_id,),
        ).fetchall()

        for p in pages:
            mentions = 1 if RE_TABLE_MENTION.search(p["page_text"] or "") else 0
            cursor.execute(
                "UPDATE report_pages SET mentions_table_in_text = ? WHERE id = ?",
                (mentions, p["id"]),
            )

        # 2. Re-run audit_and_self_heal_report
        audit_and_self_heal_report(conn, rep_id)

    conn.commit()
    conn.close()
    print("Recalibration complete!")

if __name__ == "__main__":
    recalibrate()
