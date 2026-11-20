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
