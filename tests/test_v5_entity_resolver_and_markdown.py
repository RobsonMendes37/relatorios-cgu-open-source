"""Tests for v5.0 Big-Tech upgrades: Entity Resolution, Multi-line Companies, TOC Immunity, None-header tables, and Forensic Markdown."""

import io
import pickle
import zipfile
import pytest
import fitz

from src.cgu_lakehouse.database.db import get_connection, init_db
from src.cgu_lakehouse.crawler import eaud_crawler
from src.cgu_lakehouse.parsers.validators import (
    RE_COMPANY_BY_SUFFIX,
    RE_COMPANY_BY_PREFIX,
    RE_CNPJ_RAW,
    clean_company_raw_name,
    canonicalize_company_name,
    extract_cnpj_info,
    classify_context_forensic,
)
from src.cgu_lakehouse.parsers.pdf_extractor import (
    extract_uf_from_pages,
    extract_entities_from_page_text,
    parse_pdf_to_payload,
    persist_parsed_payload,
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


def test_cnpj_dot_typo_and_same_cell_vendor_resolution():
    """Handles CGU dot-instead-of-slash CNPJ typo and extracts full vendor names before '(CNPJ: ...)' in same cell."""
    # Dot typo
    assert RE_CNPJ_RAW.search("27.590.159.0001-60") is not None
    st, digs, root, _ = extract_cnpj_info("27.590.159.0001-60")
    assert st == "CNPJ"
    assert digs == "27590159000160"

    extracted_tables = [
        {
            "page_number": 22,
            "caption": "Quadro nº 01",
            "headers": ["Beneficiário", "Data", "Valor", "Observações"],
            "rows": [
                ["C. R. Wince Agência de Viagens (CNPJ: 27.590.159.0001-60)", "08.05.2024", "2.614,93", "Pagamento via PIX"],
                ["Rafael Boreli Advogados (CNPJ: 41.278.034/0001-20)", "14.06.2024", "95.000,00", "Sem contrato"],
                ["Luciano dos Santos Santana Sociedade Individual de Advocacia (CNPJ: 30.837.799/0001-36)", "07.07.2023", "11.625,12", "Sem contrato"],
            ],
            "unit_multiplier": 1.0,
        }
    ]
    parsed_pages = [{"page_number": 22, "section_type": "RESULTADOS_EXAMES", "page_text": ""}]
    resolved = resolve_and_enrich_report_entities([], extracted_tables, parsed_pages, report_id=1997552)
    by_cnpj = {r["normalized_value"]: r["entity_name"] for r in resolved}

    assert by_cnpj["27590159000160"] == "C. R. Wince Agência de Viagens"
    assert by_cnpj["41278034000120"] == "Rafael Boreli Advogados"
    assert by_cnpj["30837799000136"] == "Luciano dos Santos Santana Sociedade Individual de Advocacia"


def test_public_organ_filtering_and_prose_proximity_no_bleed():
    """Public organs are excluded from RAZAO_SOCIAL, and prose CNPJ links to the closest local company rather than previous paragraph."""
    assert clean_company_raw_name("Instituto Federal de Educação") == ""
    assert clean_company_raw_name("Fundação Universidade Federal do Amapá") == ""
    assert clean_company_raw_name("Instituto Nacional do Seguro Social") == ""
    assert clean_company_raw_name("Fundação Estadual de Planejamento Metropolitano") == ""
    assert clean_company_raw_name("Irmandade da Santa Casa de Andradina") == "Irmandade da Santa Casa de Andradina"

    p_text = (
        "Foram realizados pagamentos a empresas de transporte como Viação Rocio Ltda. "
        "Em 10.09.2024 foi apresentado relatório elaborado pela empresa "
        "Azevedo Auditores Independentes (CNPJ: 59.764.126/0002-66)."
    )
    ents = extract_entities_from_page_text(p_text, page_num=23, section_type="RESULTADOS_EXAMES", report_id=999)
    resolved = resolve_and_enrich_report_entities(
        ents, [], [{"page_number": 23, "section_type": "RESULTADOS_EXAMES", "page_text": p_text}], report_id=999
    )
    c_rows = [r for r in resolved if r["normalized_value"] == "59764126000266"]
    assert len(c_rows) == 1
    assert c_rows[0]["entity_name"] == "Azevedo Auditores Independentes"


def test_extract_uf_from_cover_pages():
    """Extracts UF from Município/UF on cover/intro pages when API metadata lacks it."""
    pages = [
        {"page_number": 1, "page_text": "RELATÓRIO DE AVALIAÇÃO\nBelo Horizonte/MG"},
        {"page_number": 2, "page_text": "Órgão: Sesi\nMunicípio/UF: Belo Horizonte/MG"},
    ]
    assert extract_uf_from_pages(pages) == "MG"


def test_refined_typologies_and_trailing_noise():
    """ALICE methodology mention alone is CONTEXTO_GERAL; capital social inadequado is ALVO_ACHADO; CT prefix and prose noise stripped."""
    role1, cat1, _, _ = classify_context_forensic("Avaliação conforme metodologia do sistema ALICE, sem situações de risco.")
    assert role1 == "CONTEXTO_GERAL"

    role2, cat2, trail2, _ = classify_context_forensic("Empresa participante com composição inadequada de capital social.")
    assert role2 == "ALVO_ACHADO"
    assert cat2 == "IRREGULARIDADE_FISCAL_TRABALHISTA"
    assert trail2 == "TRILHA_HABILITACAO_FISCAL"

    assert clean_company_raw_name("CT nº 100/13 – Consórcio ETE UNA Belém") == "Consórcio ETE UNA Belém"
    assert clean_company_raw_name("participação de duas empresas") == ""


def test_v52_eireli_noise_and_no_cross_cnpj_bleed():
    """EIRELI legal-type phrase is discarded as noise and earlier CNPJ company does not bleed onto later CNPJs."""
    assert clean_company_raw_name("EMPRESA INDIVIDUAL DE RESPONSABILIDADE LIMITADA") == ""
    assert clean_company_raw_name("Individual de Responsabilidade Limitada") == ""

    p_text1 = (
        "Foi contratada a empresa ALFA ENGENHARIA LTDA, CNPJ 12.345.678/0001-95, "
        "tendo ocorrido subcontratação irregular para a firma sem identificação, CNPJ 59.764.126/0002-66."
    )
    ents1 = extract_entities_from_page_text(p_text1, 4, "RESULTADOS_EXAMES", 8801)
    res1 = resolve_and_enrich_report_entities(
        ents1, [], [{"page_number": 4, "section_type": "RESULTADOS_EXAMES", "page_text": p_text1}], report_id=8801
    )
    c1 = next(r for r in res1 if r["normalized_value"] == "12345678000195")
    c2 = next(r for r in res1 if r["normalized_value"] == "59764126000266")
    assert c1["entity_name"] == "ALFA ENGENHARIA LTDA"
    assert c2["entity_name"] != "ALFA ENGENHARIA LTDA"

    p_text2 = (
        "A empresa ALFA ENGENHARIA LTDA, CNPJ 12.345.678/0001-95, "
        "e BETA AUDITORES LTDA, CNPJ 59.764.126/0002-66, participaram do certame."
    )
    ents2 = extract_entities_from_page_text(p_text2, 5, "RESULTADOS_EXAMES", 8802)
    res2 = resolve_and_enrich_report_entities(
        ents2, [], [{"page_number": 5, "section_type": "RESULTADOS_EXAMES", "page_text": p_text2}], report_id=8802
    )
    c2_a = next(r for r in res2 if r["normalized_value"] == "12345678000195")
    c2_b = next(r for r in res2 if r["normalized_value"] == "59764126000266")
    assert c2_a["entity_name"] == "ALFA ENGENHARIA LTDA"
    assert c2_b["entity_name"] == "BETA AUDITORES LTDA"


def test_v52_direct_uppercase_name_before_cnpj_and_title_uf():
    """Handles 2017 RDE direct uppercase company name before CNPJ and UF state names without 'para' false positives."""
    p_text = (
        "O ajuste foi firmado com ARAÚJO PONTES ENGENHARIA E ARQUITETURA LTDA, "
        "CNPJ 01.664.506/0001-68, para execução da obra."
    )
    ents = extract_entities_from_page_text(p_text, 2, "RESULTADOS_EXAMES", 8803)
    res = resolve_and_enrich_report_entities(
        ents, [], [{"page_number": 2, "section_type": "RESULTADOS_EXAMES", "page_text": p_text}], report_id=8803
    )
    c_row = next(r for r in res if r["normalized_value"] == "01664506000168")
    assert c_row["entity_name"] == "ARAÚJO PONTES ENGENHARIA E ARQUITETURA LTDA"

    assert extract_uf_from_pages(
        [{"page_number": 1, "page_text": "Unidade da Federação: Pernambuco\nAvaliação para melhoria"}]
    ) == "PE"
    assert extract_uf_from_pages(
        [{"page_number": 1, "page_text": "Auditoria para verificar compras"}],
        title="Avaliação no Estado de Minas Gerais",
    ) == "MG"
    assert extract_uf_from_pages(
        [{"page_number": 1, "page_text": "Relatório para o Ministério"}],
        title="Avaliação para o programa federal",
    ) is None


def test_v52_download_zip_and_magic_validation(tmp_path, monkeypatch):
    """Retries on 429, unpacks ZIP-wrapped %PDF atomically, and rejects HTML error payloads."""
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("relatorio_cgu.pdf", b"%PDF-1.4\n%fake-cgu-body\n%%EOF")
    zip_payload = zip_buf.getvalue()

    class _FakeResp:
        def __init__(self, status_code, content, headers=None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                import requests as _req
                err = _req.HTTPError(f"HTTP {self.status_code}")
                err.response = self
                raise err

    class _FakeSession:
        def __init__(self, responses):
            self._responses = list(responses)
            self.calls = 0

        def get(self, url, timeout=30):
            resp = self._responses[self.calls]
            self.calls += 1
            return resp

    monkeypatch.setattr(eaud_crawler.time, "sleep", lambda _s: None)

    sess_ok = _FakeSession([
        _FakeResp(429, b"rate limited", headers={"Retry-After": "1"}),
        _FakeResp(200, zip_payload),
    ])
    monkeypatch.setattr(eaud_crawler, "_get_session", lambda: sess_ok)

    out_pdf = eaud_crawler.download_report_file(12345, output_dir=tmp_path, retries=3)
    assert out_pdf == tmp_path / "12345.pdf"
    assert out_pdf.exists()
    assert out_pdf.read_bytes().startswith(b"%PDF-1.4")
    assert sess_ok.calls == 2
    assert list(tmp_path.glob("*.tmp")) == []

    sess_bad = _FakeSession([_FakeResp(200, b"<html><body>Erro 500</body></html>")])
    monkeypatch.setattr(eaud_crawler, "_get_session", lambda: sess_bad)

    with pytest.raises(ValueError):
        eaud_crawler.download_report_file(99999, output_dir=tmp_path, retries=1)
    assert not (tmp_path / "99999.pdf").exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_v52_parse_payload_and_persist_roundtrip(tmp_path):
    """Pure parse_pdf_to_payload produces picklable data that persist_parsed_payload writes atomically."""
    db_path = tmp_path / "roundtrip.db"
    init_db(db_path=db_path)

    conn = get_connection(db_path)
    conn.execute(
        """
        INSERT INTO reports (id, external_number, title, audited_unit, pdf_url, status)
        VALUES (990001, '990001', 'Relatório de Apuração Recife', 'Prefeitura Teste', 'https://example.org/990001', 'DOWNLOADED')
        """
    )
    conn.commit()
    conn.close()

    pdf_path = tmp_path / "990001.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (50, 72),
        "RELATÓRIO DE APURAÇÃO\n"
        "Município/UF: Recife/PE\n"
        "Constatação de sobrepreço pela empresa ALFA ENGENHARIA LTDA, "
        "CNPJ 12.345.678/0001-95, no valor de R$ 150.000,00.",
    )
    doc.save(str(pdf_path))
    doc.close()

    payload = parse_pdf_to_payload(
        990001,
        pdf_path,
        report_meta={
            "id": 990001,
            "external_number": "990001",
            "title": "Relatório de Apuração Recife",
            "audited_unit": "Prefeitura Teste",
            "uf": None,
            "published_date": "2024-05-01",
            "executive_summary": None,
            "locality": "Recife/PE",
        },
    )
    roundtrip_payload = pickle.loads(pickle.dumps(payload))
    assert roundtrip_payload["report_id"] == 990001
    assert roundtrip_payload["inferred_uf"] == "PE"

    writer_conn = get_connection(db_path)
    try:
        res = persist_parsed_payload(writer_conn, roundtrip_payload)
        assert res["report_id"] == 990001
        assert res["page_count"] == 1
        assert res["quality_score"] >= 80

        rep = writer_conn.execute(
            "SELECT status, uf, has_confirmed_irregularity FROM reports WHERE id = 990001"
        ).fetchone()
        assert rep["status"] == "INDEXED"
        assert rep["uf"] == "PE"
        assert rep["has_confirmed_irregularity"] == 1

        ent = writer_conn.execute(
            "SELECT entity_name, entity_role FROM report_entities "
            "WHERE report_id = 990001 AND normalized_value = '12345678000195'"
        ).fetchone()
        assert ent is not None
        assert ent["entity_name"] == "ALFA ENGENHARIA LTDA"
        assert ent["entity_role"] == "ALVO_ACHADO"

        fts_cnt = writer_conn.execute(
            "SELECT COUNT(*) FROM fts_search WHERE report_id = 990001"
        ).fetchone()[0]
        assert fts_cnt >= 1
    finally:
        writer_conn.close()
