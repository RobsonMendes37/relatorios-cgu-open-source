"""Tests for table extraction, multiplier parsing, whitespace fallback, and multi-page stitching."""

from src.cgu_lakehouse.parsers.table_extractor import (
    detect_unit_multiplier,
    analyze_table_cells,
    extract_whitespace_aligned_table,
    merge_multipage_tables,
)


def test_table_multiplier_detection():
    headers_mil = ["Item", "Descrição", "Valor Pago (R$ mil)"]
    assert detect_unit_multiplier(headers_mil) == 1000.0

    headers_milhoes = ["Contrato", "Empresa", "Valor Total em R$ milhões"]
    assert detect_unit_multiplier(headers_milhoes) == 1000000.0

    headers_padrao = ["Código", "Serviço", "Valor (R$)"]
    assert detect_unit_multiplier(headers_padrao) == 1.0


def test_table_cell_analysis_and_cnpj():
    headers = ["Item", "CNPJ", "Valor Pago (R$ mil)"]
    rows = [
        ["1", "00.000.000/0001-91", "250,00"],  # 250 mil -> 250000.0
        ["2", "11.222.333/0001-81", "150,00"],  # 150 mil -> 150000.0
    ]
    max_val, sum_val, has_cnpj = analyze_table_cells(headers, rows, unit_multiplier=1000.0)
    assert has_cnpj == 1
    assert max_val == 250000.0
    assert sum_val == 400000.0


def test_whitespace_aligned_table_fallback():
    text_with_table = """
    Abaixo apresentamos a execução orçamentária dos contratos:
    Contrato        Empresa                        Valor (R$ mil)
    CT-01/2023      Alfa Engenharia Ltda           300,00
    CT-02/2023      Beta Saneamento S/A            700,00
    Totalizando os desembolsos no período.
    """
    table = extract_whitespace_aligned_table(text_with_table)
    assert table is not None
    assert table["row_count"] == 2
    assert table["col_count"] == 3
    assert table["unit_multiplier"] == 1000.0
    assert table["sum_monetary_brl"] == 1000000.0


def test_merge_multipage_tables():
    table_p1 = {
        "page_number": 5,
        "page_end": 5,
        "headers": ["Item", "Descrição", "Valor"],
        "rows": [["1", "Serviço A", "100.000,00"]],
        "col_count": 3,
        "row_count": 1,
        "max_monetary_brl": 100000.0,
        "sum_monetary_brl": 100000.0,
        "has_cnpj": 0,
    }
    table_p2 = {
        "page_number": 6,
        "page_end": 6,
        "headers": ["Item", "Descrição", "Valor"],
        "rows": [["2", "Serviço B", "200.000,00"]],
        "col_count": 3,
        "row_count": 1,
        "max_monetary_brl": 200000.0,
        "sum_monetary_brl": 200000.0,
        "has_cnpj": 0,
    }

    merged = merge_multipage_tables([table_p1, table_p2])
    assert len(merged) == 1
    assert merged[0]["page_number"] == 5
    assert merged[0]["page_end"] == 6
    assert merged[0]["row_count"] == 2
    assert merged[0]["max_monetary_brl"] == 200000.0
    assert merged[0]["sum_monetary_brl"] == 300000.0
