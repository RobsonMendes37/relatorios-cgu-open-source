"""Section and Table of Contents (TOC) detection for CGU reports."""

import re
from typing import List, Dict, Any, Optional

# Regular expressions for section headers
RE_TOC_DOT_LEADER = re.compile(r"\.{3,}\s*\d+", re.MULTILINE)
# Standalone SUMÁRIO or ÍNDICE title line (must NOT match 'Índice de Ocupação' or 'Índice de Preços')
RE_TOC_TITLE = re.compile(
    r"^\s*(?:SUM[AÁ]RIO|[IÍ]NDICE(?:\s+GERAL|\s+SUM[AÁ]RIO)?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)

SECTION_PATTERNS = [
    ("RESULTADOS_EXAMES", re.compile(
        r"(?:(?:2|3|4|\b[IVXLCDM]+\b)[\s.-]*)?"
        r"(?:RESULTADOS?\s+DOS?\s+EXAMES?|ACHADOS?\s+DE\s+AUDITORIA|FATOS?\s+APURADOS?|CONSTATA[CÇ][OÕ]ES|EXAMES?\s+REALIZADOS?)",
        re.IGNORECASE
    )),
    ("MANIFESTACAO", re.compile(
        r"(?:MANIFESTA[CÇ][AÃ]O\s+(?:DA\s+UNIDADE|DO\s+GESTO|DOS\s+RESPONS[AÁ]VEIS)|"
        r"JUSTIFICATIVAS?\s+APRESENTADAS?|CONTRARRAZ[OÕ]ES|RESPOSTA\s+[AÀ]\s+NOTIFICA[CÇ][AÃ]O)",
        re.IGNORECASE
    )),
    ("CONCLUSAO", re.compile(
        r"(?:CONCLUS[AÃ]O|CONSIDERA[CÇ][OÕ]ES\s+FINAIS|RECOMENDA[CÇ][OÕ]ES|ENCAMINHAMENTO)",
        re.IGNORECASE
    )),
    ("ANEXOS", re.compile(
        r"(?:ANEXO|AP[EÊ]NDICE)\s+[A-Z0-9\b]",
        re.IGNORECASE
    )),
    ("INTRODUCAO", re.compile(
        r"(?:(?:1|\bI\b)[\s.-]*)?"
        r"(?:INTRODU[CÇ][AÃ]O|OBJETIVO|ESCOPO|METODOLOGIA|VIS[AÃ]O\s+GERAL|CARACTERIZA[CÇ][AÃ]O)",
        re.IGNORECASE
    )),
]


def detect_toc_page(text: str, page_num: int, doc_toc: Optional[List[Any]] = None) -> bool:
    """
    Detects if a given page is a Sumário/Índice (Table of Contents) page.
    Uses:
    1. PyMuPDF native TOC (if available and points to this page)
    2. Standalone header keywords (SUMÁRIO, ÍNDICE) on early pages (page <= 6)
    3. Multiple dot leaders commonly found in indices ('...... 7')
    """
    if doc_toc:
        for item in doc_toc:
            if len(item) >= 3 and item[2] == page_num:
                title = str(item[1]).strip().upper()
                if title in ("SUMÁRIO", "SUMARIO", "ÍNDICE", "INDICE"):
                    return True

    text_clean = text.strip()

    # Check dot leaders first
    dot_matches = RE_TOC_DOT_LEADER.findall(text_clean)
    if len(dot_matches) >= 2 and page_num <= 8:
        return True

    # Standalone title on early pages
    if page_num <= 6 and RE_TOC_TITLE.search(text_clean):
        return True

    return False


def classify_page_section(
    text: str,
    page_num: int,
    total_pages: int,
    prev_section: str = "CAPA",
    is_toc: bool = False,
) -> str:
    """
    Classifies an individual page into one of the 7 standard CGU sections:
    'CAPA', 'SUMARIO', 'INTRODUCAO', 'RESULTADOS_EXAMES', 'MANIFESTACAO', 'CONCLUSAO', 'ANEXOS'
    """
    if is_toc:
        return "SUMARIO"

    if page_num == 1 and total_pages > 1:
        return "CAPA"

    # Check explicit section patterns
    for section_name, pattern in SECTION_PATTERNS:
        match = pattern.search(text)
        if match:
            # Avoid picking up TOC references on pages that have dot leaders right after
            if not RE_TOC_DOT_LEADER.search(text[match.start(): min(len(text), match.end() + 60)]):
                return section_name

    # Check if page is close to the end
    if page_num >= total_pages - 1 and prev_section in ("RESULTADOS_EXAMES", "CONCLUSAO"):
        for pattern in [r"\bCONCLUS[AÃ]O\b", r"\bRECOMENDA[CÇ][OÕ]ES\b"]:
            if re.search(pattern, text, re.IGNORECASE):
                return "CONCLUSAO"

    return prev_section if prev_section not in ("CAPA", "SUMARIO") else "INTRODUCAO"


def segment_report_sections(pages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Groups contiguous pages sharing the same section_type into continuous report sections.
    """
    if not pages:
        return []

    sections: List[Dict[str, Any]] = []
    current_sec = None

    for p in pages:
        p_num = p["page_number"]
        sec_type = p["section_type"]
        p_text = p.get("page_text", "")

        if current_sec is None or current_sec["section_type"] != sec_type:
            if current_sec is not None:
                sections.append(current_sec)
            current_sec = {
                "section_order": len(sections) + 1,
                "section_type": sec_type,
                "section_title": sec_type.replace("_", " ").title(),
                "page_start": p_num,
                "page_end": p_num,
                "content_text": p_text,
                "token_estimate": len(p_text.split()),
            }
        else:
            current_sec["page_end"] = p_num
            current_sec["content_text"] += "\n\n" + p_text
            current_sec["token_estimate"] += len(p_text.split())

    if current_sec is not None:
        sections.append(current_sec)

    return sections
