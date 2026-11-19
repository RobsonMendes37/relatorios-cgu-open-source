"""Forensic Table Extractor (Spatial clip=bbox Grid, Zebra, Multi-page stitching, Markdown GFM and multipliers)."""

import json
import re
from typing import List, Dict, Any, Optional, Tuple

from .validators import RE_CNPJ_RAW, parse_monetary_amount

# Matches true table captions at start of a line OR explicit forward declarations ("Tabela 1 a seguir:")
# Ignores retrospective prose references like "após o Quadro 4", "do Quadro 2 (p. 9)"
RE_TABLE_MENTION = re.compile(
    r"(?:^\s*(?:Tabela|Quadro|Demonstrativo)\s*(?:n[º°o.]?)?\s*(?:\d+[A-Za-z0-9.-]*|[IVXLCDM]{1,6})\b(?:\s*[-–—:.]|\s+[A-ZÀ-Ÿ])|"
    r"\b(?:Tabela|Quadro|Demonstrativo)\s*(?:n[º°o.]?)?\s*(?:\d+[A-Za-z0-9.-]*|[IVXLCDM]{1,6})\b[^.\n]{0,40}(?:a\s+seguir|abaixo|:))",
    re.IGNORECASE | re.MULTILINE,
)

RE_MULTIPLIER_HEADER = re.compile(
    r"(?:em\s+R\$\s*(?P<mult>bilh[oõ]es|bilh[aã]o|milh[oõ]es|milh[aã]o|mil)|\((?:R\$\s*)?(?P<mult2>bilh[oõ]es|bilh[aã]o|milh[oõ]es|milh[aã]o|mil)\))",
    re.IGNORECASE,
)


def detect_unit_multiplier(headers: List[Optional[str]], caption: str = "") -> float:
    """Detects if headers or table caption indicate values in R$ mil or R$ milhões."""
    safe_headers = [str(h or "").strip() for h in (headers or [])]
    combined = " ".join(safe_headers) + " " + str(caption or "")
    match = RE_MULTIPLIER_HEADER.search(combined)
    if match:
        unit = (match.group("mult") or match.group("mult2") or "").lower()
        if "bilh" in unit:
            return 1_000_000_000.0
        if "milh" in unit:
            return 1_000_000.0
        if "mil" in unit:
            return 1_000.0
    return 1.0


def analyze_table_cells(
    headers: List[Optional[str]],
    rows: List[List[Optional[str]]],
    unit_multiplier: float = 1.0,
) -> Tuple[float, float, int]:
    """
    Analyzes cell contents to calculate:
    (max_monetary_brl, sum_monetary_brl, has_cnpj)
    """
    max_val = 0.0
    total_val = 0.0
    has_cnpj = 0

    re_clean_num = re.compile(
        r"^\s*R?\$?\s*([0-9]{1,3}(?:\.[0-9]{3})*(?:,[0-9]{2})|[0-9]+(?:,[0-9]{2}))\s*$"
    )
    re_val_header = re.compile(
        r"valor|pre[çc]o|montante|total|custo|r\$|desembolso|repasse|dano|pago|contratado",
        re.IGNORECASE,
    )

    safe_headers = [str(h or "").strip() for h in (headers or [])]
    val_cols = set()
    for col_idx, h in enumerate(safe_headers):
        if re_val_header.search(h):
            val_cols.add(col_idx)

    for row in rows:
        if not row:
            continue
        row_text_joined = " ".join(str(c or "") for c in row).lower()
        is_total_row = bool(re.match(r"^\s*(?:valor\s+)?total\b", row_text_joined))

        for col_idx, cell in enumerate(row):
            if not cell:
                continue
            cell_str = str(cell).strip()

            # Check CNPJ presence
            if not has_cnpj and RE_CNPJ_RAW.search(cell_str):
                has_cnpj = 1

            # Check monetary amount with explicit R$ or decimal currency format
            parsed = parse_monetary_amount(cell_str)
            if parsed is not None and parsed > 0:
                amount = parsed * (
                    unit_multiplier
                    if "mil" not in cell_str.lower() and "milh" not in cell_str.lower()
                    else 1.0
                )
                if amount > max_val:
                    max_val = amount
                if not is_total_row:
                    total_val += amount
            elif col_idx in val_cols or "R$" in cell_str or re_clean_num.match(cell_str):
                m = re_clean_num.match(cell_str)
                if m:
                    try:
                        n_str = m.group(1).replace(".", "").replace(",", ".")
                        raw_num = float(n_str)
                        val = raw_num * unit_multiplier
                        if val > max_val:
                            max_val = val
                        if not is_total_row:
                            total_val += val
                    except ValueError:
                        pass

    if total_val == 0.0 and max_val > 0.0:
        total_val = max_val

    return round(max_val, 2), round(total_val, 2), has_cnpj


