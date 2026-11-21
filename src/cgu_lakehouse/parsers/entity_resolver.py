"""Palantir-style Entity Resolver: links CNPJ <-> Razão Social across tables and prose, propagates report-wide, and deduplicates."""

import re
from typing import List, Dict, Any, Optional, Tuple

from .validators import (
    extract_cnpj_info,
    canonicalize_company_name,
    clean_company_raw_name,
    classify_context_forensic,
    parse_monetary_amount,
    is_public_organ_name,
    is_noisy_entity_name,
    validate_name_for_cnpj_context,
    build_alias_patterns,
    RE_CNPJ_RAW,
    RE_COMPANY_BY_SUFFIX,
    RE_COMPANY_BY_PREFIX,
)

ROLE_PRIORITY = {
    "ALVO_ACHADO": 5,
    "CITADO_EM_DEFESA": 4,
    "AFASTADO_NEGACAO": 3,
    "FORNECEDOR_COTACAO_REFERENCIA": 2,
    "EMITENTE_ATESTADO": 2,
    "ORGAO_PUBLICO": 2,
    "CONTEXTO_GERAL": 1,
}

_RE_PRIVATE_JOIN_PREFIX = re.compile(
    r"(?:^|[,;]\s*|\b(?:entre\s+o|entre\s+a|e\s+a|e\s+o|com\s+a|com\s+o|pela|pelo)\s+)",
    re.IGNORECASE,
)


def extract_local_pre_cnpj_text(text: str, cnpj_pos: int, window: int = 140) -> str:
    """Slices the immediate local clause preceding a CNPJ without crossing prior CNPJs or sentence boundaries."""
    if not text or cnpj_pos <= 0:
        return ""
    pre_ctx = text[max(0, cnpj_pos - window) : cnpj_pos]
    last_prev_end = 0
    for prev_m in RE_CNPJ_RAW.finditer(pre_ctx):
        last_prev_end = prev_m.end()
    if last_prev_end > 0:
        pre_ctx = pre_ctx[last_prev_end:]
    local_clause = re.split(r"[.;]\s+(?=[A-ZÀ-Ÿ])", pre_ctx)[-1]
    return local_clause.strip(" ,;:–—-(")

RE_VENDOR_BEFORE_CNPJ = re.compile(
    r"(?:empresa|contratada|fornecedora|licitante|sociedade|entidade|firma|favor\s+de|com\s+a)\s+"
    r"([A-ZÀ-Ÿ0-9][A-Za-zÀ-ÿ0-9&.\-'/ ]{2,75}?)"
    r"\s*(?:,|\(|–|-|inscrit[ao]\s+no\s+CNPJ|CNPJ)",
    re.IGNORECASE,
)
# Direct uppercase legal name before ", CNPJ ..." / "(CNPJ ..." without introductory word
RE_DIRECT_NAME_BEFORE_CNPJ = re.compile(
    r"(?:^|[:\-–;]\s*|\s)"
    r"([A-ZÀ-ÖØ-Þ0-9][A-ZÀ-ÖØ-Þ0-9&.\-'/]{1,}"
    r"(?:\s+(?:[A-ZÀ-ÖØ-Þ0-9&.\-'/]+|e|da|de|do|das|dos|para|em)){0,10})"
    r"\s*$"
)
RE_TRAILING_CNPJ_CUE = re.compile(
    r"(?:\s*(?:inscrit[ao]\s+no\s+)?CNPJ(?:/MF)?\s*[:nº°.\-]*\s*|\s*[,(–\-:]\s*)$",
    re.IGNORECASE,
)
_BARE_SUFFIX_TOKENS = {"ltda", "sa", "s a", "eireli", "me", "epp", "mei", "cnpj", "cpf", "ss", "sc"}

RE_CLEAN_CELL_VENDOR = re.compile(
    r"^(?:\d{1,2}\s*[-–—.]\s*|\d+(?:\.\d+)+\.?\s*|(?:CT|CRT|Contrato)\s*(?:n[º°o.]?\s*)?\d+/\d{2,4}\s*[-–—]\s*)",
    re.IGNORECASE,
)

