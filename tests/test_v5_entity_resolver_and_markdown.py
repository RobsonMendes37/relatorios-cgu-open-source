"""Tests for v5.0 Big-Tech upgrades: Entity Resolution, Multi-line Companies, TOC Immunity, None-header tables, and Forensic Markdown."""

from src.cgu_lakehouse.parsers.validators import (
    RE_COMPANY_BY_SUFFIX,
    RE_COMPANY_BY_PREFIX,
    clean_company_raw_name,
    canonicalize_company_name,
)
from src.cgu_lakehouse.parsers.section_detector import detect_toc_page, classify_page_section
from src.cgu_lakehouse.parsers.table_extractor import (
    detect_unit_multiplier,
    render_table_as_markdown,
    RE_TABLE_MENTION,
)
from src.cgu_lakehouse.parsers.entity_resolver import resolve_and_enrich_report_entities
from src.cgu_lakehouse.parsers.markdown_transcriber import (
    detect_repeated_boilerplate_lines,
    clean_page_text_to_markdown,
    build_full_report_markdown,
)


def test_toc_immunity_against_indice_de_ocupacao():
    """Pages in the middle of the report mentioning 'Índice de Ocupação' at line start must NEVER be classified as SUMARIO."""
    exam_page_text = """
    RESULTADOS DOS EXAMES
    A Agência apresenta um
    Índice de Ocupação de 11,29 m²/pessoa, que sugere conformidade com o Manual.
    """
    is_toc = detect_toc_page(exam_page_text, page_num=9)
    assert is_toc is False
    sec = classify_page_section(exam_page_text, page_num=9, total_pages=30, prev_section="INTRODUCAO", is_toc=is_toc)
    assert sec == "RESULTADOS_EXAMES"


def test_none_header_resilience_and_markdown_table():
    """Merged cells producing None in headers must not crash detect_unit_multiplier."""
    headers = ["", None, "Valor Contratado (em R$ mil)", None]
    mult = detect_unit_multiplier(headers, "")
    assert mult == 1000.0

    md = render_table_as_markdown(
        ["Item", "Empresa", "CNPJ", "Valor (R$)"],
        [["1.1", "Target Bones e Serigrafia Ltda", "07.849.277/0001-32", "2.868,00"]],
        caption="Tabela 1 - Demonstrativo de Despesas",
    )
    assert "**Tabela 1 - Demonstrativo de Despesas**" in md
    assert "| Item | Empresa | CNPJ | Valor (R$) |" in md
    assert "| 1.1 | Target Bones e Serigrafia Ltda | 07.849.277/0001-32 | 2.868,00 |" in md


def test_multiline_and_prefixed_company_cleaning():
    """Company names wrapped across lines or preceded by section numbers/clauses must be extracted cleanly."""
    t1 = "que resultou na contratação da empresa ABC Sondagens e \nFundações Ltda para o serviço."
    m1 = RE_COMPANY_BY_SUFFIX.search(t1)
    assert m1 is not None
    c1 = clean_company_raw_name(m1.group(0))
    assert c1 == "ABC Sondagens e Fundações Ltda"
    assert canonicalize_company_name(c1) == "abc sondagens e fundacoes"

    t2 = "10.14. Contratos firmados com a empresa Lima & Perim Confecções Ltda"
    m2 = RE_COMPANY_BY_SUFFIX.search(t2)
    assert m2 is not None
    c2 = clean_company_raw_name(m2.group(0))
    assert c2 == "Lima & Perim Confecções Ltda"

    t3 = "Fundação Petros Trecho suprimido por solicitação da Unidade"
    m3 = RE_COMPANY_BY_PREFIX.search(t3)
    assert m3 is not None
    c3 = clean_company_raw_name(m3.group(0))
    assert c3 == "Fundação Petros"


def test_entity_resolver_table_and_prose_cooccurrence():
    """Resolves CNPJ <-> Vendor Name from table rows and propagates across pages."""
    parsed_pages = [
        {"page_number": 4, "section_type": "RESULTADOS_EXAMES", "page_text": "Tabela de pagamentos"},
        {"page_number": 5, "section_type": "RESULTADOS_EXAMES", "page_text": "O CNPJ 00.000.000/0001-91 recebeu valores com sobrepreço."},
    ]
    extracted_tables = [
        {
            "page_number": 4,
            "caption": "Tabela 1 - Pagamentos",
            "headers": ["Item", "Fornecedor", "CNPJ", "Valor (R$)"],
            "rows": [
                ["1.1", "Fortbyte Eletronica", "00.000.000/0001-91", "25.000,00"],
            ],
            "unit_multiplier": 1.0,
        }
    ]
    page_entities = [
        {
            "report_id": 500,
            "page_number": 5,
            "section_type": "RESULTADOS_EXAMES",
            "entity_type": "CNPJ",
            "raw_value": "00.000.000/0001-91",
            "normalized_value": "00000000000191",
            "cnpj_root": "00000000",
            "entity_name": None,
            "canonical_name": None,
            "entity_role": "ALVO_ACHADO",
            "infraction_category": "SUPERFATURAMENTO_SOBREPRECO",
            "bracc_trail_group": "TRILHA_SOBREPRECO_SUPERFATURAMENTO",
            "is_negated": 0,
            "monetary_amount_brl": 0.0,
            "confidence_score": 1.0,
            "context_snippet": "O CNPJ 00.000.000/0001-91 recebeu valores com sobrepreço.",
            "source_origin": "PAGE_TEXT",
        }
    ]

    resolved = resolve_and_enrich_report_entities(page_entities, extracted_tables, parsed_pages, report_id=500)
    assert len(resolved) == 2

    # Both page 4 (from table cell) and page 5 (propagated to prose) must have entity_name='Fortbyte Eletronica'
    for r in resolved:
        assert r["entity_name"] == "Fortbyte Eletronica"
        assert r["canonical_name"] == "fortbyte eletronica"


def test_forensic_markdown_transcription():
    """Verifies boilerplate stripping, paragraph unwrapping, and full Markdown building."""
    pages = [
        {"page_number": i, "page_text": f"Controladoria-Geral da União - SFC\n{i}\nTexto da página {i}."}
        for i in range(1, 6)
    ]
    boilerplate = detect_repeated_boilerplate_lines(pages)
    assert "Controladoria-Geral da União - SFC" in boilerplate

    clean_md = clean_page_text_to_markdown(
        "Controladoria-Geral da União - SFC\n3\n1.1. Constatação de Sobrepreço\nVerificou-se que a contratada exe-\ncutou serviços com valores superiores.",
        boilerplate,
        [],
    )
    assert "Controladoria-Geral da União - SFC" not in clean_md
    assert "### 1.1. Constatação de Sobrepreço" in clean_md
    assert "executou serviços com valores superiores." in clean_md