def render_table_as_markdown(
    headers: List[Optional[str]],
    rows: List[List[Optional[str]]],
    caption: str = "",
) -> str:
    """Renders an extracted table into clean GitHub-Flavored Markdown (GFM)."""
    safe_headers = [re.sub(r"\s+", " ", str(h or "")).strip().replace("|", "/") for h in (headers or [])]
    if not safe_headers and rows:
        col_len = len(rows[0])
        safe_headers = [f"Coluna {i+1}" for i in range(col_len)]
    if not safe_headers:
        return ""

    col_count = len(safe_headers)
    # Fill empty header names
    for idx in range(col_count):
        if not safe_headers[idx]:
            safe_headers[idx] = f"Col {idx+1}"

    lines = []
    if caption:
        lines.append(f"**{caption.strip()}**\n")

    lines.append("| " + " | ".join(safe_headers) + " |")
    lines.append("| " + " | ".join(["---"] * col_count) + " |")

    for r in rows:
        if not r:
            continue
        cells = [re.sub(r"\s+", " ", str(c or "")).strip().replace("|", "/") for c in r]
        if not any(cells):
            continue
        padded = (cells + [""] * col_count)[:col_count]
        lines.append("| " + " | ".join(padded) + " |")

    return "\n".join(lines)


def _extract_clean_rows_via_clip(page: Any, tab: Any) -> Tuple[List[str], List[List[str]]]:
    """
    Extracts table cells by clipping each cell bounding box with page.get_text("text", clip=c).
    This completely avoids PyMuPDF tab.extract() baseline-splitting bug on CGU PDFs
    where punctuation ('.', ',', '-') is separated from digits!
    """
    raw_rows: List[List[str]] = []
    for row_obj in tab.rows:
        row_cells = []
        for c in row_obj.cells:
            if c is None:
                row_cells.append("")
            else:
                txt = page.get_text("text", clip=c) or ""
                cleaned = re.sub(r"\s+", " ", txt).strip()
                row_cells.append(cleaned)
        if any(row_cells):
            raw_rows.append(row_cells)

    if not raw_rows:
        return [], []

    # Remove columns that are 100% empty across all rows
    col_count = max(len(r) for r in raw_rows)
    non_empty_cols = [
        col_idx
        for col_idx in range(col_count)
        if any(col_idx < len(r) and r[col_idx].strip() for r in raw_rows)
    ]

    if not non_empty_cols:
        return [], []

    compact_rows = [
        [r[col_idx] if col_idx < len(r) else "" for col_idx in non_empty_cols]
        for r in raw_rows
    ]

    first_row_joined = " ".join(compact_rows[0])
    is_first_row_data = bool(
        RE_CNPJ_RAW.search(first_row_joined)
        or re.search(r"\b\d{1,3}(?:\.\d{3})+,\d{2}\b", first_row_joined)
        or re.match(r"^\s*\d+\.\d+(?:\.\d+)?\.?\b", compact_rows[0][0])
    )

    if is_first_row_data:
        headers = [f"Coluna {i+1}" for i in range(len(compact_rows[0]))]
        data_rows = compact_rows
    else:
        headers = compact_rows[0]
        data_rows = compact_rows[1:] if len(compact_rows) > 1 else compact_rows

    return headers, data_rows


