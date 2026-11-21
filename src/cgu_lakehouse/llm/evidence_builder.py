"""Compact Digest & Evidence Pack builders plus deterministic quote grounding verification."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any, Dict, List, Optional

_RE_FINDING_SIGNAL = re.compile(
    r"(?:constata[çc][aã]o|achado|irregularidade|sobrepre[çc]o|superfaturamento|direcionamento|"
    r"preju[ií]zo|dano\s+ao\s+er[áa]rio|fraude|conluio|recomenda[çc][aã]o|conclus[aã]o|dispensa\s+indevida)",
    re.IGNORECASE,
)
_RE_HEADING_LINE = re.compile(
    r"^\s*(?:constata[çc][aã]o|achado|subitem|item|recomenda[çc][aã]o|\d{1,2}\.\d{1,2}(?:\.\d{1,2})?\.?)\b.{0,120}$",
    re.IGNORECASE | re.MULTILINE,
)
_RE_WS = re.compile(r"\s+")


def format_cnpj(digits: str) -> str:
    d = "".join(ch for ch in (digits or "") if ch.isdigit())
    if len(d) != 14:
        return digits
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"


def normalize_for_grounding(text: str) -> str:
    """Normalizes accents, case, punctuation, and whitespace for robust quote grounding."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_str = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    clean = re.sub(r"[^a-z0-9\s]", " ", ascii_str)
    return _RE_WS.sub(" ", clean).strip()


def verify_quote_grounding(quote: str, source_text: str) -> bool:
    """
    Verifies whether an LLM-cited literal quote actually appears in the supplied source text.
    Checks exact normalized substring match first, then contiguous token-sequence overlap (>=85%).
    """
    nq = normalize_for_grounding(quote)
    ns = normalize_for_grounding(source_text)
    if len(nq) < 12 or not ns:
        return False
    if nq in ns:
        return True

    q_tokens = nq.split()
    if len(q_tokens) < 4:
        return False

    s_tokens = ns.split()
    if len(s_tokens) < len(q_tokens):
        return False

    # Check if anchor 3-gram exists and >= 85% of quote tokens match inside local window
    win_len = len(q_tokens)
    anchor_len = min(3, win_len)
    s_joined = " ".join(s_tokens)
    q_token_set = set(q_tokens)
    hits_anchor = False
    for start in range(len(q_tokens) - anchor_len + 1):
        sub = " ".join(q_tokens[start : start + anchor_len])
        idx = s_joined.find(sub)
        if idx != -1:
            hits_anchor = True
            # Slice character window around match in s_joined
            w_start = max(0, idx - len(nq))
            w_end = min(len(s_joined), idx + len(nq) * 2)
            local_tokens = set(s_joined[w_start:w_end].split())
            overlap = len(q_token_set & local_tokens) / max(1, len(q_token_set))
            if overlap >= 0.85:
                return True

    if not hits_anchor:
        return False
    return False


def _nearest_heading_before(text: str, pos: int) -> str:
    prefix = text[:pos]
    matches = list(_RE_HEADING_LINE.finditer(prefix))
    if not matches:
        return ""
    return _RE_WS.sub(" ", matches[-1].group(0)).strip()


def _preceding_paragraph(text: str, pos: int, max_len: int = 450) -> str:
    prefix = text[:pos]
    blocks = [b.strip() for b in re.split(r"\n\s*\n", prefix) if b.strip()]
    if len(blocks) >= 2:
        prev = _RE_WS.sub(" ", blocks[-2]).strip()
        return prev[-max_len:] if len(prev) > max_len else prev
    return ""