RE_SAME_CELL_CNPJ_LABEL = re.compile(
    r"[\s(\[,;\-–—]*(?:inscrit[ao]\s+no\s+)?(?:CNPJ(?:/MF)?|CPF)?\s*(?:n[º°o.]?)?\s*:?\s*$",
    re.IGNORECASE,
)


def _extract_vendor_from_same_cell(cell_str: str, cnpj_start: int) -> Optional[str]:
    """
    Extracts vendor name located inside the SAME table cell immediately before '(CNPJ: ...)'
    (e.g. 'Rafael Boreli Advogados (CNPJ: 41.278.034/0001-20)' -> 'Rafael Boreli Advogados').
    """
    prefix = cell_str[:cnpj_start]
    if not prefix or not prefix.strip():
        return None

    # If previous CNPJ exists in the same cell, slice after its closing parenthesis or delimiter
    prev_cnpjs = list(RE_CNPJ_RAW.finditer(prefix))
    if prev_cnpjs:
        prefix = prefix[prev_cnpjs[-1].end():].lstrip(" )];,.-–—\n")

    # Strip trailing '(CNPJ:' or 'inscrito no CNPJ nº'
    candidate = RE_SAME_CELL_CNPJ_LABEL.sub("", prefix).strip(" ([,.;:-–—")
    if not candidate or len(candidate) < 4:
        return None

    # Take last line/segment if cell has unrelated header lines
    candidate = RE_CLEAN_CELL_VENDOR.sub("", candidate).strip(" –—-.,;:")
    candidate = re.sub(r"\s+", " ", candidate).strip()

    if len(candidate) < 4 or re.match(r"^[\d.,/\-\sR$%]+$", candidate):
        return None
    if re.match(r"^(?:CNPJ|CPF|Razão\s+Social|Empresa|Fornecedor|Beneficiário)$", candidate, re.IGNORECASE):
        return None
    if is_public_organ_name(candidate) or is_noisy_entity_name(candidate):
        return None

    cleaned = clean_company_raw_name(candidate)
    return cleaned if cleaned else candidate


def _extract_vendor_from_table_row(
    row: List[str],
    headers: List[str],
    cnpj_col_idx: int,
) -> Optional[str]:
    """
    Given a table row containing a CNPJ at cnpj_col_idx, identifies the company/vendor name
    from adjacent or vendor-header cells in the same row.
    """
    # 1. Check if any cell matches explicit company suffix/prefix
    for idx, cell in enumerate(row):
        if idx == cnpj_col_idx or not cell:
            continue
        m_suf = RE_COMPANY_BY_SUFFIX.search(cell)
        if m_suf:
            cleaned = clean_company_raw_name(m_suf.group(0))
            if cleaned and not is_public_organ_name(cleaned) and not is_noisy_entity_name(cleaned):
                return cleaned
        m_pre = RE_COMPANY_BY_PREFIX.search(cell)
        if m_pre:
            cleaned = clean_company_raw_name(m_pre.group(0))
            if cleaned and not is_public_organ_name(cleaned) and not is_noisy_entity_name(cleaned):
                return cleaned

    # 2. Check column immediately before or after CNPJ column (or column whose header says Empresa/Fornecedor/Contratada)
    candidate_indices = []
    for idx, h in enumerate(headers):
        if idx != cnpj_col_idx and re.search(
            r"empresa|fornecedor|contratad|favorecid|raz[aã]o|licitante|credor|nome",
            str(h or ""),
            re.IGNORECASE,
        ):
            candidate_indices.append(idx)

    if cnpj_col_idx > 0:
        candidate_indices.append(cnpj_col_idx - 1)
    if cnpj_col_idx + 1 < len(row):
        candidate_indices.append(cnpj_col_idx + 1)

    for idx in candidate_indices:
        if idx < 0 or idx >= len(row):
            continue
        cell = str(row[idx] or "").strip()
        if not cell or len(cell) < 3:
            continue
        # Skip pure numbers, dates, process codes, or CNPJs
        if re.match(r"^[\d.,/\-\sR$%]+$", cell) or is_noisy_entity_name(cell):
            continue
        # Clean leading list index (e.g. '1 – Premobras Pré -Moldados' -> 'Premobras Pré-Moldados')
        cleaned = RE_CLEAN_CELL_VENDOR.sub("", cell).strip(" –—-.,;:")
        cleaned = re.sub(r"\s*-\s*", "-", cleaned) if " -" in cleaned else cleaned
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if (
            len(cleaned) >= 3
            and not is_public_organ_name(cleaned)
            and not is_noisy_entity_name(cleaned)
            and not re.match(r"^(?:Sim|Não|Total|Subtotal|Item|Contrato)$", cleaned, re.IGNORECASE)
        ):
            return cleaned

    return None


