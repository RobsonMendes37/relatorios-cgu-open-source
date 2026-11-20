"""Full 6-Level PDF Decomposition Pipeline for CGU Lakehouse (v5.0)."""

import os
import re
import json
import hashlib
import sqlite3
import unicodedata
from pathlib import Path
from typing import Dict, Any, List, Optional
import fitz  # PyMuPDF

from .section_detector import detect_toc_page, classify_page_section, segment_report_sections
from .table_extractor import (
    extract_tables_from_fitz_page,
    merge_multipage_tables,
    RE_TABLE_MENTION,
)
from .validators import (
    extract_cnpj_info,
    canonicalize_company_name,
    clean_company_raw_name,
    classify_context_forensic,
    parse_monetary_amount,
    RE_CNPJ_RAW,
    RE_CPF_LGPD,
    RE_SEI,
    RE_PREGAO,
    RE_CONTRATO,
    RE_CONVENIO,
    RE_UASG,
    RE_COMPANY_BY_PREFIX,
    RE_COMPANY_BY_SUFFIX,
)
from .entity_resolver import resolve_and_enrich_report_entities
from .markdown_transcriber import (
    detect_repeated_boilerplate_lines,
    clean_page_text_to_markdown,
    build_full_report_markdown,
)
from .ocr_engine import is_scanned_page, perform_ocr_on_image
from .sanity_auditor import audit_and_self_heal_report
from .embeddings import generate_embedding, vector_to_blob
from ..config import EMBEDDING_DIM, EMBEDDING_MODEL_NAME
from ..database.db import ensure_schema_migrations


VALID_BR_UFS = {
    "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG",
    "PA", "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO",
}
BR_STATE_NAMES_TO_UF: Dict[str, str] = {
    "acre": "AC",
    "alagoas": "AL",
    "amapá": "AP",
    "amapa": "AP",
    "amazonas": "AM",
    "bahia": "BA",
    "ceará": "CE",
    "ceara": "CE",
    "distrito federal": "DF",
    "espírito santo": "ES",
    "espirito santo": "ES",
    "goiás": "GO",
    "goias": "GO",
    "maranhão": "MA",
    "maranhao": "MA",
    "mato grosso do sul": "MS",
    "mato grosso": "MT",
    "minas gerais": "MG",
    "pará": "PA",
    "paraíba": "PB",
    "paraiba": "PB",
    "paraná": "PR",
    "parana": "PR",
    "pernambuco": "PE",
    "piauí": "PI",
    "piaui": "PI",
    "rio de janeiro": "RJ",
    "rio grande do norte": "RN",
    "rio grande do sul": "RS",
    "rondônia": "RO",
    "rondonia": "RO",
    "roraima": "RR",
    "santa catarina": "SC",
    "são paulo": "SP",
    "sao paulo": "SP",
    "sergipe": "SE",
    "tocantins": "TO",
}
# Note: bare "para" without accent is intentionally excluded outside explicit "Estado do ..."
# to avoid matching the Portuguese preposition "para".
_ACCENTED_STATE_NAMES_ORDERED = [
    ("mato grosso do sul", "MS"),
    ("rio grande do norte", "RN"),
    ("rio grande do sul", "RS"),
    ("distrito federal", "DF"),
    ("espírito santo", "ES"),
    ("rio de janeiro", "RJ"),
    ("santa catarina", "SC"),
    ("minas gerais", "MG"),
    ("mato grosso", "MT"),
    ("pernambuco", "PE"),
    ("são paulo", "SP"),
    ("tocantins", "TO"),
    ("amazonas", "AM"),
    ("maranhão", "MA"),
    ("rondônia", "RO"),
    ("alagoas", "AL"),
    ("paraíba", "PB"),
    ("roraima", "RR"),
    ("sergipe", "SE"),
    ("paraná", "PR"),
    ("amapá", "AP"),
    ("bahia", "BA"),
    ("ceará", "CE"),
    ("goiás", "GO"),
    ("piauí", "PI"),
    ("acre", "AC"),
    ("pará", "PA"),
]
RE_MUNICIPIO_UF = re.compile(
    r"Munic[ií]pio\s*/\s*UF\s*:\s*[^/\n]{2,60}/\s*([A-Z]{2})\b",
    re.IGNORECASE,
)
RE_FEDERACAO_UF = re.compile(
    r"(?:Unidade\s+da\s+Federa[çc][ãa]o|UF)\s*[:\-]\s*([^\n.;]+)",
    re.IGNORECASE,
)
RE_COVER_CIDADE_UF = re.compile(
    r"\b[A-ZÀ-Ÿ][a-zà-ÿ]+(?:\s+(?:de|da|do|das|dos|[A-ZÀ-Ÿ][a-zà-ÿ]+)){0,4}/([A-Z]{2})\b"
)
RE_CITY_DASH_UF = re.compile(
    r"\b[A-ZÀ-Ÿ][A-Za-zÀ-ÿ\s]{2,40}\s*[-–/]\s*([A-Z]{2})(?:\b|$)"
)
RE_ESTADO_NOME = re.compile(
    r"\bEstado\s+(?:de|da|do)\s+([A-ZÀ-Ÿ][a-zà-ÿ]+(?:\s+(?:de|da|do|[A-ZÀ-Ÿ][a-zà-ÿ]+)){0,3})\b",
    re.IGNORECASE,
)