def build_report_digest(
    conn: sqlite3.Connection,
    report_id: int,
    max_chars: int = 9000,
) -> Optional[Dict[str, Any]]:
    """
    Constructs a token-efficient forensic digest (~2K tokens) covering an entire CGU report
    even if the original PDF has hundreds of pages.
    """
    rep = conn.execute(
        """
        SELECT id, external_number, title, service_type, audited_unit, uf,
               published_date, published_year, executive_summary, page_count
        FROM reports WHERE id = ?
        """,
        (report_id,),
    ).fetchone()
    if not rep:
        return None

    pages = conn.execute(
        """
        SELECT page_number, section_type, is_toc_page, page_text
        FROM report_pages
        WHERE report_id = ?
        ORDER BY page_number ASC
        """,
        (report_id,),
    ).fetchall()

    ents = conn.execute(
        """
        SELECT DISTINCT entity_type, normalized_value, entity_name, entity_role, infraction_category
        FROM report_entities
        WHERE report_id = ?
          AND entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE', 'RAZAO_SOCIAL')
        ORDER BY CASE WHEN entity_type LIKE 'CNPJ%' THEN 0 ELSE 1 END, normalized_value
        LIMIT 30
        """,
        (report_id,),
    ).fetchall()

    header_lines = [
        f"RELATORIO_ID: {rep['id']} | NUM_EXTERNO: {rep['external_number'] or rep['id']}",
        f"TITULO: {rep['title'] or ''}",
        f"TIPO_SERVICO: {rep['service_type'] or 'N/D'} | UNIDADE_AUDITADA: {rep['audited_unit'] or 'N/D'} | UF: {rep['uf'] or 'N/D'} | DATA: {rep['published_date'] or 'N/D'} | PAGINAS: {rep['page_count'] or len(pages)}",
    ]
    if rep["executive_summary"]:
        header_lines.append(f"RESUMO_EAUD: {_RE_WS.sub(' ', rep['executive_summary']).strip()[:1200]}")

    if ents:
        ent_strs = []
        for e in ents[:20]:
            ident = format_cnpj(e["normalized_value"]) if e["entity_type"].startswith("CNPJ") else "SEM_CNPJ"
            nm = e["entity_name"] or "-"
            ent_strs.append(f"{nm} ({ident}) [{e['entity_role']}/{e['infraction_category']}]")
        header_lines.append("ENTIDADES_EXTRAIDAS: " + "; ".join(ent_strs))

    header_block = "\n".join(header_lines)
    budget = max(1500, max_chars - len(header_block) - 200)

    # Score pages so findings, intro, and conclusion take priority even if TOC/MANIFESTACAO labels shifted
    scored_pages = []
    for idx, p in enumerate(pages):
        if p["is_toc_page"]:
            continue
        txt = _RE_WS.sub(" ", (p["page_text"] or "")).strip()
        if len(txt) < 40:
            continue
        sec = p["section_type"] or ""
        score = 0
        if p["page_number"] <= 3:
            score += 3
        if sec in ("INTRODUCAO", "RESULTADOS_EXAMES", "CONCLUSAO"):
            score += 4
        if _RE_FINDING_SIGNAL.search(txt):
            score += 5
        if "cnpj" in txt.lower() or "r$" in txt.lower():
            score += 3
        if idx >= max(0, len(pages) - 2):
            score += 3
        scored_pages.append((score, p["page_number"], sec, txt))

    scored_pages.sort(key=lambda x: (-x[0], x[1]))
    # Keep chronological order among selected highest-signal pages
    selected = []
    used_chars = 0
    per_page_cap = 1100
    for score, pnum, sec, txt in scored_pages:
        snippet = txt[:per_page_cap]
        if used_chars + len(snippet) + 30 > budget:
            if not selected:
                snippet = txt[:budget]
            else:
                continue
        selected.append((pnum, sec, snippet))
        used_chars += len(snippet) + 30
        if used_chars >= budget:
            break

    selected.sort(key=lambda x: x[0])
    body_chunks = [f"[PAG {pnum} | {sec}]\n{snip}" for pnum, sec, snip in selected]
    digest_text = header_block + "\n\n=== TRECHOS PRIORITARIOS DO RELATORIO ===\n" + "\n\n".join(body_chunks)

    return {
        "report_id": report_id,
        "title": rep["title"] or "",
        "service_type": rep["service_type"] or "",
        "digest_text": digest_text[:max_chars],
    }