_RE_ROW_MONETARY_NUM = re.compile(
    r"^\s*R?\$?\s*([0-9]{1,3}(?:\.[0-9]{3})*(?:,[0-9]{2})|[0-9]+\.[0-9]{3})\s*$"
)


def _extract_row_monetary(row: List[str], unit_multiplier: float = 1.0) -> float:
    """Extracts the highest monetary value from a table row."""
    max_v = 0.0
    for cell in row:
        if not cell:
            continue
        c_str = str(cell).strip()
        p = parse_monetary_amount(c_str)
        if p and p > max_v:
            max_v = p
        else:
            m = _RE_ROW_MONETARY_NUM.match(c_str)
            if m:
                try:
                    val = float(m.group(1).replace(".", "").replace(",", ".")) * unit_multiplier
                    if val > max_v:
                        max_v = val
                except ValueError:
                    pass
    return round(max_v, 2)


def resolve_and_enrich_report_entities(
    page_entities: List[Dict[str, Any]],
    extracted_tables: List[Dict[str, Any]],
    parsed_pages: List[Dict[str, Any]],
    report_id: int,
) -> List[Dict[str, Any]]:
    """
    Executes Palantir-style 4-step Entity Resolution across a report:
    1. Extracts entities from table cells (linking CNPJ <-> Vendor Name & R$ in the same row).
    2. Links co-occurring CNPJ and RAZAO_SOCIAL in page prose.
    3. Propagates known (CNPJ, cnpj_root, entity_name, canonical_name) mappings across the entire report.
    4. Deduplicates entities per (page_number, entity_type, normalized_value).
    """
    page_map = {p["page_number"]: p for p in parsed_pages}
    all_raw: List[Dict[str, Any]] = list(page_entities)

    # -----------------------------------------------------------------------
    # Step 1: Extract linked entities from structured table rows
    # -----------------------------------------------------------------------
    for tab in extracted_tables:
        p_num = tab["page_number"]
        p_info = page_map.get(p_num, {})
        sec_type = p_info.get("section_type", "RESULTADOS_EXAMES")
        headers = tab.get("headers", [])
        rows = tab.get("rows", [])
        mult = tab.get("unit_multiplier", 1.0)
        caption = tab.get("caption", "")

        for row in rows:
            if not row:
                continue
            row_cells = [str(c or "").strip() for c in row]
            row_snippet = f"[{caption}] " + " | ".join(c for c in row_cells if c)
            row_monetary = _extract_row_monetary(row_cells, mult)
            role, cat, trail, is_neg = classify_context_forensic(row_snippet, sec_type)

            for col_idx, cell_str in enumerate(row_cells):
                for m_cnpj in RE_CNPJ_RAW.finditer(cell_str):
                    raw_cnpj = m_cnpj.group(0)
                    status, digits, root, conf = extract_cnpj_info(raw_cnpj)
                    if status in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE"):
                        pre_cell = extract_local_pre_cnpj_text(cell_str, m_cnpj.start(), window=140)
                        row_is_public = is_public_organ_name(pre_cell) if pre_cell else False
                        vendor_name = None if row_is_public else _extract_vendor_from_same_cell(cell_str, m_cnpj.start())
                        if not row_is_public and not vendor_name:
                            # Check whether adjacent entity cell explicitly identifies a public organ
                            adj_cell = row_cells[col_idx - 1] if col_idx > 0 else (row_cells[col_idx + 1] if col_idx + 1 < len(row_cells) else "")
                            if is_public_organ_name(adj_cell):
                                row_is_public = True
                            else:
                                vendor_name = _extract_vendor_from_table_row(row_cells, headers, col_idx)
                        row_role = "ORGAO_PUBLICO" if row_is_public else role
                        row_cat = "OUTRAS_IRREGULARIDADES" if row_is_public else cat
                        row_trail = "TRILHA_GERAL_IRREGULARIDADES" if row_is_public else trail
                        canon = canonicalize_company_name(vendor_name) if vendor_name else None
                        all_raw.append({
                            "report_id": report_id,
                            "page_number": p_num,
                            "section_type": sec_type,
                            "entity_type": status,
                            "raw_value": raw_cnpj,
                            "normalized_value": digits,
                            "cnpj_root": root,
                            "entity_name": vendor_name,
                            "canonical_name": canon,
                            "entity_role": row_role,
                            "infraction_category": row_cat,
                            "bracc_trail_group": row_trail,
                            "is_negated": 1 if is_neg else 0,
                            "monetary_amount_brl": row_monetary,
                            "confidence_score": conf,
                            "context_snippet": row_snippet[:250],
                            "source_origin": "TABLE_CELL",
                        })

    # -----------------------------------------------------------------------
    # Step 2: Prose Co-occurrence Linking on the same page
    # -----------------------------------------------------------------------
    by_page: Dict[int, List[Dict[str, Any]]] = {}
    for ent in all_raw:
        by_page.setdefault(ent["page_number"], []).append(ent)

    public_organ_cnpjs = {
        e["normalized_value"]
        for e in all_raw
        if e["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE") and e.get("entity_role") == "ORGAO_PUBLICO"
    }

    for p_num, ents in by_page.items():
        cnpjs = [e for e in ents if e["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE")]
        companies = [
            e
            for e in ents
            if e["entity_type"] == "RAZAO_SOCIAL"
            and e.get("canonical_name")
            and not is_public_organ_name(e.get("entity_name"))
            and not is_noisy_entity_name(e.get("entity_name"))
        ]

        # Pre-CNPJ public organ gate for prose occurrences (prevents neighbor name bleed onto public organs)
        for c_ent in cnpjs:
            ctx = c_ent.get("context_snippet") or ""
            raw_c = c_ent.get("raw_value") or ""
            c_pos = ctx.find(raw_c) if raw_c else -1
            if c_pos > 0:
                local_clause = extract_local_pre_cnpj_text(ctx, c_pos, window=140)
                if local_clause and is_public_organ_name(local_clause):
                    # Ensure no private corporate cue immediately follows the organ inside the same clause
                    if not RE_COMPANY_BY_SUFFIX.search(local_clause):
                        c_ent["entity_role"] = "ORGAO_PUBLICO"
                        c_ent["infraction_category"] = "OUTRAS_IRREGULARIDADES"
                        c_ent["bracc_trail_group"] = "TRILHA_GERAL_IRREGULARIDADES"
                        c_ent["entity_name"] = None
                        c_ent["canonical_name"] = None
                        public_organ_cnpjs.add(c_ent["normalized_value"])

        # If there is exactly 1 CNPJ and 1 RAZAO_SOCIAL on the page, link them only if not public organ and context agrees
        if len(cnpjs) == 1 and len(companies) == 1:
            c_ent = cnpjs[0]
            r_ent = companies[0]
            if c_ent.get("entity_role") != "ORGAO_PUBLICO" and c_ent["normalized_value"] not in public_organ_cnpjs:
                ctx = c_ent.get("context_snippet") or ""
                raw_c = c_ent.get("raw_value") or ""
                c_pos = ctx.find(raw_c) if raw_c else -1
                pre_local = extract_local_pre_cnpj_text(ctx, c_pos, window=160) if c_pos > 0 else ctx
                if not c_ent.get("entity_name") and (
                    not pre_local or validate_name_for_cnpj_context(r_ent["entity_name"], [pre_local, ctx])
                ):
                    c_ent["entity_name"] = r_ent["entity_name"]
                    c_ent["canonical_name"] = r_ent["canonical_name"]
                if not r_ent.get("cnpj_root") and c_ent.get("entity_name"):
                    r_ent["cnpj_root"] = c_ent["cnpj_root"]

        # Proximity linking in context_snippet with strict pre-CNPJ window guard
        for c_ent in cnpjs:
            if c_ent.get("entity_role") == "ORGAO_PUBLICO" or c_ent["normalized_value"] in public_organ_cnpjs:
                continue
            if c_ent.get("source_origin") == "TABLE_CELL" and c_ent.get("entity_name"):
                continue
            ctx = c_ent.get("context_snippet") or ""
            cnpjs_in_ctx = RE_CNPJ_RAW.findall(ctx)
            raw_c = c_ent.get("raw_value") or ""
            c_pos = ctx.find(raw_c) if raw_c else -1
            local_clause = extract_local_pre_cnpj_text(ctx, c_pos, window=140) if c_pos > 0 else ctx

            if not c_ent.get("entity_name") and ctx:
                m_v = RE_VENDOR_BEFORE_CNPJ.search(local_clause + " CNPJ")
                if m_v:
                    cleaned_v = clean_company_raw_name(m_v.group(1))
                    if (
                        cleaned_v
                        and not RE_CNPJ_RAW.search(cleaned_v)
                        and not is_public_organ_name(cleaned_v)
                        and not is_noisy_entity_name(cleaned_v)
                    ):
                        c_ent["entity_name"] = cleaned_v
                        c_ent["canonical_name"] = canonicalize_company_name(cleaned_v)
                else:
                    cue_stripped = local_clause
                    for _ in range(3):
                        nxt = RE_TRAILING_CNPJ_CUE.sub("", cue_stripped)
                        if nxt == cue_stripped:
                            break
                        cue_stripped = nxt
                    cue_stripped = cue_stripped.strip()
                    if cue_stripped:
                        m_direct = RE_DIRECT_NAME_BEFORE_CNPJ.search(cue_stripped)
                        if m_direct:
                            cleaned_v = clean_company_raw_name(m_direct.group(1))
                            canon_v = canonicalize_company_name(cleaned_v) if cleaned_v else ""
                            if (
                                cleaned_v
                                and len(cleaned_v) >= 4
                                and canon_v not in _BARE_SUFFIX_TOKENS
                                and re.search(r"[A-ZÀ-ÖØ-Þ]{2,}", cleaned_v)
                                and not RE_CNPJ_RAW.search(cleaned_v)
                                and not is_public_organ_name(cleaned_v)
                                and not is_noisy_entity_name(cleaned_v)
                            ):
                                c_ent["entity_name"] = cleaned_v
                                c_ent["canonical_name"] = canon_v
                    if not c_ent.get("entity_name") and local_clause:
                        # Title-case corporate suffix/prefix directly inside the local pre-CNPJ clause
                        for pat in (RE_COMPANY_BY_SUFFIX, RE_COMPANY_BY_PREFIX):
                            matches_lc = list(pat.finditer(local_clause))
                            if matches_lc:
                                cleaned_v = clean_company_raw_name(matches_lc[-1].group(0))
                                if cleaned_v and not RE_CNPJ_RAW.search(cleaned_v):
                                    c_ent["entity_name"] = cleaned_v
                                    c_ent["canonical_name"] = canonicalize_company_name(cleaned_v)
                                    break

            if not c_ent.get("entity_name") and len(cnpjs_in_ctx) <= 1 and ctx:
                # 2b. Match closest RAZAO_SOCIAL strictly validated against pre-CNPJ clause
                best_r = None
                best_dist = 10**9
                for r_ent in companies:
                    if r_ent.get("cnpj_root") and c_ent.get("cnpj_root") and r_ent["cnpj_root"] != c_ent["cnpj_root"]:
                        continue
                    r_name = r_ent.get("entity_name") or ""
                    if local_clause and not validate_name_for_cnpj_context(r_name, [local_clause]):
                        continue
                    pos = local_clause.find(r_name) if local_clause and r_name else 0
                    dist = max(0, len(local_clause) - pos)
                    if dist < best_dist:
                        best_dist = dist
                        best_r = r_ent
                if best_r:
                    c_ent["entity_name"] = best_r["entity_name"]
                    c_ent["canonical_name"] = best_r["canonical_name"]
                    if not best_r.get("cnpj_root"):
                        best_r["cnpj_root"] = c_ent["cnpj_root"]

    # -----------------------------------------------------------------------
    # Step 3: Build Report-Wide Canonical Knowledge Dictionary & Propagate
    # -----------------------------------------------------------------------
    cnpj_to_name: Dict[str, Tuple[str, str]] = {}
    root_to_name: Dict[str, Tuple[str, str]] = {}
    canon_to_root: Dict[str, str] = {}

    for ent in all_raw:
        if ent["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE"):
            norm = ent["normalized_value"]
            root = ent.get("cnpj_root")
            ename = ent.get("entity_name")
            canon = ent.get("canonical_name")
            if ename and canon:
                cnpj_to_name[norm] = (ename, canon)
                if root:
                    root_to_name[root] = (ename, canon)
                    canon_to_root[canon] = root
        elif ent["entity_type"] == "RAZAO_SOCIAL":
            canon = ent.get("canonical_name")
            root = ent.get("cnpj_root")
            ename = ent.get("entity_name")
            if canon and root:
                canon_to_root[canon] = root
                if ename and root not in root_to_name:
                    root_to_name[root] = (ename, canon)

    # Propagate across all entities in report (never leak private names onto public organs)
    for ent in all_raw:
        if ent["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE"):
            if ent.get("entity_role") == "ORGAO_PUBLICO" or ent["normalized_value"] in public_organ_cnpjs:
                ent["entity_role"] = "ORGAO_PUBLICO"
                ent["entity_name"] = None
                ent["canonical_name"] = None
                continue
            if not ent.get("entity_name"):
                norm = ent["normalized_value"]
                root = ent.get("cnpj_root")
                if norm in cnpj_to_name:
                    ent["entity_name"], ent["canonical_name"] = cnpj_to_name[norm]
                elif root and root in root_to_name:
                    ent["entity_name"], ent["canonical_name"] = root_to_name[root]
        elif ent["entity_type"] == "RAZAO_SOCIAL":
            canon = ent.get("canonical_name")
            if canon and not ent.get("cnpj_root") and canon in canon_to_root:
                ent["cnpj_root"] = canon_to_root[canon]

    # -----------------------------------------------------------------------
    # Step 4: Page-level Deduplication
    # -----------------------------------------------------------------------
    dedup_map: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    for ent in all_raw:
        key = (ent["page_number"], ent["entity_type"], ent["normalized_value"])
        if key not in dedup_map:
            dedup_map[key] = ent
        else:
            existing = dedup_map[key]
            if existing.get("entity_role") == "ORGAO_PUBLICO" or ent.get("entity_role") == "ORGAO_PUBLICO":
                existing["entity_role"] = "ORGAO_PUBLICO"
                existing["entity_name"] = None
                existing["canonical_name"] = None
                existing["infraction_category"] = "OUTRAS_IRREGULARIDADES"
                existing["bracc_trail_group"] = "TRILHA_GERAL_IRREGULARIDADES"
                continue
            # TABLE_CELL entity_name always overrides heuristic prose window entity_name
            if ent.get("source_origin") == "TABLE_CELL" and ent.get("entity_name"):
                existing["entity_name"] = ent["entity_name"]
                existing["canonical_name"] = ent["canonical_name"]
            elif not existing.get("entity_name") and ent.get("entity_name"):
                existing["entity_name"] = ent["entity_name"]
                existing["canonical_name"] = ent["canonical_name"]
            if not existing.get("cnpj_root") and ent.get("cnpj_root"):
                existing["cnpj_root"] = ent["cnpj_root"]
            # Upgrade role if higher priority
            if ROLE_PRIORITY.get(ent["entity_role"], 0) > ROLE_PRIORITY.get(existing["entity_role"], 0):
                existing["entity_role"] = ent["entity_role"]
                existing["infraction_category"] = ent["infraction_category"]
                existing["bracc_trail_group"] = ent["bracc_trail_group"]
                existing["context_snippet"] = ent["context_snippet"]
            # Upgrade infraction_category if existing is OUTRAS_IRREGULARIDADES
            if (
                existing["infraction_category"] == "OUTRAS_IRREGULARIDADES"
                and ent["infraction_category"] != "OUTRAS_IRREGULARIDADES"
            ):
                existing["infraction_category"] = ent["infraction_category"]
                existing["bracc_trail_group"] = ent["bracc_trail_group"]
            # Prefer TABLE_CELL origin if enriched from table
            if ent.get("source_origin") == "TABLE_CELL":
                existing["source_origin"] = "TABLE_CELL"
            # Max monetary amount
            if (ent.get("monetary_amount_brl") or 0.0) > (existing.get("monetary_amount_brl") or 0.0):
                existing["monetary_amount_brl"] = ent["monetary_amount_brl"]

    # Step 4b: Same-page RAZAO_SOCIAL strict prefix/substring collapse
    # (e.g. drops 'Fundação Estadual de Planejamento Metropolitano' when '... e Estadual' exists on same page)
    final_list: List[Dict[str, Any]] = []
    razao_by_page: Dict[int, List[Dict[str, Any]]] = {}
    for item in dedup_map.values():
        if item["entity_type"] == "RAZAO_SOCIAL" and item.get("canonical_name"):
            razao_by_page.setdefault(item["page_number"], []).append(item)
        else:
            final_list.append(item)

    for p_num, r_items in razao_by_page.items():
        # Sort longest canonical_name first
        r_sorted = sorted(r_items, key=lambda x: len(x["canonical_name"]), reverse=True)
        kept: List[Dict[str, Any]] = []
        for item in r_sorted:
            c = item["canonical_name"]
            parent = next(
                (k for k in kept if k["canonical_name"].startswith(c + " ") or (" " + c + " ") in (" " + k["canonical_name"] + " ")),
                None,
            )
            if parent is not None:
                if not parent.get("cnpj_root") and item.get("cnpj_root"):
                    parent["cnpj_root"] = item["cnpj_root"]
                if ROLE_PRIORITY.get(item["entity_role"], 0) > ROLE_PRIORITY.get(parent["entity_role"], 0):
                    parent["entity_role"] = item["entity_role"]
                    parent["infraction_category"] = item["infraction_category"]
                    parent["bracc_trail_group"] = item["bracc_trail_group"]
            else:
                kept.append(item)
        final_list.extend(kept)

    # -----------------------------------------------------------------------
    # Step 5: Intra-Report Deterministic Co-reference by Validated Name/Acronym
    # -----------------------------------------------------------------------
    cnpj_groups: Dict[str, List[Dict[str, Any]]] = {}
    for item in final_list:
        if item["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE"):
            cnpj_groups.setdefault(item["normalized_value"], []).append(item)

    for norm_cnpj, group in cnpj_groups.items():
        roles = {g["entity_role"] for g in group}
        if roles & {"ALVO_ACHADO", "ORGAO_PUBLICO", "FORNECEDOR_COTACAO_REFERENCIA", "EMITENTE_ATESTADO"}:
            continue
        ename = next((g.get("entity_name") for g in group if g.get("entity_name")), None)
        aliases = build_alias_patterns(ename)
        if not aliases:
            continue
        for page in parsed_pages:
            sec_t = (page.get("section_type") or "").upper()
            if page.get("is_toc_page") or sec_t == "SUMARIO":
                continue
            if sec_t not in ("RESULTADOS_EXAMES", "CONCLUSAO", "INTRODUCAO"):
                continue
            p_text = page.get("page_text") or ""
            promoted = False
            for pat in aliases:
                for m in pat.finditer(p_text):
                    win = re.sub(
                        r"\s+", " ", p_text[max(0, m.start() - 180) : min(len(p_text), m.end() + 180)]
                    ).strip()
                    p_role, p_cat, p_trail, p_neg = classify_context_forensic(win, sec_t)
                    if p_role == "ALVO_ACHADO" and not p_neg:
                        target_item = group[0]
                        target_item["entity_role"] = "ALVO_ACHADO"
                        target_item["infraction_category"] = p_cat
                        target_item["bracc_trail_group"] = p_trail
                        target_item["context_snippet"] = win[:250]
                        promoted = True
                        break
                if promoted:
                    break
            if promoted:
                break

    return final_list
