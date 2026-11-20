"""Forensic Table Extractor (Spatial words-to-grid mapping, Multi-page stitching, Markdown GFM and multipliers)."""

from bisect import bisect_left, bisect_right
import json
import re
from typing import List, Dict, Any, Optional, Tuple
import pymupdf

from .validators import RE_CNPJ_RAW, parse_monetary_amount

_RE_WS = re.compile(r"\s+")
_RE_CLEAN_NUM = re.compile(
    r"^\s*R?\$?\s*([0-9]{1,3}(?:\.[0-9]{3})*(?:,[0-9]{2})|[0-9]+(?:,[0-9]{2}))\s*$"
)
_RE_VAL_HEADER = re.compile(
    r"valor|pre[çc]o|montante|total|custo|r\$|desembolso|repasse|dano|pago|contratado",
    re.IGNORECASE,
)
_RE_CAPTION = re.compile(
    r"^\s*((?:Tabela|Quadro|Demonstrativo)\s*(?:n[º°o.]?)?\s*(?:\d+[A-Za-z0-9.-]*|[IVXLCDM]{1,6})\s*[-–—:][^\n]{3,120})",
    re.IGNORECASE | re.MULTILINE,
)
_RE_DECIMAL_CELL = re.compile(r"\b\d{1,3}(?:\.\d{3})+,\d{2}\b")
_RE_ROW_NUM_PREFIX = re.compile(r"^\s*\d+\.\d+(?:\.\d+)?\.?\b")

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

    safe_headers = [str(h or "").strip() for h in (headers or [])]
    val_cols = set()
    for col_idx, h in enumerate(safe_headers):
        if _RE_VAL_HEADER.search(h):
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
            elif col_idx in val_cols or "R$" in cell_str or _RE_CLEAN_NUM.match(cell_str):
                m = _RE_CLEAN_NUM.match(cell_str)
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


def _finalize_extracted_grid(raw_rows: List[List[str]]) -> Tuple[List[str], List[List[str]]]:
    """Drops empty columns and splits header vs data rows cleanly."""
    if not raw_rows:
        return [], []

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
        or _RE_DECIMAL_CELL.search(first_row_joined)
        or _RE_ROW_NUM_PREFIX.match(compact_rows[0][0])
    )

    if is_first_row_data:
        headers = [f"Coluna {i+1}" for i in range(len(compact_rows[0]))]
        data_rows = compact_rows
    else:
        headers = compact_rows[0]
        data_rows = compact_rows[1:] if len(compact_rows) > 1 else compact_rows

    return headers, data_rows


def _extract_clean_rows_via_words(
    page: Any,
    tab: Any,
    words: List[Any],
) -> Tuple[List[str], List[List[str]]]:
    """
    Maps page words (extracted once in C via get_text('words')) into table cell bboxes
    using O(W log W) vertical slicing. Avoids O(R*C) full-page clip calls and preserves
    whole tokens/numbers across tight cell borders.
    """
    if not words:
        return _extract_clean_rows_via_clip(page, tab)

    tx0, ty0, tx1, ty1 = tab.bbox
    t_words = []
    for w in words:
        cx = (w[0] + w[2]) * 0.5
        cy = (w[1] + w[3]) * 0.5
        if tx0 - 1.0 <= cx <= tx1 + 1.0 and ty0 - 1.0 <= cy <= ty1 + 1.0:
            t_words.append((cy, cx, w))

    if not t_words:
        return [], []

    t_words.sort(key=lambda item: item[0])
    t_cys = [item[0] for item in t_words]

    raw_rows: List[List[str]] = []
    for row_obj in tab.rows:
        r_cells = row_obj.cells
        valid_cells = [c for c in r_cells if c is not None]
        if not valid_cells:
            continue
        ry0 = min(c[1] for c in valid_cells)
        ry1 = max(c[3] for c in valid_cells)
        lo = bisect_left(t_cys, ry0 - 0.5)
        hi = bisect_right(t_cys, ry1 + 0.5)
        r_slice = t_words[lo:hi]

        row_cells: List[str] = []
        for c in r_cells:
            if c is None:
                row_cells.append("")
            else:
                cx0, cy0, cx1, cy1 = c
                matched = [
                    item[2]
                    for item in r_slice
                    if cx0 <= item[1] <= cx1 and cy0 <= item[0] <= cy1
                ]
                if not matched:
                    row_cells.append("")
                elif len(matched) == 1:
                    row_cells.append(_RE_WS.sub(" ", matched[0][4]).strip())
                else:
                    matched.sort(key=lambda w: (w[5], w[6], w[7]))
                    row_cells.append(_RE_WS.sub(" ", " ".join(w[4] for w in matched)).strip())
        if any(row_cells):
            raw_rows.append(row_cells)

    return _finalize_extracted_grid(raw_rows)