def build_entity_evidence_pack(
    conn: sqlite3.Connection,
    report_id: int,
    cnpj: str,
    max_chars: int = 2600,
) -> Dict[str, Any]:
    """
    Builds a self-contained Evidence Pack (~500 tokens) for a single (report_id, cnpj) pair,
    combining report metadata, heading, preceding paragraph, prose hits, and matching table rows.
    """
    clean_digits = "".join(ch for ch in (cnpj or "") if ch.isdigit())
    fmt_cnpj = format_cnpj(clean_digits)

    rep = conn.execute(
        "SELECT id, title, service_type, audited_unit, uf, published_date FROM reports WHERE id = ?",
        (report_id,),
    ).fetchone()
    ent_rows = conn.execute(
        """
        SELECT page_number, section_type, entity_name, canonical_name, entity_role,
               infraction_category, context_snippet, source_origin
        FROM report_entities
        WHERE report_id = ? AND normalized_value = ?
        ORDER BY page_number ASC
        """,
        (report_id, clean_digits),
    ).fetchall()

    known_name = next((r["entity_name"] for r in ent_rows if r["entity_name"]), None)
    pages = conn.execute(
        """
        SELECT page_number, section_type, is_toc_page, page_text
        FROM report_pages
        WHERE report_id = ?
        ORDER BY page_number ASC
        """,
        (report_id,),
    ).fetchall()
    page_by_num = {p["page_number"]: p for p in pages}

    tables = conn.execute(
        """
        SELECT page_number, caption, markdown_table
        FROM report_tables
        WHERE report_id = ?
        ORDER BY page_number ASC, table_index ASC
        """,
        (report_id,),
    ).fetchall()

    search_terms = [t for t in (fmt_cnpj, clean_digits) if t]
    # Dotted slash/dash tolerance for raw page text
    re_digits_loose = (
        re.compile(
            rf"{clean_digits[:2]}\.?{clean_digits[2:5]}\.?{clean_digits[5:8]}[./]?{clean_digits[8:12]}-?{clean_digits[12:]}"
        )
        if len(clean_digits) == 14
        else None
    )

    snippets: List[str] = []
    raw_sources: List[str] = []

    # 1. Collect prose occurrences with heading + preceding paragraph
    for p in pages:
        if p["is_toc_page"]:
            continue
        p_text = p["page_text"] or ""
        m = re_digits_loose.search(p_text) if re_digits_loose else None
        if not m and fmt_cnpj in p_text:
            pos = p_text.find(fmt_cnpj)
        elif m:
            pos = m.start()
        else:
            continue

        heading = _nearest_heading_before(p_text, pos)
        if not heading and (p["page_number"] - 1) in page_by_num and pos < 350:
            prev_txt = page_by_num[p["page_number"] - 1]["page_text"] or ""
            heading = _nearest_heading_before(prev_txt, len(prev_txt))
        prev_para = _preceding_paragraph(p_text, pos)
        if not prev_para and (p["page_number"] - 1) in page_by_num and pos < 350:
            prev_txt = page_by_num[p["page_number"] - 1]["page_text"] or ""
            prev_para = _preceding_paragraph(prev_txt, len(prev_txt))

        win_start = max(0, pos - 420)
        win_end = min(len(p_text), pos + 450)
        raw_win = _RE_WS.sub(" ", p_text[win_start:win_end]).strip()
        raw_sources.append(raw_win)

        parts = [f"[PAG {p['page_number']} | {p['section_type']}]"]
        if heading:
            parts.append(f"TITULO_ACHADO: {heading}")
        if prev_para and prev_para not in raw_win:
            parts.append(f"PARAGRAFO_ANTERIOR: {prev_para}")
            raw_sources.append(prev_para)
        parts.append(f"TRECHO_PROSA: {raw_win}")
        snippets.append("\n".join(parts))
        if len(snippets) >= 3:
            break

    # 2. Collect structured table hits (bringing preceding narrative line too)
    for t in tables:
        md = t["markdown_table"] or ""
        if not (
            (fmt_cnpj and fmt_cnpj in md)
            or (clean_digits and clean_digits in md)
            or (re_digits_loose and re_digits_loose.search(md))
        ):
            continue
        lines = md.splitlines()
        header_lines = lines[:3] if len(lines) >= 3 else lines
        matching_rows = [
            ln
            for ln in lines[2:]
            if (fmt_cnpj in ln) or (clean_digits in ln) or (re_digits_loose and re_digits_loose.search(ln))
        ][:4]
        tab_block = f"[TABELA PAG {t['page_number']} | {t['caption'] or ''}]\n" + "\n".join(header_lines + matching_rows)
        # If table had no prose snippet on same page, inject preceding prose context from that page
        p_info = page_by_num.get(t["page_number"])
        if p_info and p_info["page_text"]:
            page_intro = _RE_WS.sub(" ", p_info["page_text"]).strip()[:450]
            tab_block = f"NARRATIVA_PAG_{t['page_number']}: {page_intro}\n{tab_block}"
            raw_sources.append(page_intro)
        raw_sources.append("\n".join(matching_rows))
        snippets.append(tab_block)
        if len(snippets) >= 4:
            break

    # 3. Fallback if only stored context_snippets exist (e.g. partial DB)
    if not snippets and ent_rows:
        for er in ent_rows[:3]:
            cs = er["context_snippet"] or ""
            if cs:
                snippets.append(f"[PAG {er['page_number']} | {er['section_type']}]\n{cs}")
                raw_sources.append(cs)

    meta_header = (
        f"CNPJ_ALVO: {fmt_cnpj} ({clean_digits}) | NOME_EXTRAIDO: {known_name or 'N/D'}\n"
        f"RELATORIO #{report_id}: {rep['title'] if rep else ''}\n"
        f"TIPO: {rep['service_type'] if rep else 'N/D'} | UNIDADE: {rep['audited_unit'] if rep else 'N/D'} | UF: {rep['uf'] if rep else 'N/D'} | DATA: {rep['published_date'] if rep else 'N/D'}"
    )
    pack_text = (meta_header + "\n\n" + "\n\n---\n".join(snippets))[:max_chars]

    return {
        "report_id": report_id,
        "cnpj": clean_digits,
        "formatted_cnpj": fmt_cnpj,
        "entity_name": known_name,
        "hit_count": len(snippets),
        "evidence_pack_text": pack_text,
        "source_text": "\n".join(raw_sources + [pack_text]),
    }
