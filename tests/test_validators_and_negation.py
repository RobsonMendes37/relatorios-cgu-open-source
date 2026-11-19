"""Tests for validators, negation detection, multipliers, and entity parsing."""

import pytest
from src.cgu_lakehouse.parsers.validators import (
    is_valid_cnpj,
    extract_cnpj_info,
    is_valid_cpf,
    canonicalize_company_name,
    parse_monetary_amount,
    detect_negation,
    classify_context_forensic,
    RE_CPF_LGPD,
    RE_SEI,
    RE_PREGAO,
    RE_COMPANY_BY_PREFIX,
    RE_COMPANY_BY_SUFFIX,
)


def test_cnpj_modulo11_and_divergent_root():
    # 1. Valid CNPJ (Banco do Brasil: 00.000.000/0001-91)
    status, digits, root, conf = extract_cnpj_info("00.000.000/0001-91")
    assert status == "CNPJ"
    assert digits == "00000000000191"
    assert root == "00000000"
    assert conf == 1.0

    # 2. CNPJ with typing error in the 2 check digits (e.g. 00.000.000/0001-99)
    status_err, digits_err, root_err, conf_err = extract_cnpj_info("00.000.000/0001-99")
    assert status_err == "CNPJ_DIGITO_DIVERGENTE"
    assert digits_err == "00000000000199"
    assert root_err == "00000000"
    assert conf_err == 0.75

    # 3. Invalid CNPJ (e.g. all repeating digits or wrong length)
    status_inv, _, _, _ = extract_cnpj_info("11.111.111/1111-11")
    assert status_inv == "INVALID"


def test_cpf_lgpd_mask():
    sample_text = "O auditor verificou o servidor com CPF ***.456.789-** durante a fiscalização."
    matches = RE_CPF_LGPD.findall(sample_text)
    assert len(matches) == 1
    assert matches[0] == "***.456.789-**"


def test_monetary_multipliers():
    # R$ 30 milhões -> 30000000.0
    assert parse_monetary_amount("Constatou-se dano ao erário de R$ 30 milhões na execução") == 30000000.0
    # R$ 420,5 mil -> 420500.0
    assert parse_monetary_amount("Valor retido: R$ 420,5 mil.") == 420500.0
    # R$ 1.250.000,00 -> 1250000.0
    assert parse_monetary_amount("Total pago: R$ 1.250.000,00 no exercício.") == 1250000.0
    # R$ 2,5 bilhões
    assert parse_monetary_amount("Orçamento previsto: R$ 2,5 bilhões") == 2500000000.0


def test_company_by_prefix_and_suffix():
    # Title Case + Prefix
    text_prefix = "A Irmandade da Santa Casa de Andradina firmou o termo de repasse."
    match_pref = RE_COMPANY_BY_PREFIX.search(text_prefix)
    assert match_pref is not None
    assert "Irmandade da Santa Casa" in match_pref.group(0)

    # Corporate suffix
    text_suffix = "Foi contratada a construtora ENGENHARIA E CONSTRUCOES ALFA LTDA para a obra."
    match_suff = RE_COMPANY_BY_SUFFIX.search(text_suffix)
    assert match_suff is not None
    assert "LTDA" in match_suff.group(0).upper()


def test_contractual_instruments():
    # SEI with space
    text_sei_space = "Processo SEI nº 23147 003319/2024-11 anexado aos autos."
    match_sei = RE_SEI.search(text_sei_space)
    assert match_sei is not None
    assert match_sei.group(0) == "23147 003319/2024-11"

    # Pregão with dot
    text_pregao = "Conforme apurado no Pregão Eletrônico 90.019/2024 da unidade."
    match_pe = RE_PREGAO.search(text_pregao)
    assert match_pe is not None
    assert match_pe.group("num") == "90.019/2024"


def test_negation_detector_and_defense():
    # Negation
    sentence_neg = "Em relação ao contrato 10/2022, não foi constatado sobrepreço nas medições."
    assert detect_negation(sentence_neg) is True

    role, cat, trail, is_neg = classify_context_forensic(sentence_neg, "RESULTADOS_EXAMES")
    assert is_neg is True
    assert role == "AFASTADO_NEGACAO"
    assert cat == "SUPERFATURAMENTO_SOBREPRECO"
    assert trail == "TRILHA_SOBREPRECO_SUPERFATURAMENTO"

    # Defense section
    sentence_def = "A empresa manifestou que os custos de frete foram majorados."
    role_def, _, _, _ = classify_context_forensic(sentence_def, "MANIFESTACAO")
    assert role_def == "CITADO_EM_DEFESA"


def test_canonicalize_company_name():
    raw_name = "CONSTRUTORA ALFA BRASIL & ENGENHARIA LTDA."
    canon = canonicalize_company_name(raw_name)
    assert "ltda" not in canon
    assert "construtora alfa brasil engenharia" in canon
