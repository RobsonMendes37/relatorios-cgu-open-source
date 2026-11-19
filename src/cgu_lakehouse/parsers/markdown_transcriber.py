"""Forensic Markdown Transcriber: transforms raw CGU PDF pages and tables into structured, publication-grade Markdown."""

import re
from collections import Counter
from typing import List, Dict, Any, Set

RE_STANDALONE_PAGE_NUM = re.compile(
    r"^\s*(?:P[áa]gina\s+|Fl\.\s*)?\d{1,4}(?:\s*(?:/|de)\s*\d{1,4})?\s*$",
    re.IGNORECASE,
)

RE_SUBHEADING = re.compile(
    r"^\s*(?:"
    r"(?:\d{1,2}\.\d{1,2}(?:\.\d{1,2})?\.?\s+[A-ZÀ-Ÿ].{3,110})|"
    r"(?:(?:Constata[çc][aã]o|Achado|Recomenda[çc][aã]o|Subitem|Item)\s*(?:n[º°o.]?)?\s*\d+[\s.:–—-].{3,110})"
    r")$"
)

RE_BULLET_LINE = re.compile(
    r"^\s*(?:[•▪▸◦\-–*]|\(?[a-z]\)|\b[ivx]+\))\s+",
    re.IGNORECASE,
)


def detect_repeated_boilerplate_lines(parsed_pages: List[Dict[str, Any]]) -> Set[str]:
    """
    Identifies repetitive header/footer lines appearing at the top/bottom of >= 35% of pages.
    """
    if len(parsed_pages) < 4:
        return set()

    edge_counter: Counter = Counter()
    for p in parsed_pages:
        lines = [ln.strip() for ln in (p.get("page_text") or "").splitlines() if ln.strip()]
        if not lines:
            continue
        edge_lines = set(lines[:3] + lines[-3:])
        for ln in edge_lines:
            # Normalize digits so 'Página 2' and 'Página 3' match
            norm = re.sub(r"\d+", "#", ln)
            if len(norm) >= 5:
                edge_counter[norm] += 1

    threshold = max(3, int(len(parsed_pages) * 0.35))
    return {norm for norm, cnt in edge_counter.items() if cnt >= threshold}


def clean_page_text_to_markdown(
    page_text: str,
    repeated_patterns: Set[str],
    page_tables: List[Dict[str, Any]],
) -> str:
    """
    Converts a single page's raw text and extracted tables into clean, human-readable Markdown:
    - Removes standalone page numbers and repeated header/footer boilerplate
    - De-hyphenates broken words across line wraps
    - Unwraps mid-sentence line breaks into cohesive paragraphs
    - Appends extracted tables as GitHub-Flavored Markdown (GFM)
    """
    if not page_text and not page_tables:
        return ""

    # 1. De-hyphenate words split across lines
    text = re.sub(r"([a-zà-ÿ])-\s*\r?\n\s*([a-zà-ÿ])", r"\1\2", page_text or "")

    raw_lines = text.splitlines()
    cleaned_lines: List[str] = []

    for ln in raw_lines:
        s = ln.strip()
        if not s:
            cleaned_lines.append("")
            continue
        if RE_STANDALONE_PAGE_NUM.match(s):
            continue
        norm = re.sub(r"\d+", "#", s)
        if norm in repeated_patterns:
            continue
        cleaned_lines.append(s)

    # 2. Reconstruct paragraphs and subheadings
    blocks: List[str] = []
    cur_para: List[str] = []

    def flush_para() -> None:
        if cur_para:
            blocks.append(" ".join(cur_para))
            cur_para.clear()

    for ln in cleaned_lines:
        if not ln:
            flush_para()
            continue

        if RE_SUBHEADING.match(ln):
            flush_para()
            blocks.append(f"### {ln}")
            continue

        if RE_BULLET_LINE.match(ln):
            flush_para()
            blocks.append(f"- {RE_BULLET_LINE.sub('', ln).strip()}")
            continue

        # Check if previous line in cur_para ended a sentence
        if cur_para:
            prev = cur_para[-1]
            if prev.endswith((".", ":", ";", "!", "?")) and ln[0].isupper():
                flush_para()
                cur_para.append(ln)
            else:
                cur_para.append(ln)
        else:
            cur_para.append(ln)

    flush_para()

    # 3. Append structured GFM tables extracted on this page
    for tab in page_tables:
        md_tab = tab.get("markdown_table")
        if md_tab:
            blocks.append(md_tab)

    return "\n\n".join(blocks).strip()


def build_full_report_markdown(
    report_meta: Dict[str, Any],
    sections: List[Dict[str, Any]],
    entities: List[Dict[str, Any]],
) -> str:
    """
    Builds the complete publication-grade Markdown document for an entire CGU report.
    """
    rep_id = report_meta.get("id")
    ext_num = report_meta.get("external_number") or rep_id
    title = report_meta.get("title") or f"Relatório CGU #{rep_id}"
    unit = report_meta.get("audited_unit") or "Não Informada"
    uf = report_meta.get("uf") or "BR"
    pub_date = report_meta.get("published_date") or "-"
    page_count = report_meta.get("page_count") or 0
    summary = (report_meta.get("executive_summary") or "").strip()

    md_parts: List[str] = [
        f"# {title}",
        "",
        f"- **ID e-Aud:** `{rep_id}` (Relatório nº `{ext_num}`)",
        f"- **Unidade Auditada:** {unit} ({uf})",
        f"- **Data de Publicação:** {pub_date} | **Páginas:** {page_count}",
        "",
    ]

    if summary:
        md_parts.extend([
            "## Sumário Executivo (e-Aud)",
            "",
            f"> {summary}",
            "",
        ])

    # Build forensic entity summary table if companies/contracts were identified
    companies = [
        e for e in entities
        if e["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE", "RAZAO_SOCIAL")
    ]
    if companies:
        md_parts.extend([
            "## Entidades e Tipologias Forenses Identificadas",
            "",
            "| Tipo | Identificador / CNPJ | Razão Social / Entidade | Papel | Tipologia de Fraude | Valor R$ | Pág. |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        for c in companies[:40]:
            ident = c["raw_value"] if c["entity_type"].startswith("CNPJ") else (c.get("cnpj_root") or "-")
            ename = (c.get("entity_name") or c.get("raw_value") or "-").replace("|", "/")
            role = c.get("entity_role") or "-"
            cat = c.get("infraction_category") or "-"
            val = f"R$ {c['monetary_amount_brl']:,.2f}" if (c.get("monetary_amount_brl") or 0) > 0 else "-"
            pnum = c.get("page_number") or "-"
            md_parts.append(f"| `{c['entity_type']}` | `{ident}` | {ename} | `{role}` | `{cat}` | {val} | {pnum} |")
        md_parts.append("")

    # Append each section's clean markdown
    for sec in sections:
        sec_title = sec.get("section_title") or sec.get("section_type", "SEÇÃO")
        p_start = sec.get("page_start", 1)
        p_end = sec.get("page_end", p_start)
        clean_md = (sec.get("clean_markdown") or sec.get("content_text") or "").strip()
        if not clean_md:
            continue
        md_parts.extend([
            f"## {sec_title} (Págs. {p_start}–{p_end})",
            "",
            clean_md,
            "",
        ])

    return "\n".join(md_parts).strip()
