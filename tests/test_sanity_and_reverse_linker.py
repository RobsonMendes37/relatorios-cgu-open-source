"""Tests for Sanity Auditor (self-healing) and Reverse Linker."""

import sqlite3
import pytest
from src.cgu_lakehouse.database.db import init_db
from src.cgu_lakehouse.parsers.sanity_auditor import audit_and_self_heal_report
from src.cgu_lakehouse.parsers.reverse_linker import run_reverse_entity_linking


@pytest.fixture
def in_memory_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def test_sanity_auditor_phantom_table_recovery(in_memory_db):
    conn = in_memory_db
    cursor = conn.cursor()

    # 1. Insert master report
    cursor.execute(
        """
        INSERT INTO reports (id, title, pdf_url, file_format, status)
        VALUES (101, 'Relatório de Auditoria 101', 'http://eaud.cgu.gov.br/download/101', 'PDF', 'DOWNLOADED')
        """
    )

    # 2. Insert page citing 'Tabela 1' with tabular text but table_count = 0
    page_text = """
    Conforme detalhado na Tabela 1 a seguir:
    Item     Descrição do Serviço          Valor Total
    01       Manutenção Predial Bloco A     150.000,00
    02       Reforma Elétrica Bloco B       350.000,00
    Verificou-se atraso no cronograma físico.
    """
    cursor.execute(
        """
        INSERT INTO report_pages (report_id, page_number, section_type, table_count, mentions_table_in_text, page_text)
        VALUES (101, 3, 'RESULTADOS_EXAMES', 0, 1, ?)
        """,
        (page_text,),
    )
    conn.commit()

    # 3. Run sanity auditor
    result = audit_and_self_heal_report(conn, 101)

    assert result["self_healed"] == 1
    assert result["total_tables"] >= 1
    assert result["quality_score"] == 100

    # Verify table was inserted into report_tables
    tables = cursor.execute("SELECT * FROM report_tables WHERE report_id = 101").fetchall()
    assert len(tables) == 1
    assert tables[0]["extraction_strategy"] == "WHITESPACE_FALLBACK"
    assert tables[0]["row_count"] == 2


def test_reverse_entity_linker_matching(in_memory_db):
    conn = in_memory_db
    cursor = conn.cursor()

    # 1. Insert master report
    cursor.execute(
        """
        INSERT INTO reports (id, title, pdf_url, file_format, status)
        VALUES (202, 'Relatório de Auditoria 202', 'http://eaud.cgu.gov.br/download/202', 'PDF', 'DOWNLOADED')
        """
    )

    # 2. Insert into FTS5 index where the auditor wrote just 'Delta Construcoes e Engenharia' without CNPJ or LTDA
    fts_content = """
    A fiscalização identificou sobrepreço no contrato firmado com a Delta Construcoes e Engenharia
    referente ao lote 2 da pavimentação da rodovia.
    """
    cursor.execute(
        """
        INSERT INTO fts_search (report_id, page_number, source_type, title, audited_unit, content)
        VALUES (202, 5, 'PAGE', 'Relatório de Auditoria 202', 'DNIT', ?)
        """,
        (fts_content,),
    )
    conn.commit()

    # 3. BR-ACC vendor dictionary containing the canonical business
    bracc_vendors = [
        {"cnpj": "12.345.678/0001-90", "name": "DELTA CONSTRUÇÕES E ENGENHARIA LTDA"}
    ]

    new_links = run_reverse_entity_linking(conn, bracc_vendors)
    assert new_links == 1

    # Verify entity is linked
    linked = cursor.execute(
        "SELECT * FROM report_entities WHERE report_id = 202"
    ).fetchall()
    assert len(linked) == 1
    assert linked[0]["normalized_value"] == "12345678000190"
    assert linked[0]["cnpj_root"] == "12345678"
    assert linked[0]["source_origin"] == "REVERSE_BRACC_LINK"
    assert linked[0]["infraction_category"] == "SUPERFATURAMENTO_SOBREPRECO"