def _strip_accents_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower().strip()


def _match_state_name_in_text(text: str) -> Optional[str]:
    if not text:
        return None
    for m in RE_ESTADO_NOME.finditer(text):
        candidate = _strip_accents_lower(m.group(1))
        for k, uf in (("mato grosso do sul", "MS"), *BR_STATE_NAMES_TO_UF.items()):
            norm_k = _strip_accents_lower(k)
            if candidate == norm_k or candidate.startswith(norm_k + " "):
                return uf
        if candidate == "para" or candidate.startswith("para "):
            return "PA"

    lowered = text.lower()
    for state_name, uf in _ACCENTED_STATE_NAMES_ORDERED:
        if re.search(rf"(?<!\w){re.escape(state_name)}(?!\w)", lowered):
            return uf
    return None


def extract_uf_from_pages(
    parsed_pages: List[Dict[str, Any]],
    title: str = "",
    locality: str = "",
) -> Optional[str]:
    """Extracts the 2-letter Brazilian UF from cover/intro pages, title, or locality metadata."""
    # 1. Explicit "Município/UF: ..." or "Unidade da Federação: ..." in cover/intro pages
    for p in parsed_pages[:3]:
        txt = p.get("page_text") or ""
        m = RE_MUNICIPIO_UF.search(txt)
        if m:
            uf = m.group(1).upper()
            if uf in VALID_BR_UFS:
                return uf
        m_fed = RE_FEDERACAO_UF.search(txt)
        if m_fed:
            fed_val = m_fed.group(1).strip()
            m_code = re.search(r"\b([A-Z]{2})\b", fed_val.upper())
            if m_code and m_code.group(1) in VALID_BR_UFS:
                return m_code.group(1)
            norm_fed = _strip_accents_lower(fed_val)
            for k, uf in (("para", "PA"), *BR_STATE_NAMES_TO_UF.items()):
                norm_k = _strip_accents_lower(k)
                if norm_fed == norm_k or norm_fed.startswith(norm_k + " "):
                    return uf

    # 2. Explicit "Cidade/UF" on cover/intro pages or locality/title
    for p in parsed_pages[:2]:
        txt = p.get("page_text") or ""
        for m in RE_COVER_CIDADE_UF.finditer(txt):
            uf = m.group(1).upper()
            if uf in VALID_BR_UFS:
                return uf

    for meta_txt in (locality or "", title or ""):
        if not meta_txt:
            continue
        for m in RE_CITY_DASH_UF.finditer(meta_txt):
            uf = m.group(1).upper()
            if uf in VALID_BR_UFS:
                return uf

    # 3. Full Portuguese state name in locality, title, or cover/intro pages
    for snippet in (locality or "", title or ""):
        uf = _match_state_name_in_text(snippet)
        if uf:
            return uf

    for p in parsed_pages[:3]:
        uf = _match_state_name_in_text(p.get("page_text") or "")
        if uf:
            return uf

    return None