def _extract_clean_rows_via_clip(page: Any, tab: Any, textpage: Any = None) -> Tuple[List[str], List[List[str]]]:
    """
    Fallback cell clipper when page words are unavailable.
    Extracts table cells by clipping each cell bounding box using a cached TextPage
    to avoid O(C * G) glyph-tree rebuilds.
    """
    cached_tp = textpage
    if cached_tp is None and callable(getattr(page, "get_textpage", None)):
        try:
            cached_tp = page.get_textpage()
        except Exception:
            cached_tp = None

    raw_rows: List[List[str]] = []
    for row_obj in tab.rows:
        row_cells = []
        for c in row_obj.cells:
            if c is None:
                row_cells.append("")
            else:
                if cached_tp is not None:
                    try:
                        txt = page.get_text("text", clip=c, textpage=cached_tp) or ""
                    except TypeError:
                        txt = page.get_text("text", clip=c) or ""
                else:
                    txt = page.get_text("text", clip=c) or ""
                cleaned = _RE_WS.sub(" ", txt).strip()
                row_cells.append(cleaned)
        if any(row_cells):
            raw_rows.append(row_cells)

    return _finalize_extracted_grid(raw_rows)


def _find_tables_fast(
    page: Any,
    strategy: str,
    captured_words: Optional[List[Any]] = None,
) -> Tuple[Any, List[Any]]:
    """
    Runs PyMuPDF line-based table detection with use_layout=False (skipping ONNX neural layout)
    and replaces PyMuPDF's expensive character-level rawdict walk with C-extracted words when safe.
    """
    pymupdf_table = getattr(pymupdf, "table", None)
    words_out: List[Any] = list(captured_words) if captured_words is not None else []
    can_fast_chars = (
        pymupdf_table is not None
        and hasattr(pymupdf_table, "make_chars")
        and hasattr(pymupdf_table, "CHARS")
        and hasattr(pymupdf_table, "textpage_flags")
    )

    if not can_fast_chars:
        try:
            tabs = page.find_tables(strategy=strategy, use_layout=False)
        except TypeError:
            tabs = page.find_tables(strategy=strategy)
        return tabs, words_out

    orig_make_chars = pymupdf_table.make_chars

    def _words_make_chars(target_page: Any, clip: Any = None) -> Any:
        tp = target_page.get_textpage(clip=clip, flags=pymupdf_table.textpage_flags())
        page_words = target_page.get_text("words", textpage=tp)
        # Keep the unclipped page words for cell extraction when page isn't rotated mid-call
        if clip is None and not words_out:
            words_out.extend(page_words)
        h = target_page.rect.height
        pno = target_page.number + 1
        db = h * target_page.number
        chars = pymupdf_table.CHARS._list()
        for w in page_words:
            x0, top, x1, bottom, txt = w[0], w[1], w[2], w[3], w[4]
            chars.append({
                "x0": x0,
                "top": top,
                "x1": x1,
                "bottom": bottom,
                "y0": h - bottom,
                "y1": h - top,
                "doctop": top + db,
                "page_number": pno,
                "width": x1 - x0,
                "height": bottom - top,
                "upright": True,
                "text": txt,
            })
        return tp

    pymupdf_table.make_chars = _words_make_chars
    try:
        try:
            tabs = page.find_tables(strategy=strategy, use_layout=False)
        except TypeError:
            tabs = page.find_tables(strategy=strategy)
    finally:
        pymupdf_table.make_chars = orig_make_chars

    return tabs, words_out


def extract_tables_from_fitz_page(
    page: Any,
    page_num: int,
    page_text: Optional[str] = None,
    textpage: Any = None,
) -> List[Dict[str, Any]]:
    """
    Extracts all tables from a PyMuPDF page using spatial word-to-cell mapping.
    Fast-paths pages with < 3 vector items, disables ONNX layout (use_layout=False),
    uses strategy='lines_strict' primary, and only falls back to 'lines' when the page
    explicitly mentions a table caption.
    """
    results: List[Dict[str, Any]] = []
    if page_text is None:
        page_text = (page.get_text("text", textpage=textpage) if textpage is not None else page.get_text("text")) or ""

    try:
        drawings = page.get_drawings()
        if not drawings:
            return results
        total_items = sum(len(d.get("items", ())) for d in drawings)
        if total_items < 3:
            return results
        if len(drawings) <= 2 and total_items < 6 and not RE_TABLE_MENTION.search(page_text):
            return results
    except Exception:
        pass

    found_tabs = None
    page_words: List[Any] = []

    try:
        tabs, page_words = _find_tables_fast(page, "lines_strict")
        if tabs and tabs.tables:
            found_tabs = tabs.tables
    except Exception:
        pass

    if not found_tabs and RE_TABLE_MENTION.search(page_text):
        try:
            tabs, page_words = _find_tables_fast(page, "lines", captured_words=page_words)
            if tabs and tabs.tables:
                found_tabs = tabs.tables
        except Exception:
            pass

    if not found_tabs:
        return results

    if not page_words:
        try:
            page_words = page.get_text("words", textpage=textpage) if textpage is not None else page.get_text("words")
        except Exception:
            page_words = []

    tab_list = found_tabs
    caption_matches = list(_RE_CAPTION.finditer(page_text))

    for t_idx, tab in enumerate(tab_list):
        if page_words and getattr(tab, "bbox", None) is not None and getattr(page, "rotation", 0) == 0:
            headers, rows = _extract_clean_rows_via_words(page, tab, page_words)
        else:
            headers, rows = _extract_clean_rows_via_clip(page, tab, textpage=textpage)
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
        did_merge = False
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
                did_merge = True
                i += 1
            else:
                break
        if did_merge or not cur.get("markdown_table"):
            cur["markdown_table"] = render_table_as_markdown(
                cur.get("headers", []), cur.get("rows", []), cur.get("caption", "")
            )
        merged.append(cur)
        i += 1

    return merged
