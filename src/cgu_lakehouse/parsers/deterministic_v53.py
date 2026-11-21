"""Deterministic v5.3 Forensic Classifier (zero-LLM, report-level precision + recall upgrades).

Builds directly on parsed pages, tables, and v5.2 raw entity candidates to fix three
empirically verified v5.2 failure modes without re-parsing PDFs or calling any LLM:
1. Benign quote-reference & technical-certificate-issuer filtering (with anti-collusion guard).
2. Pre-CNPJ name binding guard, neighbor-bleed elimination, and explicit ORGAO_PUBLICO isolation.
3. Intra-report deterministic co-reference by validated acronym/short name plus heading+role attribution.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from .entity_resolver import (
    ROLE_PRIORITY,
    RE_DIRECT_NAME_BEFORE_CNPJ,
    RE_TRAILING_CNPJ_CUE,
    RE_VENDOR_BEFORE_CNPJ,
    _BARE_SUFFIX_TOKENS,
    extract_local_pre_cnpj_text,
)
from .validators import (
    RE_CNPJ_RAW,
    RE_COMPANY_BY_PREFIX,
    RE_COMPANY_BY_SUFFIX,
    RE_QUOTE_COLLUSION_GUARD,
    build_alias_patterns,
    canonicalize_company_name,
    classify_context_forensic,
    clean_company_raw_name,
    detect_benign_quote_or_certificate,
    detect_negation,
    is_noisy_entity_name,
    is_public_organ_name,
    parse_monetary_amount,
    validate_name_for_cnpj_context,
)

_RE_WS = re.compile(r"\s+")
_RE_HEADING_LINE = re.compile(
    r"^\s*(?:constata[çc][aã]o|achado|subitem|item|recomenda[çc][aã]o|\d{1,2}\.\d{1,2}(?:\.\d{1,2})?\.?)\b.{0,120}$",
    re.IGNORECASE | re.MULTILINE,
)
_RE_SENT_BOUND = re.compile(r"(?<=[.!?\n])\s+(?=[A-ZÀ-Ÿ0-9])")
_RE_CLAUSE_CONTRAST = re.compile(
    r"(?:;\s*|,?\s*\b(?:enquanto|ao\s+passo\s+que|j[áa]\s+(?:a|o|as|os)\s|por\s+sua\s+vez|em\s+contrapartida|diferentemente|embora)\b)",
    re.IGNORECASE,
)
_RE_CONTRAST_MARKER = re.compile(
    r"\b(?:enquanto|ao\s+passo\s+que|j[áa]\s+(?:a|o|as|os)\s|por\s+sua\s+vez|em\s+contrapartida|diferentemente|embora)\b",
    re.IGNORECASE,
)
_RE_DEFENSE_REJECTED = re.compile(
    r"(?:an[áa]lise\s+da\s+(?:cgu|equipe|auditoria)|manifesta[çc][aã]o\s+n[aã]o\s+elidiu|"
    r"n[aã]o\s+(?:foram\s+)?acolhid[ao]s?|mant[eé]m-se\s+o\s+apontamento|permanece\s+a\s+irregularidade|"
    r"ratifica-se\s+o\s+entendimento|exame\s+da\s+equipe|"
    r"^\s*\d+\.\d+(?:\.\d+)?\.?\s+(?:superfaturamento|sobrepre[çc]o|direcionamento|fraude|conluio|inexecu[çc][aã]o|constata[çc][aã]o|achado|irregularidade))",
    re.IGNORECASE | re.MULTILINE,
)
_RE_TABLE_IRREG_SIGNAL = re.compile(
    r"(?:\binapta\b|\bbaixada\b|s[oó]cios?\s+em\s+comum|sobrepre[çc]o|superfatur|dano|preju[ií]zo|glosa|"
    r"conluio|simulad[ao]s?|inexecu[çc][aã]o|direcionamento|sem\s+comprova[çc][aã]o|irregular|inid[oô]ne|"
    r"sem\s+lastro|pagamento\s+antecipado|ap[óo]crif|fachada|fantasma|empresa\s+beneficiad)",
    re.IGNORECASE,
)
_RE_TABLE_PRICE_RESEARCH = re.compile(
    r"(?:coleta\s+de\s+(?:tr[eê]s\s+)?or[çc]amentos|pesquisa\s+de\s+pre[çc]os|fontes?\s+de\s+(?:or[çc]amento|cota[çc][aã]o)|"
    r"fornecedores?\s+cotados|pre[çc]o\s+(?:de\s+refer[eê]ncia|m[eé]dio\s+de\s+mercado)|empresas?\s+consultadas)",
    re.IGNORECASE,
)
_RE_ENTITY_TARGET_ROLE = re.compile(
    r"(?:"
    r"empresa\s+contratada|foi\s+(?:a\s+)?contratada|veio\s+a\s+ser\s+a\s+contratada|vencedora\s+do\s+certame|"
    r"empresa\s+vencedora|adjudicad[ao]|favorecid[ao]|benefici[áa]ri[ao]|beneficiad[ao]|"
    r"signat[áa]ri[ao]\s+do\s+contrato|firmou\s+(?:o\s+)?contrato|"
    r"contrato(?:s)?\s+(?:emergencial\s+)?(?:n[º°o.]?\s*)?[\w./-]*\s*(?:firmado|celebrado|mantido)\s+com|"
    r"contrata[çc][aã]o\s+(?:direta\s+)?(?:da\s+empresa|com\s+a)|"
    r"pagamentos?\s+(?:realizados?|efetuados?)?\s*(?:[àa]|em\s+favor\s+d[ao]|para\s+a)|"
    r"valor\s+pago\s+pel[ao]\s+empresa|respons[áa]vel\s+pel[ao]|"
    r"processo\s+administrativo\s+de\s+responsabiliza[çc][aã]o|"
    r"em\s+desfavor\s+d[ao]|instaurar\s+(?:processo|tce|par)|"
    r"praticad[ao]s?\s+pel[ao]\s+empresa|"
    r"inapta|baixada|situa[çc][aã]o\s+irregular|"
    r"ofensa\s+[àa]s?\s+.*(?:impessoalidade|moralidade)|viola[çc][aã]o\s+a(?:o|os)\s+princ[ií]pios?"
    r")",
    re.IGNORECASE,
)
_RE_PUBLIC_URL_OR_CODE = re.compile(r"(?:pncp\.gov\.br/app/editais/|tedtransf\.|siafi|transferegov)", re.IGNORECASE)
_RE_LEADING_LIST_NUM = re.compile(r"^\s*(?:\d{1,2}\s*[-–—.]\s*|\d+(?:\.\d+)+\.?\s*)")


def _format_cnpj(digits: str) -> str:
    d = "".join(ch for ch in (digits or "") if ch.isdigit())
    if len(d) != 14:
        return digits
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"


def _nearest_heading_before(text: str, pos: int) -> str:
    matches = list(_RE_HEADING_LINE.finditer(text[:pos]))
    if not matches:
        return ""
    return _RE_WS.sub(" ", matches[-1].group(0)).strip()


def _preceding_paragraph(text: str, pos: int, max_len: int = 450) -> str:
    prefix = text[:pos]
    blocks = [b.strip() for b in re.split(r"\n\s*\n", prefix) if b.strip()]
    if len(blocks) >= 2:
        prev = _RE_WS.sub(" ", blocks[-2]).strip()
        return prev[-max_len:] if len(prev) > max_len else prev
    # PyMuPDF PDF extraction often uses single newlines between paragraphs: fall back to preceding window
    sent_start = 0
    for m in _RE_SENT_BOUND.finditer(text, 0, pos):
        sent_start = m.end()
    if sent_start > 20:
        prev_chunk = _RE_WS.sub(" ", text[max(0, sent_start - max_len) : sent_start]).strip()
        if len(prev_chunk) >= 25:
            return prev_chunk
    return ""


def _isolate_sentence_and_clause(text: str, match_start: int, match_end: int) -> Tuple[str, str, str, int]:
    """
    Returns (sentence, isolated_clause, clause_with_list_preamble, cnpjs_in_sentence).
    Prevents clauses after contrast conjunctions ('enquanto', 'já a', etc.) or neighboring
    list items from contaminating the current CNPJ's classification.
    """
    sent_start = 0
    for m in _RE_SENT_BOUND.finditer(text, 0, match_start):
        sent_start = m.end()
    m_end = _RE_SENT_BOUND.search(text, match_end)
    sent_end = m_end.start() if m_end else min(len(text), match_end + 450)
    sent_start = max(sent_start, match_start - 450)
    sent_end = min(sent_end, match_end + 450)

    sentence = _RE_WS.sub(" ", text[sent_start:sent_end]).strip()
    rel_start = max(0, len(_RE_WS.sub(" ", text[sent_start:match_start]).strip()))
    cnpjs_in_sent = len(RE_CNPJ_RAW.findall(sentence))
    if cnpjs_in_sent <= 1:
        return sentence, sentence, sentence, cnpjs_in_sent

    # Split sentence into fine clauses around semicolon / contrast conjunctions
    bounds = [0] + [m.start() for m in _RE_CLAUSE_CONTRAST.finditer(sentence)] + [len(sentence)]
    chosen_clause = sentence
    preamble = ""
    has_contrast_sep = False
    for i in range(len(bounds) - 1):
        c_start, c_end = bounds[i], bounds[i + 1]
        if c_start <= rel_start <= c_end:
            chosen_clause = sentence[c_start:c_end].lstrip(" ;,").strip()
            if i > 0:
                prev_sep_slice = sentence[max(0, c_start - 2) : min(len(sentence), c_start + 25)]
                has_contrast_sep = bool(_RE_CONTRAST_MARKER.search(prev_sep_slice))
                if not has_contrast_sep and ":" in sentence[:c_start]:
                    preamble = sentence.split(":", 1)[0].strip()
            break

    clause_with_preamble = f"{preamble}: {chosen_clause}" if preamble else chosen_clause
    return sentence, chosen_clause, clause_with_preamble, cnpjs_in_sent


def _extract_candidate_name_from_pre(pre_clause: str) -> Optional[str]:
    """Extracts a clean private company name directly from the immediate pre-CNPJ clause."""
    if not pre_clause:
        return None
    m_v = RE_VENDOR_BEFORE_CNPJ.search(pre_clause + " CNPJ")
    if m_v:
        cleaned = clean_company_raw_name(m_v.group(1))
        if cleaned and not RE_CNPJ_RAW.search(cleaned) and not is_public_organ_name(cleaned) and not is_noisy_entity_name(cleaned):
            return cleaned

    cue_stripped = pre_clause
    for _ in range(3):
        nxt = RE_TRAILING_CNPJ_CUE.sub("", cue_stripped)
        if nxt == cue_stripped:
            break
        cue_stripped = nxt
    cue_stripped = cue_stripped.strip()
    if not cue_stripped:
        return None

    m_direct = RE_DIRECT_NAME_BEFORE_CNPJ.search(cue_stripped)
    if m_direct:
        cleaned = clean_company_raw_name(m_direct.group(1))
        canon = canonicalize_company_name(cleaned) if cleaned else ""
        if (
            cleaned
            and len(cleaned) >= 4
            and canon not in _BARE_SUFFIX_TOKENS
            and re.search(r"[A-ZÀ-ÖØ-Þ]{2,}", cleaned)
            and not RE_CNPJ_RAW.search(cleaned)
            and not is_public_organ_name(cleaned)
            and not is_noisy_entity_name(cleaned)
        ):
            return cleaned

    for pat in (RE_COMPANY_BY_SUFFIX, RE_COMPANY_BY_PREFIX):
        matches_lc = list(pat.finditer(pre_clause))
        if matches_lc:
            cand_clean = clean_company_raw_name(matches_lc[-1].group(0))
            if cand_clean and not RE_CNPJ_RAW.search(cand_clean):
                return cand_clean
    return None


def _strip_organ_prefix_clause(pre_clause: str) -> str:
    """Narrows a clause like 'entre o Município X e a Empresa Y' to 'Empresa Y' when checking private vs organ."""
    # If another entity precedes 'e a / e o / com a / com o' right before CNPJ, isolate the final participant
    parts = re.split(r"\b(?:entre\s+[oa]|e\s+[oa]|com\s+[oa])\s+", pre_clause, flags=re.IGNORECASE)
    tail = parts[-1].strip() if parts else pre_clause
    return tail or pre_clause


def _is_public_organ_hit(pre_clause: str, after_45: str, table_row_cells: Optional[List[str]] = None) -> bool:
    """Checks if the CNPJ occurrence specifically identifies a public organ rather than a private supplier."""
    if pre_clause:
        # Clean trailing '(CNPJ:' markers
        cleaned_pre = RE_TRAILING_CNPJ_CUE.sub("", pre_clause).strip(" ,;:–—-(")
        tail = _strip_organ_prefix_clause(cleaned_pre)
        if tail and is_public_organ_name(tail) and not RE_COMPANY_BY_SUFFIX.search(tail):
            return True
    if after_45:
        if (_RE_PUBLIC_URL_OR_CODE.search(pre_clause or "") or not _extract_candidate_name_from_pre(pre_clause)) and is_public_organ_name(after_45):
            if not RE_COMPANY_BY_SUFFIX.search(after_45):
                return True
    if table_row_cells:
        # Check non-CNPJ cells when no private suffix is present in the row
        row_joined = " ".join(c for c in table_row_cells if c)
        if is_public_organ_name(row_joined) and not RE_COMPANY_BY_SUFFIX.search(row_joined):
            return True
    return False


def _evaluate_table_hit(hit: Dict[str, Any], benign_role: Optional[str], negated: bool) -> Tuple[str, str, str, str]:
    """Classifies a CNPJ table-row hit into (role, category, trail, rule_tag)."""
    if negated:
        return ("AFASTADO_NEGACAO", "OUTRAS_IRREGULARIDADES", "TRILHA_GERAL_IRREGULARIDADES", "TABLE_NEGATED")
    if benign_role:
        return (benign_role, "OUTRAS_IRREGULARIDADES", "TRILHA_GERAL_IRREGULARIDADES", f"TABLE_{benign_role}")

    row_txt = hit["clause"]
    caption_txt = hit.get("caption", "") or ""
    meta_txt = f"{caption_txt} {hit.get('page_intro', '')}"
    row_has_col = bool(_RE_TABLE_IRREG_SIGNAL.search(row_txt))
    cap_has_col = bool(_RE_TABLE_IRREG_SIGNAL.search(caption_txt))

    # Avoid marking pure market-price research tables as findings unless collusion/irregularity is explicit in the row
    if _RE_TABLE_PRICE_RESEARCH.search(meta_txt) and not RE_QUOTE_COLLUSION_GUARD.search(row_txt) and not row_has_col:
        return ("FORNECEDOR_COTACAO_REFERENCIA", "OUTRAS_IRREGULARIDADES", "TRILHA_GERAL_IRREGULARIDADES", "TABLE_PRICE_RESEARCH")

    role, cat, trail, _ = classify_context_forensic(row_txt, hit["sec_effective"])
    if role == "ALVO_ACHADO":
        return ("ALVO_ACHADO", cat, trail, "STRONG_LOCAL_TABLE")

    # Never propagate generic page narrative onto every inventory row: require signal in the row or explicit table caption
    if row_has_col or (cap_has_col and not _RE_TABLE_PRICE_RESEARCH.search(caption_txt)):
        role_m, cat_m, trail_m, neg_m = classify_context_forensic(f"{caption_txt}\n{row_txt}", hit["sec_effective"])
        if not neg_m and role_m == "ALVO_ACHADO":
            return ("ALVO_ACHADO", cat_m, trail_m, "STRONG_TABLE_COLLUSION")
    return (role, cat, trail, "TABLE_CONTEXT")


def _evaluate_prose_hit(hit: Dict[str, Any], benign_role: Optional[str], negated: bool) -> Tuple[str, str, str, str]:
    """Classifies a prose or alias co-reference hit into (role, category, trail, rule_tag)."""
    if negated:
        return ("AFASTADO_NEGACAO", "OUTRAS_IRREGULARIDADES", "TRILHA_GERAL_IRREGULARIDADES", "PROSE_NEGATED")
    if benign_role:
        return (benign_role, "OUTRAS_IRREGULARIDADES", "TRILHA_GERAL_IRREGULARIDADES", f"PROSE_{benign_role}")

    sec_eff = hit["sec_effective"]
    clause = hit["clause"]
    sent = hit.get("sent") or clause
    eval_text = clause if hit.get("cnpjs_in_sent", 1) > 1 else sent
    role, cat, trail, _ = classify_context_forensic(eval_text, sec_eff)
    if role == "ALVO_ACHADO":
        tag = "COREF_STRONG_LOCAL" if hit.get("is_alias") else "STRONG_LOCAL"
        return ("ALVO_ACHADO", cat, trail, tag)

    # Pillar 3 / Heading + Explicit Entity Target Role:
    # Only promote if the local clause explicitly assigns target/contractor/responsible role to THIS entity
    # AND the nearest finding heading or preceding paragraph confirms a finding typology (unnegated).
    if sec_eff in ("RESULTADOS_EXAMES", "CONCLUSAO", "INTRODUCAO") and _RE_ENTITY_TARGET_ROLE.search(clause):
        ctx_block = f"{hit.get('heading', '')}\n{hit.get('prev_para', '')}".strip()
        if ctx_block:
            h_role, h_cat, h_trail, h_neg = classify_context_forensic(ctx_block, "RESULTADOS_EXAMES")
            if h_role == "ALVO_ACHADO" and not h_neg and not detect_benign_quote_or_certificate(ctx_block):
                tag = "COREF_HEADING_PLUS_ROLE" if hit.get("is_alias") else "HEADING_PLUS_ROLE"
                return ("ALVO_ACHADO", h_cat, h_trail, tag)

    if sec_eff == "MANIFESTACAO":
        return ("CITADO_EM_DEFESA", "OUTRAS_IRREGULARIDADES", "TRILHA_GERAL_IRREGULARIDADES", "MANIFESTACAO")
    return ("CONTEXTO_GERAL", "OUTRAS_IRREGULARIDADES", "TRILHA_GERAL_IRREGULARIDADES", "CONTEXTO_GERAL")


def _extract_table_name_candidate(row_cells: List[str], cnpj_digits: str, re_digits_loose: re.Pattern[str]) -> Optional[str]:
    """Extracts clean vendor name from the table cell before CNPJ or adjacent non-numeric cell."""
    for idx, cell in enumerate(row_cells):
        m = re_digits_loose.search(cell)
        if not m:
            continue
        same = _extract_candidate_name_from_pre(extract_local_pre_cnpj_text(cell, m.start(), window=120))
        if same:
            return same
        for adj_idx in (idx - 1, idx + 1, 0):
            if 0 <= adj_idx < len(row_cells) and adj_idx != idx:
                cand = _RE_LEADING_LIST_NUM.sub("", row_cells[adj_idx]).strip(" –—-.,;:")
                cand = _RE_WS.sub(" ", cand).strip()
                if (
                    len(cand) >= 4
                    and not RE_CNPJ_RAW.search(cand)
                    and not re.match(r"^[\d.,/\-\sR$%]+$", cand)
                    and not is_public_organ_name(cand)
                    and not is_noisy_entity_name(cand)
                    and not re.match(r"^(?:Sim|Não|Total|Subtotal|Item|Contrato|Contratad[ao]|N[ãa]o\s+contratad[ao])$", cand, re.IGNORECASE)
                ):
                    cleaned = clean_company_raw_name(cand)
                    return cleaned if cleaned else cand
    return None


def classify_report_entities_v53(conn: sqlite3.Connection, report_id: int) -> List[Dict[str, Any]]:
    """
    Executes report-level deterministic v5.3 classification for every distinct CNPJ
    extracted in `report_entities` for `report_id`, preserving v5.2 baseline fields.
    """
    ent_aggs = conn.execute(
        """
        SELECT
            normalized_value AS cnpj,
            MAX(cnpj_root) AS cnpj_root,
            MAX(entity_name) AS v52_entity_name,
            MAX(monetary_amount_brl) AS v52_damage_brl,
            CASE
                WHEN MAX(CASE WHEN entity_role = 'ALVO_ACHADO' AND is_negated = 0 THEN 1 ELSE 0 END) = 1 THEN 'ALVO_ACHADO'
                WHEN MAX(CASE WHEN entity_role = 'CITADO_EM_DEFESA' THEN 1 ELSE 0 END) = 1 THEN 'CITADO_EM_DEFESA'
                WHEN MAX(CASE WHEN entity_role = 'AFASTADO_NEGACAO' THEN 1 ELSE 0 END) = 1 THEN 'AFASTADO_NEGACAO'
                ELSE 'CONTEXTO_GERAL'
            END AS v52_role
        FROM report_entities
        WHERE report_id = ?
          AND entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE')
          AND length(normalized_value) = 14
        GROUP BY normalized_value
        ORDER BY normalized_value ASC
        """,
        (report_id,),
    ).fetchall()
    if not ent_aggs:
        return []

    pages = conn.execute(
        """
        SELECT page_number, section_type, is_toc_page, page_text
        FROM report_pages
        WHERE report_id = ?
        ORDER BY page_number ASC
        """,
        (report_id,),
    ).fetchall()
    page_by_num = {int(p["page_number"]): p for p in pages}

    tables = conn.execute(
        """
        SELECT page_number, caption, headers_json, rows_json, markdown_table
        FROM report_tables
        WHERE report_id = ?
        ORDER BY page_number ASC, table_index ASC
        """,
        (report_id,),
    ).fetchall()
    parsed_tables: List[Dict[str, Any]] = []
    for t in tables:
        try:
            rows = json.loads(t["rows_json"] or "[]")
        except json.JSONDecodeError:
            rows = []
        try:
            headers = json.loads(t["headers_json"] or "[]")
        except json.JSONDecodeError:
            headers = []
        parsed_tables.append({
            "page_number": int(t["page_number"]),
            "caption": t["caption"] or "",
            "headers": [str(h or "") for h in headers],
            "rows": rows,
            "markdown_table": t["markdown_table"] or "",
        })

    results: List[Dict[str, Any]] = []
    for agg in ent_aggs:
        cnpj = agg["cnpj"]
        cnpj_root = agg["cnpj_root"] or cnpj[:8]
        v52_name = agg["v52_entity_name"]
        v52_role = agg["v52_role"]
        v52_damage = float(agg["v52_damage_brl"] or 0.0)
        fmt_cnpj = _format_cnpj(cnpj)

        re_loose = re.compile(
            rf"{cnpj[:2]}\.?{cnpj[2:5]}\.?{cnpj[5:8]}[./]?{cnpj[8:12]}-?{cnpj[12:]}"
        )

        explicit_hits: List[Dict[str, Any]] = []
        explicit_positions_by_page: Dict[int, List[int]] = {}
        before_contexts: List[str] = []
        organ_votes = 0
        private_name_votes: List[str] = []

        # Step 1A: Collect explicit page-prose occurrences
        for p in pages:
            pnum = int(p["page_number"])
            sec_raw = (p["section_type"] or "RESULTADOS_EXAMES").upper()
            if p["is_toc_page"] or sec_raw == "SUMARIO":
                continue
            p_text = p["page_text"] or ""
            for m in re_loose.finditer(p_text):
                explicit_positions_by_page.setdefault(pnum, []).append(m.start())
                pre_clause = extract_local_pre_cnpj_text(p_text, m.start(), window=140)
                before_contexts.append(pre_clause)
                after_45 = _RE_WS.sub(" ", p_text[m.end() : min(len(p_text), m.end() + 60)]).strip()
                if _is_public_organ_hit(pre_clause, after_45):
                    organ_votes += 1
                else:
                    cand_name = _extract_candidate_name_from_pre(pre_clause)
                    if cand_name:
                        private_name_votes.append(cand_name)

                win_260 = _RE_WS.sub(
                    " ", p_text[max(0, m.start() - 200) : min(len(p_text), m.end() + 200)]
                ).strip()
                sent, clause, clause_preamble, cnpjs_cnt = _isolate_sentence_and_clause(p_text, m.start(), m.end())
                heading = _nearest_heading_before(p_text, m.start())
                if not heading and (pnum - 1) in page_by_num and m.start() < 350:
                    prev_txt = page_by_num[pnum - 1]["page_text"] or ""
                    heading = _nearest_heading_before(prev_txt, len(prev_txt))
                prev_para = _preceding_paragraph(p_text, m.start())
                if not prev_para and (pnum - 1) in page_by_num and m.start() < 350:
                    prev_txt = page_by_num[pnum - 1]["page_text"] or ""
                    prev_para = _preceding_paragraph(prev_txt, len(prev_txt))

                sec_eff = "RESULTADOS_EXAMES" if (sec_raw == "MANIFESTACAO" and (_RE_DEFENSE_REJECTED.search(heading) or _RE_DEFENSE_REJECTED.search(p_text))) else sec_raw
                explicit_hits.append({
                    "kind": "prose",
                    "page_number": pnum,
                    "sec_raw": sec_raw,
                    "sec_effective": sec_eff,
                    "sent": sent,
                    "clause": clause,
                    "clause_preamble": clause_preamble,
                    "cnpjs_in_sent": cnpjs_cnt,
                    "win_260": win_260,
                    "heading": heading,
                    "prev_para": prev_para,
                    "is_alias": False,
                    "monetary_brl": parse_monetary_amount(clause) or 0.0,
                })

        # Step 1B: Collect explicit table occurrences
        for t in parsed_tables:
            md = t["markdown_table"]
            if not (fmt_cnpj in md or cnpj in md or re_loose.search(md)):
                continue
            pnum = t["page_number"]
            p_info = page_by_num.get(pnum)
            sec_raw = (p_info["section_type"] if p_info else "RESULTADOS_EXAMES").upper()
            p_txt = (p_info["page_text"] if p_info else "") or ""
            page_intro = _RE_WS.sub(" ", p_txt).strip()[:450]
            sec_eff = "RESULTADOS_EXAMES" if (sec_raw == "MANIFESTACAO" and _RE_DEFENSE_REJECTED.search(p_txt)) else sec_raw

            for row in t["rows"]:
                row_cells = [str(c or "").strip() for c in (row or [])]
                row_str = " | ".join(c for c in row_cells if c)
                m_row = re_loose.search(row_str)
                if not m_row:
                    continue
                pre_row = extract_local_pre_cnpj_text(row_str, m_row.start(), window=140)
                before_contexts.append(pre_row)
                after_row = row_str[m_row.end() : m_row.end() + 60]
                if _is_public_organ_hit(pre_row, after_row, row_cells):
                    organ_votes += 1
                else:
                    t_name = _extract_table_name_candidate(row_cells, cnpj, re_loose)
                    if t_name:
                        private_name_votes.append(t_name)

                row_val = 0.0
                for c in row_cells:
                    pv = parse_monetary_amount(c)
                    if pv and pv > row_val:
                        row_val = pv
                explicit_hits.append({
                    "kind": "table",
                    "page_number": pnum,
                    "sec_raw": sec_raw,
                    "sec_effective": sec_eff,
                    "clause": row_str,
                    "clause_preamble": f"{t['caption']} {row_str}".strip(),
                    "cnpjs_in_sent": len(RE_CNPJ_RAW.findall(row_str)),
                    "win_260": row_str[:260],
                    "caption": t["caption"],
                    "headers": t["headers"],
                    "page_intro": page_intro,
                    "is_alias": False,
                    "monetary_brl": row_val,
                })

        # Step 2: Pilar 2 — Pre-CNPJ Name Validation & Public Organ Guard
        max_damage = max([v52_damage] + [float(h.get("monetary_brl") or 0.0) for h in explicit_hits])
        name_valid_in_ctx = validate_name_for_cnpj_context(v52_name, before_contexts) if v52_name else False
        clean_v52 = None
        if v52_name and name_valid_in_ctx and not is_public_organ_name(v52_name) and not is_noisy_entity_name(v52_name):
            clean_v52 = v52_name

        repaired_name = clean_v52 or (private_name_votes[0] if private_name_votes else None)
        name_repaired = 1 if (v52_name or "") != (repaired_name or "") else 0

        # If all/majority explicit mentions directly attach to a public organ without a private contractor name
        if organ_votes > 0 and not private_name_votes and clean_v52 is None:
            first_page = explicit_hits[0]["page_number"] if explicit_hits else None
            first_snip = explicit_hits[0]["clause"][:250] if explicit_hits else None
            results.append({
                "report_id": report_id,
                "cnpj": cnpj,
                "cnpj_root": cnpj_root,
                "v52_entity_name": v52_name,
                "v53_entity_name": None,
                "v52_role": v52_role,
                "v53_role": "ORGAO_PUBLICO",
                "v53_infraction_category": "OUTRAS_IRREGULARIDADES",
                "v53_bracc_trail_group": "TRILHA_GERAL_IRREGULARIDADES",
                "v53_damage_brl": round(max_damage, 2),
                "v53_evidence_page": first_page,
                "v53_evidence_snippet": first_snip,
                "v53_coref_promoted": 0,
                "v53_name_repaired": 1 if v52_name else 0,
                "v53_rule_trace_json": json.dumps(["GATE_ORGAO_PUBLICO"]),
            })
            continue

        # Step 3: Pilar 3 — Intra-report Co-reference hits by validated acronym/short name
        # Scan both other pages and separate paragraphs on pages where the CNPJ appeared elsewhere
        alias_hits: List[Dict[str, Any]] = []
        alias_patterns = build_alias_patterns(repaired_name)
        if alias_patterns:
            for p in pages:
                pnum = int(p["page_number"])
                sec_raw = (p["section_type"] or "RESULTADOS_EXAMES").upper()
                if p["is_toc_page"] or sec_raw == "SUMARIO":
                    continue
                if sec_raw not in ("RESULTADOS_EXAMES", "CONCLUSAO", "INTRODUCAO", "MANIFESTACAO"):
                    continue
                p_text = p["page_text"] or ""
                explicit_pos_list = explicit_positions_by_page.get(pnum, [])
                hit_count_on_page = 0
                for pat in alias_patterns:
                    for m in pat.finditer(p_text):
                        if any(abs(m.start() - epos) <= 120 for epos in explicit_pos_list):
                            continue
                        if hit_count_on_page >= 4:
                            break
                        hit_count_on_page += 1
                        win_260 = _RE_WS.sub(
                            " ", p_text[max(0, m.start() - 200) : min(len(p_text), m.end() + 200)]
                        ).strip()
                        sent, clause, clause_preamble, cnpjs_cnt = _isolate_sentence_and_clause(p_text, m.start(), m.end())
                        heading = _nearest_heading_before(p_text, m.start())
                        if not heading and (pnum - 1) in page_by_num and m.start() < 350:
                            prev_txt = page_by_num[pnum - 1]["page_text"] or ""
                            heading = _nearest_heading_before(prev_txt, len(prev_txt))
                        prev_para = _preceding_paragraph(p_text, m.start())
                        if not prev_para and (pnum - 1) in page_by_num and m.start() < 350:
                            prev_txt = page_by_num[pnum - 1]["page_text"] or ""
                            prev_para = _preceding_paragraph(prev_txt, len(prev_txt))
                        sec_eff = "RESULTADOS_EXAMES" if (sec_raw == "MANIFESTACAO" and (_RE_DEFENSE_REJECTED.search(heading) or _RE_DEFENSE_REJECTED.search(p_text))) else sec_raw
                        alias_hits.append({
                            "kind": "prose",
                            "page_number": pnum,
                            "sec_raw": sec_raw,
                            "sec_effective": sec_eff,
                            "sent": sent,
                            "clause": clause,
                            "clause_preamble": clause_preamble,
                            "cnpjs_in_sent": cnpjs_cnt,
                            "win_260": win_260,
                            "heading": heading,
                            "prev_para": prev_para,
                            "is_alias": True,
                            "monetary_brl": parse_monetary_amount(clause) or 0.0,
                        })
                    if hit_count_on_page > 0:
                        break

        # Step 4: Evaluate explicit hits first, then alias hits
        eval_records: List[Dict[str, Any]] = []
        explicit_benign_only = bool(explicit_hits)
        explicit_has_collusion = False

        for hit in explicit_hits + alias_hits:
            clause = hit["clause"]
            clause_preamble = hit["clause_preamble"]
            sent = hit.get("sent") or clause
            negated = detect_negation(clause) or (hit.get("cnpjs_in_sent", 1) <= 1 and detect_negation(sent))
            benign_role = detect_benign_quote_or_certificate(clause)
            if benign_role is None and clause_preamble != clause:
                benign_role = detect_benign_quote_or_certificate(clause_preamble)

            if hit["kind"] == "table":
                role, cat, trail, rule_tag = _evaluate_table_hit(hit, benign_role, negated)
            else:
                role, cat, trail, rule_tag = _evaluate_prose_hit(hit, benign_role, negated)

            if not hit["is_alias"]:
                if RE_QUOTE_COLLUSION_GUARD.search(clause):
                    explicit_has_collusion = True
                if role not in ("FORNECEDOR_COTACAO_REFERENCIA", "EMITENTE_ATESTADO"):
                    explicit_benign_only = False

            eval_records.append({
                "role": role,
                "cat": cat,
                "trail": trail,
                "rule_tag": rule_tag,
                "hit": hit,
            })

        # Step 5: Consolidate entity role
        # Precision lock: if EVERY explicit mention is a benign quote / certificate issuer with no collusion marker,
        # keep it benign even if later prose mentions something about the bid/certificate.
        if explicit_benign_only and not explicit_has_collusion and eval_records:
            explicit_recs = [r for r in eval_records if not r["hit"]["is_alias"]]
            best_rec = explicit_recs[0]
            rule_trace = sorted({r["rule_tag"] for r in explicit_recs})
            results.append({
                "report_id": report_id,
                "cnpj": cnpj,
                "cnpj_root": cnpj_root,
                "v52_entity_name": v52_name,
                "v53_entity_name": repaired_name,
                "v52_role": v52_role,
                "v53_role": best_rec["role"],
                "v53_infraction_category": best_rec["cat"],
                "v53_bracc_trail_group": best_rec["trail"],
                "v53_damage_brl": round(max_damage, 2),
                "v53_evidence_page": best_rec["hit"]["page_number"],
                "v53_evidence_snippet": best_rec["hit"]["clause"][:250],
                "v53_coref_promoted": 0,
                "v53_name_repaired": name_repaired,
                "v53_rule_trace_json": json.dumps(rule_trace),
            })
            continue

        if not eval_records:
            results.append({
                "report_id": report_id,
                "cnpj": cnpj,
                "cnpj_root": cnpj_root,
                "v52_entity_name": v52_name,
                "v53_entity_name": repaired_name,
                "v52_role": v52_role,
                "v53_role": v52_role,
                "v53_infraction_category": "OUTRAS_IRREGULARIDADES",
                "v53_bracc_trail_group": "TRILHA_GERAL_IRREGULARIDADES",
                "v53_damage_brl": round(max_damage, 2),
                "v53_evidence_page": None,
                "v53_evidence_snippet": None,
                "v53_coref_promoted": 0,
                "v53_name_repaired": name_repaired,
                "v53_rule_trace_json": json.dumps(["FALLBACK_V52"]),
            })
            continue

        # Choose highest priority role; break ties preferring explicit over alias, and stronger section/lower page
        def _rank_key(rec: Dict[str, Any]) -> Tuple[int, int, int]:
            prio = ROLE_PRIORITY.get(rec["role"], 0)
            explicit_bonus = 0 if rec["hit"]["is_alias"] else 1
            return (prio, explicit_bonus, -int(rec["hit"]["page_number"]))

        best_rec = max(eval_records, key=_rank_key)
        # Check if ALVO_ACHADO came via intra-report co-reference/alias (not already explicit ALVO_ACHADO in v5.2/explicit)
        explicit_alvo = any(r["role"] == "ALVO_ACHADO" and not r["hit"]["is_alias"] for r in eval_records)
        coref_promoted = 1 if (best_rec["role"] == "ALVO_ACHADO" and not explicit_alvo and best_rec["hit"]["is_alias"]) else 0
        rule_trace = sorted({r["rule_tag"] for r in eval_records if r["role"] == best_rec["role"]})

        results.append({
            "report_id": report_id,
            "cnpj": cnpj,
            "cnpj_root": cnpj_root,
            "v52_entity_name": v52_name,
            "v53_entity_name": repaired_name,
            "v52_role": v52_role,
            "v53_role": best_rec["role"],
            "v53_infraction_category": best_rec["cat"],
            "v53_bracc_trail_group": best_rec["trail"],
            "v53_damage_brl": round(max_damage, 2),
            "v53_evidence_page": best_rec["hit"]["page_number"],
            "v53_evidence_snippet": best_rec["hit"]["clause"][:250],
            "v53_coref_promoted": coref_promoted,
            "v53_name_repaired": name_repaired,
            "v53_rule_trace_json": json.dumps(rule_trace),
        })

    return results


def persist_v53_classifications(
    conn: sqlite3.Connection,
    rows: List[Dict[str, Any]],
    *,
    commit: bool = True,
) -> int:
    """Upserts deterministic v5.3 entity classifications without touching report_entities (v5.2)."""
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO entity_deterministic_v53 (
            report_id, cnpj, cnpj_root, v52_entity_name, v53_entity_name,
            v52_role, v53_role, v53_infraction_category, v53_bracc_trail_group,
            v53_damage_brl, v53_evidence_page, v53_evidence_snippet,
            v53_coref_promoted, v53_name_repaired, v53_rule_trace_json, classifier_version
        ) VALUES (
            :report_id, :cnpj, :cnpj_root, :v52_entity_name, :v53_entity_name,
            :v52_role, :v53_role, :v53_infraction_category, :v53_bracc_trail_group,
            :v53_damage_brl, :v53_evidence_page, :v53_evidence_snippet,
            :v53_coref_promoted, :v53_name_repaired, :v53_rule_trace_json, 'v5.3'
        )
        ON CONFLICT(report_id, cnpj) DO UPDATE SET
            cnpj_root = excluded.cnpj_root,
            v52_entity_name = excluded.v52_entity_name,
            v53_entity_name = excluded.v53_entity_name,
            v52_role = excluded.v52_role,
            v53_role = excluded.v53_role,
            v53_infraction_category = excluded.v53_infraction_category,
            v53_bracc_trail_group = excluded.v53_bracc_trail_group,
            v53_damage_brl = excluded.v53_damage_brl,
            v53_evidence_page = excluded.v53_evidence_page,
            v53_evidence_snippet = excluded.v53_evidence_snippet,
            v53_coref_promoted = excluded.v53_coref_promoted,
            v53_name_repaired = excluded.v53_name_repaired,
            v53_rule_trace_json = excluded.v53_rule_trace_json,
            created_at = CURRENT_TIMESTAMP
        """,
        rows,
    )
    if commit:
        conn.commit()
    return len(rows)


def backfill_reports_v53(
    conn: sqlite3.Connection,
    report_ids: List[int],
    *,
    batch_size: int = 200,
    inter_batch_sleep_s: float = 0.05,
) -> Dict[str, int]:
    """
    Reclassifies `report_ids` into `entity_deterministic_v53` in small WAL-friendly commits
    so concurrent writers (e.g. LLM Wave 1) are never blocked.
    """
    total_reports = 0
    total_entities = 0
    pending_rows: List[Dict[str, Any]] = []

    for rid in report_ids:
        rows = classify_report_entities_v53(conn, int(rid))
        total_reports += 1
        pending_rows.extend(rows)
        if total_reports % batch_size == 0:
            total_entities += persist_v53_classifications(conn, pending_rows, commit=True)
            pending_rows.clear()
            if inter_batch_sleep_s > 0:
                time.sleep(inter_batch_sleep_s)

    if pending_rows:
        total_entities += persist_v53_classifications(conn, pending_rows, commit=True)

    return {"reports_processed": total_reports, "entities_written": total_entities}