def extract_entities_from_page_text(
    text: str,
    page_num: int,
    section_type: str,
    report_id: int,
) -> List[Dict[str, Any]]:
    """Extracts all forensic entities (CNPJ, CPF, Contratos, Pregões, Empresas, etc.) from page text."""
    entities: List[Dict[str, Any]] = []

    # Skip entity extraction on pure Table of Contents pages to avoid noise
    if section_type == "SUMARIO":
        return entities

    # 1. CNPJ with Modulo 11 check and root preservation
    for m in RE_CNPJ_RAW.finditer(text):
        raw_cnpj = m.group(0)
        status, digits, root, conf = extract_cnpj_info(raw_cnpj)
        if status in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE"):
            ctx = text[max(0, m.start() - 180): min(len(text), m.end() + 180)]
            role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
            monetary = parse_monetary_amount(ctx) or 0.0
            entities.append({
                "report_id": report_id,
                "page_number": page_num,
                "section_type": section_type,
                "entity_type": status,
                "raw_value": raw_cnpj,
                "normalized_value": digits,
                "cnpj_root": root,
                "entity_name": None,
                "canonical_name": None,
                "entity_role": role,
                "infraction_category": cat,
                "bracc_trail_group": trail,
                "is_negated": 1 if is_neg else 0,
                "monetary_amount_brl": monetary,
                "confidence_score": conf,
                "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
                "source_origin": "PAGE_TEXT",
            })

    # 2. CPF LGPD
    for m in RE_CPF_LGPD.finditer(text):
        raw_cpf = m.group(0)
        ctx = text[max(0, m.start() - 120): min(len(text), m.end() + 120)]
        role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
        entities.append({
            "report_id": report_id,
            "page_number": page_num,
            "section_type": section_type,
            "entity_type": "CPF_LGPD",
            "raw_value": raw_cpf,
            "normalized_value": raw_cpf,
            "cnpj_root": None,
            "entity_name": None,
            "canonical_name": None,
            "entity_role": role,
            "infraction_category": cat,
            "bracc_trail_group": trail,
            "is_negated": 1 if is_neg else 0,
            "monetary_amount_brl": 0.0,
            "confidence_score": 1.0,
            "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
            "source_origin": "PAGE_TEXT",
        })

    # 3. SEI
    for m in RE_SEI.finditer(text):
        val = re.sub(r"\s+", " ", m.group(0)).strip()
        norm = re.sub(r"[\s.]", "", val)
        ctx = text[max(0, m.start() - 120): min(len(text), m.end() + 120)]
        role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
        entities.append({
            "report_id": report_id,
            "page_number": page_num,
            "section_type": section_type,
            "entity_type": "PROCESSO_SEI",
            "raw_value": val,
            "normalized_value": norm,
            "cnpj_root": None,
            "entity_name": None,
            "canonical_name": None,
            "entity_role": role,
            "infraction_category": cat,
            "bracc_trail_group": trail,
            "is_negated": 1 if is_neg else 0,
            "monetary_amount_brl": 0.0,
            "confidence_score": 1.0,
            "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
            "source_origin": "PAGE_TEXT",
        })

    # 4. Pregão
    for m in RE_PREGAO.finditer(text):
        val = re.sub(r"\s+", " ", m.group(0)).strip()
        num = m.group("num")
        ctx = text[max(0, m.start() - 120): min(len(text), m.end() + 120)]
        role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
        entities.append({
            "report_id": report_id,
            "page_number": page_num,
            "section_type": section_type,
            "entity_type": "PREGAO",
            "raw_value": val,
            "normalized_value": num,
            "cnpj_root": None,
            "entity_name": None,
            "canonical_name": None,
            "entity_role": role,
            "infraction_category": cat,
            "bracc_trail_group": trail,
            "is_negated": 1 if is_neg else 0,
            "monetary_amount_brl": parse_monetary_amount(ctx) or 0.0,
            "confidence_score": 0.95,
            "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
            "source_origin": "PAGE_TEXT",
        })

    # 5. Contrato
    for m in RE_CONTRATO.finditer(text):
        val = re.sub(r"\s+", " ", m.group(0)).strip()
        num = m.group("num")
        ctx = text[max(0, m.start() - 120): min(len(text), m.end() + 120)]
        role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
        entities.append({
            "report_id": report_id,
            "page_number": page_num,
            "section_type": section_type,
            "entity_type": "CONTRATO",
            "raw_value": val,
            "normalized_value": num,
            "cnpj_root": None,
            "entity_name": None,
            "canonical_name": None,
            "entity_role": role,
            "infraction_category": cat,
            "bracc_trail_group": trail,
            "is_negated": 1 if is_neg else 0,
            "monetary_amount_brl": parse_monetary_amount(ctx) or 0.0,
            "confidence_score": 0.95,
            "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
            "source_origin": "PAGE_TEXT",
        })

    # 6. Convênio
    for m in RE_CONVENIO.finditer(text):
        val = re.sub(r"\s+", " ", m.group(0)).strip()
        num = m.group("num")
        ctx = text[max(0, m.start() - 120): min(len(text), m.end() + 120)]
        role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
        entities.append({
            "report_id": report_id,
            "page_number": page_num,
            "section_type": section_type,
            "entity_type": "CONVENIO",
            "raw_value": val,
            "normalized_value": num,
            "cnpj_root": None,
            "entity_name": None,
            "canonical_name": None,
            "entity_role": role,
            "infraction_category": cat,
            "bracc_trail_group": trail,
            "is_negated": 1 if is_neg else 0,
            "monetary_amount_brl": parse_monetary_amount(ctx) or 0.0,
            "confidence_score": 0.95,
            "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
            "source_origin": "PAGE_TEXT",
        })

    # 7. Companies by suffix (LTDA, S/A, etc.) and Prefix (Irmandade, Instituto, etc.)
    for m in RE_COMPANY_BY_SUFFIX.finditer(text):
        full_co = clean_company_raw_name(m.group(0).strip())
        if len(full_co) < 4:
            continue
        canon = canonicalize_company_name(full_co)
        if not canon or len(canon) < 3:
            continue
        ctx = text[max(0, m.start() - 150): min(len(text), m.end() + 150)]
        role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
        entities.append({
            "report_id": report_id,
            "page_number": page_num,
            "section_type": section_type,
            "entity_type": "RAZAO_SOCIAL",
            "raw_value": full_co,
            "normalized_value": canon,
            "cnpj_root": None,
            "entity_name": full_co,
            "canonical_name": canon,
            "entity_role": role,
            "infraction_category": cat,
            "bracc_trail_group": trail,
            "is_negated": 1 if is_neg else 0,
            "monetary_amount_brl": parse_monetary_amount(ctx) or 0.0,
            "confidence_score": 0.90,
            "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
            "source_origin": "PAGE_TEXT",
        })

    for m in RE_COMPANY_BY_PREFIX.finditer(text):
        full_co = clean_company_raw_name(m.group(0).strip())
        if len(full_co) < 4:
            continue
        canon = canonicalize_company_name(full_co)
        if not canon or len(canon) < 3:
            continue
        ctx = text[max(0, m.start() - 150): min(len(text), m.end() + 150)]
        role, cat, trail, is_neg = classify_context_forensic(ctx, section_type)
        entities.append({
            "report_id": report_id,
            "page_number": page_num,
            "section_type": section_type,
            "entity_type": "RAZAO_SOCIAL",
            "raw_value": full_co,
            "normalized_value": canon,
            "cnpj_root": None,
            "entity_name": full_co,
            "canonical_name": canon,
            "entity_role": role,
            "infraction_category": cat,
            "bracc_trail_group": trail,
            "is_negated": 1 if is_neg else 0,
            "monetary_amount_brl": parse_monetary_amount(ctx) or 0.0,
            "confidence_score": 0.90,
            "context_snippet": re.sub(r"\s+", " ", ctx).strip()[:250],
            "source_origin": "PAGE_TEXT",
        })

    return entities