def extract_tables_from_fitz_page(page: Any, page_num: int) -> List[Dict[str, Any]]:
    """
    Extracts all tables from a PyMuPDF page using spatial bbox clipping.
    Fast-paths pages with zero vector drawings, uses strategy='lines_strict' primary,
    and only falls back to 'lines' when the page explicitly mentions a table caption.
    """
    results: List[Dict[str, Any]] = []
    try:
        if not page.get_drawings():
            return results
    except Exception:
        pass

    page_text = page.get_text("text") or ""
    found_tabs = None

    try:
        tabs = page.find_tables(strategy="lines_strict")
        if tabs and tabs.tables:
            found_tabs = tabs.tables
    except Exception:
        pass

    if not found_tabs and RE_TABLE_MENTION.search(page_text):
        try:
            tabs = page.find_tables(strategy="lines")
            if tabs and tabs.tables:
                found_tabs = tabs.tables
        except Exception:
            pass

    if not found_tabs:
        return results

    tab_list = found_tabs
    caption_matches = list(
        re.finditer(
            r"^\s*((?:Tabela|Quadro|Demonstrativo)\s*(?:n[º°o.]?)?\s*(?:\d+[A-Za-z0-9.-]*|[IVXLCDM]{1,6})\s*[-–—:][^\n]{3,120})",
            page_text,
            re.IGNORECASE | re.MULTILINE,
        )
    )

    for t_idx, tab in enumerate(tab_list):
        headers, rows = _extract_clean_rows_via_clip(page, tab)
        if not rows or (len(headers) < 2 and len(rows) < 2):
            continue

        caption = (
            caption_matches[t_idx].group(1).strip()
            if t_idx < len(caption_matches)
            else f"Tabela {t_idx + 1} da página {page_num}"
        )
        mult = detect_unit_multiplier(headers, caption)
        max_v, sum_v, has_c = analyze_table_cells(headers, rows, mult)
        md_table = render_table_as_markdown(headers, rows, caption)

        results.append({
            "page_number": page_num,
            "page_end": page_num,
            "table_index": t_idx + 1,
            "extraction_strategy": "PYMUPDF_GRID",
            "unit_multiplier": mult,
            "caption": caption,
            "headers": headers,
            "rows": rows,
            "markdown_table": md_table,
            "row_count": len(rows),
            "col_count": len(headers),
            "max_monetary_brl": max_v,
            "sum_monetary_brl": sum_v,
            "has_cnpj": has_c,
        })

    return results


def extract_whitespace_aligned_table(text: str) -> Optional[Dict[str, Any]]:
    """
    Self-healing fallback: detects tabular data in plain text formatted with multiple
    spaces/columns when no vector lines exist (Zebra or space aligned).
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    candidate_rows = []

    for line in lines:
        parts = [p.strip() for p in re.split(r"\s{2,}|\t+", line) if p.strip()]
        if len(parts) >= 3:
            candidate_rows.append(parts)

    if len(candidate_rows) >= 2:
        headers = candidate_rows[0]
        aligned_rows = []
        for r in candidate_rows[1:]:
            if len(r) == len(headers):
                aligned_rows.append(r)
            elif abs(len(r) - len(headers)) <= 1:
                padded = r[: len(headers)] + [""] * max(0, len(headers) - len(r))
                aligned_rows.append(padded)

        if aligned_rows:
            caption = "Tabela recuperada via alinhamento de espaços"
            multiplier = detect_unit_multiplier(headers, caption)
            max_v, sum_v, has_c = analyze_table_cells(headers, aligned_rows, multiplier)
            md_table = render_table_as_markdown(headers, aligned_rows, caption)
            return {
                "extraction_strategy": "WHITESPACE_FALLBACK",
                "caption": caption,
                "headers": headers,
                "rows": aligned_rows,
                "markdown_table": md_table,
                "unit_multiplier": multiplier,
                "row_count": len(aligned_rows),
                "col_count": len(headers),
                "max_monetary_brl": max_v,
                "sum_monetary_brl": sum_v,
                "has_cnpj": has_c,
            }
    return None


def merge_multipage_tables(tables: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Stitches multi-page tables together when a table continues on the subsequent page.
    """
    if not tables:
        return []

    merged: List[Dict[str, Any]] = []
    i = 0
    while i < len(tables):
        cur = tables[i]
        while i + 1 < len(tables):
            nxt = tables[i + 1]
            if (
                nxt["page_number"] == cur["page_end"] + 1
                and nxt["col_count"] == cur["col_count"]
                and (nxt["headers"] == cur["headers"] or nxt.get("is_continuation", False))
            ):
                cur["page_end"] = nxt["page_end"]
                cur["rows"].extend(nxt["rows"])
                cur["row_count"] = len(cur["rows"])
                cur["max_monetary_brl"] = max(cur["max_monetary_brl"], nxt["max_monetary_brl"])
                cur["sum_monetary_brl"] = round(cur["sum_monetary_brl"] + nxt["sum_monetary_brl"], 2)
                cur["has_cnpj"] = 1 if (cur["has_cnpj"] or nxt["has_cnpj"]) else 0
                cur["markdown_table"] = render_table_as_markdown(
                    cur["headers"], cur["rows"], cur.get("caption", "")
                )
                i += 1
            else:
                break
        if "markdown_table" not in cur or not cur["markdown_table"]:
            cur["markdown_table"] = render_table_as_markdown(
                cur.get("headers", []), cur.get("rows", []), cur.get("caption", "")
            )
        merged.append(cur)
        i += 1

    return merged
