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
    RE_CNPJ_RAW,
    RE_COMPANY_BY_SUFFIX,
    RE_COMPANY_BY_PREFIX,
)

ROLE_PRIORITY = {
    "ALVO_ACHADO": 4,
    "CITADO_EM_DEFESA": 3,
    "AFASTADO_NEGACAO": 2,
    "CONTEXTO_GERAL": 1,
}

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
    if is_public_organ_name(candidate):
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
            if cleaned:
                return cleaned
        m_pre = RE_COMPANY_BY_PREFIX.search(cell)
        if m_pre:
            cleaned = clean_company_raw_name(m_pre.group(0))
            if cleaned:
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
        # Skip pure numbers, dates, or CNPJs
        if re.match(r"^[\d.,/\-\sR$%]+$", cell):
            continue
        # Clean leading list index (e.g. '1 – Premobras Pré -Moldados' -> 'Premobras Pré-Moldados')
        cleaned = RE_CLEAN_CELL_VENDOR.sub("", cell).strip(" –—-.,;:")
        cleaned = re.sub(r"\s*-\s*", "-", cleaned) if " -" in cleaned else cleaned
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if len(cleaned) >= 3 and not re.match(r"^(?:Sim|Não|Total|Subtotal|Item|Contrato)$", cleaned, re.IGNORECASE):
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
                        vendor_name = _extract_vendor_from_same_cell(cell_str, m_cnpj.start())
                        if not vendor_name:
                            vendor_name = _extract_vendor_from_table_row(row_cells, headers, col_idx)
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
                            "entity_role": role,
                            "infraction_category": cat,
                            "bracc_trail_group": trail,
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

    for p_num, ents in by_page.items():
        p_text = page_map.get(p_num, {}).get("page_text", "")
        cnpjs = [e for e in ents if e["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE")]
        companies = [e for e in ents if e["entity_type"] == "RAZAO_SOCIAL" and e.get("canonical_name")]

        # If there is exactly 1 CNPJ and 1 RAZAO_SOCIAL on the page, link them directly
        if len(cnpjs) == 1 and len(companies) == 1:
            c_ent = cnpjs[0]
            r_ent = companies[0]
            if not c_ent.get("entity_name"):
                c_ent["entity_name"] = r_ent["entity_name"]
                c_ent["canonical_name"] = r_ent["canonical_name"]
            if not r_ent.get("cnpj_root"):
                r_ent["cnpj_root"] = c_ent["cnpj_root"]

        # Proximity linking in page_text or context_snippet (only when single CNPJ in snippet to prevent row bleed)
        for c_ent in cnpjs:
            if c_ent.get("source_origin") == "TABLE_CELL" and c_ent.get("entity_name"):
                continue
            ctx = c_ent.get("context_snippet") or ""
            # If snippet contains more than 1 CNPJ, it is a dense list/table; rely on TABLE_CELL or immediate adjacency
            cnpjs_in_ctx = RE_CNPJ_RAW.findall(ctx)
            if not c_ent.get("entity_name") and ctx:
                # 2a. Check immediate vendor name right before this CNPJ in ctx
                raw_c = c_ent.get("raw_value") or ""
                c_pos = ctx.find(raw_c) if raw_c else -1
                pre_ctx = ctx[:c_pos] if c_pos > 0 else ctx
                # Prevent bleeding across multiple CNPJs in the same sentence
                last_prev_end = 0
                for prev_m in RE_CNPJ_RAW.finditer(pre_ctx):
                    last_prev_end = prev_m.end()
                if last_prev_end > 0:
                    pre_ctx = pre_ctx[last_prev_end:]
                # Keep only the local sentence before the CNPJ to avoid cross-sentence bleeding
                local_clause = re.split(r"[.;]\s+(?=[A-ZÀ-Ÿ])", pre_ctx)[-1]
                m_v = RE_VENDOR_BEFORE_CNPJ.search(local_clause + " CNPJ")
                if m_v:
                    cleaned_v = clean_company_raw_name(m_v.group(1))
                    if cleaned_v and not RE_CNPJ_RAW.search(cleaned_v) and not is_public_organ_name(cleaned_v):
                        c_ent["entity_name"] = cleaned_v
                        c_ent["canonical_name"] = canonicalize_company_name(cleaned_v)
                else:
                    # Fallback for 2017 RDE style: "ARAÚJO PONTES ENGENHARIA E ARQUITETURA LTDA, CNPJ ..."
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
                            ):
                                c_ent["entity_name"] = cleaned_v
                                c_ent["canonical_name"] = canon_v

            if not c_ent.get("entity_name") and len(cnpjs_in_ctx) <= 1 and ctx:
                # 2b. Match closest RAZAO_SOCIAL in local prose before/around CNPJ
                raw_c = c_ent.get("raw_value") or ""
                c_pos = ctx.find(raw_c) if raw_c else len(ctx) // 2
                local_ctx = re.split(r"\.\s+(?=[A-ZÀ-Ÿ])", ctx[:c_pos])[-1] + ctx[c_pos:]
                best_r = None
                best_dist = 10**9
                for r_ent in companies:
                    if r_ent.get("cnpj_root") and c_ent.get("cnpj_root") and r_ent["cnpj_root"] != c_ent["cnpj_root"]:
                        continue
                    r_name = r_ent.get("entity_name") or ""
                    r_canon = r_ent.get("canonical_name") or ""
                    pos = local_ctx.find(r_name) if r_name else -1
                    if pos == -1 and r_canon and r_canon in canonicalize_company_name(local_ctx):
                        pos = len(local_ctx) // 2
                    if pos != -1:
                        dist = abs(len(re.split(r"\.\s+(?=[A-ZÀ-Ÿ])", ctx[:c_pos])[-1]) - pos)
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

    # Propagate across all entities in report
    for ent in all_raw:
        if ent["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE"):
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

    return final_list