def parse_pdf_to_payload(
    report_id: int,
    pdf_path: str | Path,
    report_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Pure CPU/file PDF extraction pipeline (no SQLite connection).
    Returns a plain picklable dict payload suitable for multiprocessing workers.
    """
    pdf_file = Path(pdf_path)
    if not pdf_file.exists():
        raise FileNotFoundError(f"PDF file not found: {pdf_path}")

    file_bytes = pdf_file.read_bytes()
    file_sha256 = hashlib.sha256(file_bytes).hexdigest()
    file_size_bytes = len(file_bytes)

    meta = dict(report_meta) if report_meta else {}
    report_title = meta.get("title") or f"Relatório {report_id}"
    audited_unit = meta.get("audited_unit") or ""
    locality = meta.get("locality") or ""

    parsed_pages: List[Dict[str, Any]] = []
    extracted_tables: List[Dict[str, Any]] = []
    all_page_entities: List[Dict[str, Any]] = []

    scanned_pages_count = 0
    ocr_applied = 0
    max_damage_brl = 0.0
    cites_alice = 0
    current_section = "CAPA"

    doc = fitz.open(str(pdf_file))
    try:
        total_pages = len(doc)
        doc_toc = doc.get_toc()

        for p_idx in range(total_pages):
            page_num = p_idx + 1
            page = doc[p_idx]

            try:
                textpage = page.get_textpage()
                page_text = page.get_text("text", textpage=textpage) or ""
            except Exception:
                textpage = None
                page_text = page.get_text("text") or ""
            char_count = len(page_text.strip())
            image_list = page.get_images()
            image_count = len(image_list)

            is_scanned = 1 if is_scanned_page(char_count, image_count) else 0
            ocr_source = "NATIVE"

            if is_scanned:
                scanned_pages_count += 1
                try:
                    xref = image_list[0][0]
                    img_data = doc.extract_image(xref)
                    ocr_text, source = perform_ocr_on_image(img_data["image"])
                    if ocr_text:
                        page_text = ocr_text
                        char_count = len(ocr_text)
                        ocr_source = source
                        ocr_applied = 1
                except Exception:
                    pass

            if not cites_alice and re.search(r"\bALICE\b", page_text):
                cites_alice = 1

            is_toc = 1 if detect_toc_page(page_text, page_num, doc_toc) else 0
            section_type = classify_page_section(
                page_text, page_num, total_pages, prev_section=current_section, is_toc=bool(is_toc)
            )
            current_section = section_type

            # Extract tables reusing cached page_text & textpage
            page_tables = extract_tables_from_fitz_page(
                page, page_num, page_text=page_text, textpage=textpage
            )
            table_count_on_page = len(page_tables)
            for pt in page_tables:
                extracted_tables.append(pt)
                if pt["sum_monetary_brl"] > max_damage_brl:
                    max_damage_brl = pt["sum_monetary_brl"]

            mentions_table = 1 if (not is_toc and RE_TABLE_MENTION.search(page_text)) else 0

            parsed_pages.append({
                "report_id": report_id,
                "page_number": page_num,
                "section_type": section_type,
                "is_toc_page": is_toc,
                "char_count": char_count,
                "image_count": image_count,
                "table_count": table_count_on_page,
                "mentions_table_in_text": mentions_table,
                "is_scanned": is_scanned,
                "ocr_source": ocr_source,
                "page_text": page_text,
            })

            page_entities = extract_entities_from_page_text(page_text, page_num, section_type, report_id)
            all_page_entities.extend(page_entities)
    finally:
        doc.close()

    # Level 4: Multi-page table stitching
    merged_tables = merge_multipage_tables(extracted_tables)
    for t in merged_tables:
        t["headers_json"] = json.dumps(t["headers"], ensure_ascii=False)
        t["rows_json"] = json.dumps(t["rows"], ensure_ascii=False)

    # Level 5: Palantir-style Entity Resolution (links CNPJ <-> Razão Social across tables & prose)
    resolved_entities = resolve_and_enrich_report_entities(
        all_page_entities, merged_tables, parsed_pages, report_id
    )

    has_confirmed_irregularity = 0
    for ent in resolved_entities:
        if ent["entity_role"] == "ALVO_ACHADO" and not ent["is_negated"]:
            has_confirmed_irregularity = 1
        if (ent.get("monetary_amount_brl") or 0.0) > max_damage_brl:
            max_damage_brl = ent["monetary_amount_brl"]

    # Level 3: Segment continuous sections, transcribe to clean Markdown, and generate embeddings
    repeated_boilerplate = detect_repeated_boilerplate_lines(parsed_pages)
    tables_by_page: Dict[int, List[Dict[str, Any]]] = {}
    for t in merged_tables:
        tables_by_page.setdefault(t["page_number"], []).append(t)

    for p in parsed_pages:
        p["clean_md"] = clean_page_text_to_markdown(
            p["page_text"], repeated_boilerplate, tables_by_page.get(p["page_number"], [])
        )

    sections = segment_report_sections(parsed_pages)
    page_md_map = {p["page_number"]: p.pop("clean_md", "") for p in parsed_pages}
    section_embeddings: List[Optional[Dict[str, Any]]] = []
    for sec in sections:
        sec_md_chunks = [
            page_md_map.get(pn, "")
            for pn in range(sec["page_start"], sec["page_end"] + 1)
            if page_md_map.get(pn, "")
        ]
        sec["clean_markdown"] = "\n\n".join(sec_md_chunks).strip()

        chunk_text = (sec["clean_markdown"] or sec["content_text"])[:1500]
        if chunk_text.strip():
            emb_vec = generate_embedding(chunk_text)
            blob = vector_to_blob(emb_vec)
            section_embeddings.append({"chunk_text": chunk_text, "vector_blob": blob})
        else:
            section_embeddings.append(None)

    inferred_uf = (
        meta.get("uf") if meta.get("uf") else None
    ) or extract_uf_from_pages(parsed_pages, title=report_title, locality=locality)

    md_meta = dict(meta)
    md_meta.setdefault("id", report_id)
    md_meta.setdefault("title", report_title)
    md_meta.setdefault("audited_unit", audited_unit)
    if inferred_uf:
        md_meta["uf"] = inferred_uf
    md_meta["page_count"] = total_pages
    full_markdown = build_full_report_markdown(md_meta, sections, resolved_entities)

    return {
        "report_id": report_id,
        "pdf_path": str(pdf_file),
        "file_sha256": file_sha256,
        "file_size_bytes": file_size_bytes,
        "page_count": total_pages,
        "scanned_page_count": scanned_pages_count,
        "ocr_applied": ocr_applied,
        "cites_alice": cites_alice,
        "has_confirmed_irregularity": has_confirmed_irregularity,
        "max_damage_brl": round(max_damage_brl, 2),
        "inferred_uf": inferred_uf,
        "full_markdown": full_markdown,
        "report_title": report_title,
        "audited_unit": audited_unit,
        "parsed_pages": parsed_pages,
        "merged_tables": merged_tables,
        "resolved_entities": resolved_entities,
        "sections": sections,
        "section_embeddings": section_embeddings,
    }


def persist_parsed_payload(
    conn: sqlite3.Connection,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Persists a pre-parsed payload into the 6 SQLite tables and runs Sanity Auditor.
    Intended to execute on the single SQLite writer connection.
    """
    ensure_schema_migrations(conn)
    cursor = conn.cursor()
    report_id = payload["report_id"]
    pdf_file = Path(payload["pdf_path"])
    report_title = payload["report_title"]
    audited_unit = payload["audited_unit"]

    # Idempotency: clean previous child rows for this report_id.
    # Avoid scanning the unindexed FTS5 virtual table (O(N)) when the report has never been indexed.
    had_prev_fts = bool(
        cursor.execute("SELECT 1 FROM report_pages WHERE report_id = ? LIMIT 1", (report_id,)).fetchone()
        or cursor.execute("SELECT 1 FROM report_tables WHERE report_id = ? LIMIT 1", (report_id,)).fetchone()
        or cursor.execute("SELECT 1 FROM reports WHERE id = ? AND parsed_at IS NOT NULL", (report_id,)).fetchone()
    )
    for table_name in (
        "report_pages",
        "report_sections",
        "report_tables",
        "report_entities",
        "report_embeddings",
    ):
        cursor.execute(f"DELETE FROM {table_name} WHERE report_id = ?", (report_id,))
    if had_prev_fts:
        cursor.execute("DELETE FROM fts_search WHERE report_id = ?", (report_id,))

    parsed_pages = payload["parsed_pages"]
    if parsed_pages:
        cursor.executemany(
            """
            INSERT OR REPLACE INTO report_pages (
                report_id, page_number, section_type, is_toc_page, char_count,
                image_count, table_count, mentions_table_in_text, is_scanned,
                ocr_source, page_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    report_id,
                    p["page_number"],
                    p["section_type"],
                    p["is_toc_page"],
                    p["char_count"],
                    p["image_count"],
                    p["table_count"],
                    p["mentions_table_in_text"],
                    p["is_scanned"],
                    p["ocr_source"],
                    p["page_text"],
                )
                for p in parsed_pages
            ],
        )
        cursor.executemany(
            """
            INSERT INTO fts_search (report_id, page_number, source_type, title, audited_unit, content)
            VALUES (?, ?, 'PAGE', ?, ?, ?)
            """,
            [
                (report_id, p["page_number"], report_title, audited_unit, p["page_text"])
                for p in parsed_pages
            ],
        )

    merged_tables = payload["merged_tables"]
    if merged_tables:
        cursor.executemany(
            """
            INSERT INTO report_tables (
                report_id, page_number, page_end, table_index, extraction_strategy,
                unit_multiplier, caption, row_count, col_count, headers_json,
                rows_json, markdown_table, max_monetary_brl, sum_monetary_brl, has_cnpj
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    report_id,
                    t["page_number"],
                    t["page_end"],
                    t["table_index"],
                    t["extraction_strategy"],
                    t["unit_multiplier"],
                    t["caption"],
                    t["row_count"],
                    t["col_count"],
                    t.get("headers_json") or json.dumps(t["headers"], ensure_ascii=False),
                    t.get("rows_json") or json.dumps(t["rows"], ensure_ascii=False),
                    t.get("markdown_table", ""),
                    t["max_monetary_brl"],
                    t["sum_monetary_brl"],
                    t["has_cnpj"],
                )
                for t in merged_tables
            ],
        )
        table_fts_rows = [
            (report_id, t["page_number"], report_title, audited_unit, t["markdown_table"])
            for t in merged_tables
            if t.get("markdown_table")
        ]
        if table_fts_rows:
            cursor.executemany(
                """
                INSERT INTO fts_search (report_id, page_number, source_type, title, audited_unit, content)
                VALUES (?, ?, 'TABLE', ?, ?, ?)
                """,
                table_fts_rows,
            )

    resolved_entities = payload["resolved_entities"]
    if resolved_entities:
        cursor.executemany(
            """
            INSERT INTO report_entities (
                report_id, page_number, section_type, entity_type, raw_value,
                normalized_value, cnpj_root, entity_name, canonical_name,
                entity_role, infraction_category, bracc_trail_group, is_negated,
                monetary_amount_brl, confidence_score, context_snippet, source_origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    ent["report_id"],
                    ent["page_number"],
                    ent["section_type"],
                    ent["entity_type"],
                    ent["raw_value"],
                    ent["normalized_value"],
                    ent["cnpj_root"],
                    ent["entity_name"],
                    ent["canonical_name"],
                    ent["entity_role"],
                    ent["infraction_category"],
                    ent["bracc_trail_group"],
                    ent["is_negated"],
                    ent["monetary_amount_brl"],
                    ent["confidence_score"],
                    ent["context_snippet"],
                    ent["source_origin"],
                )
                for ent in resolved_entities
            ],
        )

    sections = payload["sections"]
    section_embeddings = payload["section_embeddings"]
    emb_rows: List[tuple] = []
    for idx, sec in enumerate(sections):
        cursor.execute(
            """
            INSERT INTO report_sections (
                report_id, section_order, section_type, section_title,
                page_start, page_end, content_text, clean_markdown, token_estimate
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                sec["section_order"],
                sec["section_type"],
                sec["section_title"],
                sec["page_start"],
                sec["page_end"],
                sec["content_text"],
                sec["clean_markdown"],
                sec["token_estimate"],
            ),
        )
        sec_id = cursor.lastrowid
        emb = section_embeddings[idx] if idx < len(section_embeddings) else None
        if emb:
            emb_rows.append(
                (report_id, sec_id, 1, emb["chunk_text"], EMBEDDING_MODEL_NAME, EMBEDDING_DIM, emb["vector_blob"])
            )

    if emb_rows:
        cursor.executemany(
            """
            INSERT INTO report_embeddings (
                report_id, section_id, chunk_index, chunk_text,
                embedding_model, vector_dim, vector_blob
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            emb_rows,
        )

    # Update Level 1: reports
    cursor.execute(
        """
        UPDATE reports
        SET file_local_path = ?,
            file_sha256 = ?,
            file_size_bytes = ?,
            page_count = ?,
            scanned_page_count = ?,
            ocr_applied = ?,
            cites_alice = ?,
            has_confirmed_irregularity = ?,
            max_damage_brl = ?,
            full_markdown = ?,
            uf = COALESCE(NULLIF(uf, ''), ?),
            status = 'INDEXED',
            error_message = NULL,
            parsed_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (
            str(pdf_file),
            payload["file_sha256"],
            payload["file_size_bytes"],
            payload["page_count"],
            payload["scanned_page_count"],
            payload["ocr_applied"],
            payload["cites_alice"],
            payload["has_confirmed_irregularity"],
            payload["max_damage_brl"],
            payload["full_markdown"],
            payload["inferred_uf"],
            report_id,
        ),
    )
    conn.commit()

    # Step 3: Run Sanity Auditor and Self-Healing
    audit_summary = audit_and_self_heal_report(conn, report_id, pdf_path=pdf_file)

    return {
        "report_id": report_id,
        "page_count": payload["page_count"],
        "tables_count": audit_summary["total_tables"],
        "entities_count": audit_summary["total_entities"],
        "quality_score": audit_summary["quality_score"],
        "self_healed": audit_summary["self_healed"],
    }


def process_pdf_report(
    conn: sqlite3.Connection,
    report_id: int,
    pdf_path: str | Path,
) -> Dict[str, Any]:
    """
    Decomposes an entire CGU PDF report into the 6 SQLite levels + Forensic Markdown:
    Level 1: reports (with full_markdown)
    Level 2: report_pages
    Level 3: report_sections (with clean_markdown)
    Level 4: report_tables (with clip=bbox extraction & markdown_table)
    Level 5: report_entities (with Palantir-style CNPJ <-> Razão Social resolution)
    Level 6: report_embeddings + fts_search
    """
    ensure_schema_migrations(conn)
    rep_row = conn.execute(
        "SELECT id, external_number, title, audited_unit, uf, published_date, executive_summary, locality "
        "FROM reports WHERE id = ?",
        (report_id,),
    ).fetchone()
    report_meta = dict(rep_row) if rep_row else None
    payload = parse_pdf_to_payload(report_id, pdf_path, report_meta=report_meta)
    return persist_parsed_payload(conn, payload)
