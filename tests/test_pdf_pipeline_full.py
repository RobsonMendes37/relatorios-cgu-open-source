"""Full end-to-end PDF pipeline decomposition test across 8 SQLite tables."""

import sqlite3
import pytest
from pathlib import Path
import fitz  # PyMuPDF

from src.cgu_lakehouse.database.db import init_db
from src.cgu_lakehouse.parsers.pdf_extractor import process_pdf_report


@pytest.fixture
def sample_pdf(tmp_path: Path) -> Path:
    """Creates a synthetic multi-page CGU audit report PDF."""
    pdf_path = tmp_path / "cgu_sample_audit.pdf"
    doc = fitz.open()

    # Page 1: CAPA
    p1 = doc.new_page()
    p1.insert_text(
        (50, 70),
        "MINISTÉRIO DA TRANSPARÊNCIA E CONTROLADORIA-GERAL DA UNIÃO\n"
        "RELATÓRIO DE AUDITORIA Nº 1761640\n"
        "Unidade Auditada: Universidade Federal de Teste\n"
        "Exercício: 2024\n",
        fontsize=12,
    )

    # Page 2: SUMÁRIO
    p2 = doc.new_page()
    p2.insert_text(
        (50, 70),
        "SUMÁRIO\n"
        "1. INTRODUÇÃO .................................................... 3\n"
        "2. RESULTADOS DOS EXAMES ........................................ 4\n"
        "3. CONCLUSÃO .................................................... 5\n",
        fontsize=11,
    )

    # Page 3: INTRODUÇÃO
    p3 = doc.new_page()
    p3.insert_text(
        (50, 70),
        "1. INTRODUÇÃO\n"
        "O presente trabalho de auditoria teve como escopo a fiscalização dos contratos\n"
        "de manutenção predial e fornecimento de insumos laboratoriais.\n",
        fontsize=11,
    )

    # Page 4: RESULTADOS DOS EXAMES
    p4 = doc.new_page()
    p4.insert_text(
        (50, 70),
        "2. RESULTADOS DOS EXAMES\n"
        "Constatação 1: Sobrepreço no Pregão Eletrônico 90.019/2024.\n"
        "A empresa BETA ENGENHARIA LTDA, inscrita no CNPJ 00.000.000/0001-91,\n"
        "foi favorecida em contratação emergencial no valor de R$ 30 milhões.\n"
        "Identificou-se sobrepreço estimado em R$ 420,5 mil no Contrato nº 15/2024.\n"
        "Tabela 1 - Demonstrativo dos Valores Contratados e Pagos\n"
        "Item     Descrição             Valor Total\n"
        "01       Manutenção Elétrica    150.000,00\n"
        "02       Reforma Hidráulica     270.500,00\n",
        fontsize=11,
    )

    # Page 5: CONCLUSÃO
    p5 = doc.new_page()
    p5.insert_text(
        (50, 70),
        "3. CONCLUSÃO\n"
        "Recomenda-se a instauração de Tomada de Contas Especial para apuração do dano.\n",
        fontsize=11,
    )

    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


def test_full_pipeline_decomposition(sample_pdf: Path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)

    # Insert initial master report row
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO reports (id, external_number, title, audited_unit, pdf_url, status)
        VALUES (1761640, '1761640', 'Relatório de Auditoria 1761640', 'Universidade Federal de Teste', 'http://eaud.cgu.gov.br/download/1761640', 'DISCOVERED')
        """
    )
    conn.commit()

    # Execute complete decomposition
    res = process_pdf_report(conn, 1761640, sample_pdf)

    assert res["page_count"] == 5
    assert res["quality_score"] >= 80

    # 1. reports table check
    rep = cursor.execute("SELECT * FROM reports WHERE id = 1761640").fetchone()
    assert rep["status"] == "INDEXED"
    assert rep["page_count"] == 5
    assert rep["file_size_bytes"] > 0
    assert rep["file_sha256"] is not None

    # 2. report_pages check
    pages = cursor.execute("SELECT * FROM report_pages WHERE report_id = 1761640 ORDER BY page_number").fetchall()
    assert len(pages) == 5
    assert pages[0]["section_type"] == "CAPA"
    assert pages[1]["section_type"] == "SUMARIO"
    assert pages[1]["is_toc_page"] == 1
    assert pages[3]["section_type"] == "RESULTADOS_EXAMES"

    # 3. report_sections check
    sections = cursor.execute("SELECT * FROM report_sections WHERE report_id = 1761640").fetchall()
    assert len(sections) >= 4

    # 4. report_tables check (Recovered via self-healing/whitespace or native)
    tables = cursor.execute("SELECT * FROM report_tables WHERE report_id = 1761640").fetchall()
    assert len(tables) >= 1

    # 5. report_entities check
    entities = cursor.execute("SELECT * FROM report_entities WHERE report_id = 1761640").fetchall()
    assert len(entities) >= 2
    types = [e["entity_type"] for e in entities]
    assert "CNPJ" in types or "RAZAO_SOCIAL" in types

    # Check root CNPJ was properly saved
    cnpj_rows = [e for e in entities if e["entity_type"] == "CNPJ"]
    if cnpj_rows:
        assert cnpj_rows[0]["cnpj_root"] == "00000000"

    # 6. report_embeddings check
    embeddings = cursor.execute("SELECT * FROM report_embeddings WHERE report_id = 1761640").fetchall()
    assert len(embeddings) >= 1

    # 7. fts_search check
    fts_rows = cursor.execute("SELECT * FROM fts_search WHERE fts_search MATCH '\"BETA ENGENHARIA\"'").fetchall()
    assert len(fts_rows) >= 1
