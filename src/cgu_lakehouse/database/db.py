"""Database access, migrations, and initialization for CGU Lakehouse."""

import sqlite3
from pathlib import Path
from typing import Optional

from ..config import DB_PATH

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    """Safely adds v5.0 columns and analytical views if opening an existing v4.0 database."""
    cursor = conn.cursor()
    # Check if reports table exists
    tbl = cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='reports'"
    ).fetchone()
    if not tbl:
        return

    # 1. Add full_markdown to reports
    rep_cols = {r[1] for r in cursor.execute("PRAGMA table_info(reports)").fetchall()}
    if "full_markdown" not in rep_cols:
        cursor.execute("ALTER TABLE reports ADD COLUMN full_markdown TEXT;")

    # 2. Add clean_markdown to report_sections
    sec_cols = {r[1] for r in cursor.execute("PRAGMA table_info(report_sections)").fetchall()}
    if "clean_markdown" not in sec_cols:
        cursor.execute("ALTER TABLE report_sections ADD COLUMN clean_markdown TEXT;")

    # 3. Add markdown_table to report_tables
    tab_cols = {r[1] for r in cursor.execute("PRAGMA table_info(report_tables)").fetchall()}
    if "markdown_table" not in tab_cols:
        cursor.execute("ALTER TABLE report_tables ADD COLUMN markdown_table TEXT;")

    # 4. v2 LLM Enrichment tables (immutable provenance alongside raw regex extraction)
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS report_llm_extractions (
            report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
            prompt_version TEXT NOT NULL,
            model_id TEXT,
            key_alias TEXT,
            has_confirmed_irregularity INTEGER DEFAULT 0,
            report_severity TEXT DEFAULT 'NENHUMA',
            executive_summary_forensic TEXT,
            findings_json TEXT DEFAULT '[]',
            entities_json TEXT DEFAULT '[]',
            recommendations_json TEXT DEFAULT '[]',
            raw_json TEXT,
            latency_ms INTEGER DEFAULT 0,
            status TEXT DEFAULT 'OK',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (report_id, prompt_version)
        );
        """
    )
    llm_rep_cols = {r[1] for r in cursor.execute("PRAGMA table_info(report_llm_extractions)").fetchall()}
    if "report_severity" not in llm_rep_cols:
        cursor.execute("ALTER TABLE report_llm_extractions ADD COLUMN report_severity TEXT DEFAULT 'NENHUMA';")

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_llm_judgments (
            report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
            cnpj TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            entity_name TEXT,
            triage_model_id TEXT,
            judge_model_id TEXT,
            entity_role_llm TEXT NOT NULL,
            typologies_json TEXT DEFAULT '[]',
            cgu_status TEXT DEFAULT 'INCONCLUSIVA',
            damage_brl REAL DEFAULT 0.0,
            literal_quote TEXT,
            quote_verified INTEGER DEFAULT 0,
            confidence REAL DEFAULT 0.0,
            judge_reviewed INTEGER DEFAULT 0,
            judge_overrode INTEGER DEFAULT 0,
            judge_rationale TEXT,
            bracc_aligned_trails_json TEXT DEFAULT '[]',
            raw_json TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (report_id, cnpj, prompt_version)
        );
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_judg_cnpj ON entity_llm_judgments(cnpj);"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_judg_role ON entity_llm_judgments(entity_role_llm, cgu_status);"
    )
    cursor.execute("DROP VIEW IF EXISTS v_llm_confirmed_targets;")
    cursor.execute(
        """
        CREATE VIEW IF NOT EXISTS v_llm_confirmed_targets AS
        SELECT
            j.report_id,
            j.cnpj,
            j.entity_name,
            j.prompt_version,
            j.entity_role_llm,
            j.typologies_json,
            j.bracc_aligned_trails_json,
            j.cgu_status,
            j.damage_brl,
            j.literal_quote,
            j.quote_verified,
            j.confidence,
            j.judge_reviewed,
            j.judge_overrode,
            r.title,
            r.service_type,
            r.audited_unit,
            r.uf,
            r.published_date,
            r.published_year
        FROM entity_llm_judgments j
        JOIN reports r ON r.id = j.report_id
        WHERE j.entity_role_llm IN ('ALVO_IRREGULARIDADE_CONFIRMADA', 'PARTICIPANTE_CONLUIO_COTACAO')
          AND j.cgu_status = 'CONFIRMADA';
        """
    )

    conn.commit()


def get_connection(db_path: Optional[str | Path] = None) -> sqlite3.Connection:
    """Returns a SQLite connection configured with WAL mode and foreign keys enabled."""
    target_path = Path(db_path) if db_path else DB_PATH
    target_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA cache_size = -131072;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA wal_autocheckpoint = 10000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    ensure_schema_migrations(conn)
    return conn


def init_db(
    conn: Optional[sqlite3.Connection] = None,
    db_path: Optional[str | Path] = None,
) -> sqlite3.Connection:
    """Initializes the database using schema.sql and runs seamless migrations."""
    if conn is None:
        conn = get_connection(db_path)

    with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
        schema_sql = f.read()

    conn.executescript(schema_sql)
    ensure_schema_migrations(conn)
    conn.commit()
    return conn
