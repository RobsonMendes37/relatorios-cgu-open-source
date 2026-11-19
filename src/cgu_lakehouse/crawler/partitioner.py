"""Date Window Partitioner for CGU e-Aud (B1 - 10,000 items bypass)."""

import datetime
from typing import List, Tuple, Optional
import sqlite3


def format_cgu_date(dt: datetime.date) -> str:
    """Formats a date object to CGU API DD/MM/YYYY format."""
    return dt.strftime("%d/%m/%Y")


def parse_cgu_date(date_str: str) -> datetime.date:
    """Parses DD/MM/YYYY to date object."""
    return datetime.datetime.strptime(date_str, "%d/%m/%Y").date()


def split_date_window(
    date_start_str: str,
    date_end_str: str,
) -> Tuple[Tuple[str, str], Tuple[str, str]]:
    """
    Splits a date window in half.
    Returns: ((start1, end1), (start2, end2)) in DD/MM/YYYY format.
    """
    d_start = parse_cgu_date(date_start_str)
    d_end = parse_cgu_date(date_end_str)

    delta = (d_end - d_start).days
    midpoint_days = delta // 2

    d_mid1 = d_start + datetime.timedelta(days=midpoint_days)
    d_mid2 = d_mid1 + datetime.timedelta(days=1)

    if d_mid2 > d_end:
        d_mid2 = d_end

    return (
        (format_cgu_date(d_start), format_cgu_date(d_mid1)),
        (format_cgu_date(d_mid2), format_cgu_date(d_end)),
    )


def should_split_window(total_count: int, threshold: int = 9500) -> bool:
    """Determines whether a window exceeds the safety threshold for CGU's 10,000 item limit."""
    return total_count >= threshold


def generate_initial_windows(
    start_year: int = 2018,
    end_year: int = 2026,
    step_months: int = 6,
) -> List[Tuple[str, str]]:
    """
    Generates standard initial date windows (e.g. 6-month blocks).
    """
    windows = []
    current_date = datetime.date(start_year, 1, 1)
    final_date = datetime.date(end_year, 12, 31)

    while current_date <= final_date:
        # Approximate 6 months or until next boundary
        next_month = current_date.month + step_months
        next_year = current_date.year + (next_month - 1) // 12
        next_month = ((next_month - 1) % 12) + 1

        end_of_block = datetime.date(next_year, next_month, 1) - datetime.timedelta(days=1)
        if end_of_block > final_date:
            end_of_block = final_date

        windows.append((format_cgu_date(current_date), format_cgu_date(end_of_block)))
        current_date = end_of_block + datetime.timedelta(days=1)

    return windows


def register_job_window(
    conn: sqlite3.Connection,
    date_start: str,
    date_end: str,
    status: str = "PENDING",
) -> str:
    """Registers a date window into ingestion_jobs table."""
    window_key = f"{date_start}_{date_end}"
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT OR IGNORE INTO ingestion_jobs (window_key, date_start, date_end, status)
        VALUES (?, ?, ?, ?)
        """,
        (window_key, date_start, date_end, status),
    )
    conn.commit()
    return window_key
