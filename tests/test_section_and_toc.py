"""Tests for section and TOC detection."""

from src.cgu_lakehouse.parsers.section_detector import (
    detect_toc_page,
    classify_page_section,
    segment_report_sections,
)


def test_toc_page_detection_with_dot_leaders():
    toc_text = """
    SUMÁRIO
    1. INTRODUÇÃO ........................................ 3
    2. RESULTADOS DOS EXAMES ............................ 7
    3. MANIFESTAÇÃO DOS GESTORES ........................ 25
    4. CONCLUSÃO ........................................ 30
    """
    is_toc = detect_toc_page(toc_text, page_num=2)
    assert is_toc is True

    sec_type = classify_page_section(toc_text, page_num=2, total_pages=35, is_toc=is_toc)
    assert sec_type == "SUMARIO"


def test_cover_page_detection():
    cover_text = """
    MINISTÉRIO DA TRANSPARÊNCIA E CONTROLADORIA-GERAL DA UNIÃO
    Relatório de Avaliação dos Resultados da Gestão nº 1761640
    Unidade Auditada: Universidade Federal do Triângulo Mineiro
    Exercício: 2024
    """
    is_toc = detect_toc_page(cover_text, page_num=1)
    assert is_toc is False
    sec_type = classify_page_section(cover_text, page_num=1, total_pages=15, is_toc=is_toc)
    assert sec_type == "CAPA"


def test_exam_section_detection():
    exam_text = """
    2. RESULTADOS DOS EXAMES
    Constatação 1: Pagamento por serviços de engenharia sem a devida comprovação fiscal.
    Durante a fiscalização in loco nas obras do Bloco B...
    """
    is_toc = detect_toc_page(exam_text, page_num=7)
    assert is_toc is False
    sec_type = classify_page_section(exam_text, page_num=7, total_pages=20, is_toc=is_toc)
    assert sec_type == "RESULTADOS_EXAMES"


def test_segment_report_sections():
    pages = [
        {"page_number": 1, "section_type": "CAPA", "page_text": "Capa do Relatório"},
        {"page_number": 2, "section_type": "SUMARIO", "page_text": "Sumário ... 3"},
        {"page_number": 3, "section_type": "INTRODUCAO", "page_text": "Introdução texto"},
        {"page_number": 4, "section_type": "RESULTADOS_EXAMES", "page_text": "Exames página 4"},
        {"page_number": 5, "section_type": "RESULTADOS_EXAMES", "page_text": "Exames página 5"},
        {"page_number": 6, "section_type": "CONCLUSAO", "page_text": "Conclusão final"},
    ]
    sections = segment_report_sections(pages)
    assert len(sections) == 5
    # Check continuous section for RESULTADOS_EXAMES
    exam_sec = [s for s in sections if s["section_type"] == "RESULTADOS_EXAMES"][0]
    assert exam_sec["page_start"] == 4
    assert exam_sec["page_end"] == 5
    assert "Exames página 4" in exam_sec["content_text"]
    assert "Exames página 5" in exam_sec["content_text"]
