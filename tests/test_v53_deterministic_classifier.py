"""Tests for deterministic v5.3 forensic upgrades (zero-LLM precision/recall and non-destructive persistence)."""

from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

from src.cgu_lakehouse.api.app import app
from src.cgu_lakehouse.database.db import init_db
from src.cgu_lakehouse.parsers.deterministic_v53 import (
    classify_report_entities_v53,
    persist_v53_classifications,
)
from src.cgu_lakehouse.parsers.entity_resolver import resolve_and_enrich_report_entities
from src.cgu_lakehouse.parsers.pdf_extractor import extract_entities_from_page_text
from src.cgu_lakehouse.parsers.validators import (
    classify_context_forensic,
    detect_benign_quote_or_certificate,
    is_noisy_entity_name,
    is_public_organ_name,
)


def test_pilar1_benign_quotes_and_certificate_vs_collusion():
    """Benign quotes and certificate issuers are demoted, while collusive/fake quotes stay ALVO_ACHADO."""
    # Benign reference quote (#1629935 pattern)
    ctx_quote = (
        "Para justificar o direcionamento à adesão, foi inserida no processo somente uma "
        "pesquisa de preços de mercado (fls. 07 a 09) da empresa Invicta Distribuidora Ltda, "
        "CNPJ 34.253.258/0001-11."
    )
    assert detect_benign_quote_or_certificate(ctx_quote) == "FORNECEDOR_COTACAO_REFERENCIA"
    role_q, _, _, _ = classify_context_forensic(ctx_quote, "RESULTADOS_EXAMES")
    assert role_q == "FORNECEDOR_COTACAO_REFERENCIA"

    # Technical certificate issuer (#1977660 pattern)
    ctx_cert = (
        "Constatou-se irregularidade na habilitação, embora o atestado de capacidade técnica "
        "tenha sido emitido pela empresa INTERPRIME Comercial Ltda (CNPJ 11.222.333/0001-44)."
    )
    assert detect_benign_quote_or_certificate(ctx_cert) == "EMITENTE_ATESTADO"
    role_c, _, _, _ = classify_context_forensic(ctx_cert, "RESULTADOS_EXAMES")
    assert role_c == "EMITENTE_ATESTADO"

    # Collusion / fake / inapta quotes (#1197591 pattern) MUST NOT be demoted
    collusion_cases = [
        "Apresentou cotação de preços simulada com propostas sem assinatura nem identificação do responsável.",
        "As cotações apresentadas pela empresa não são independentes, possuindo sócios em comum.",
        "A empresa citada na cotação encontra-se com situação cadastral inapta na Receita Federal.",
        "Uso indevido da pesquisa de preços: empresa não reconhece o orçamento apresentado.",
    ]
    for txt in collusion_cases:
        assert detect_benign_quote_or_certificate(txt) is None
        r_col, _, _, _ = classify_context_forensic(txt, "RESULTADOS_EXAMES")
        assert r_col == "ALVO_ACHADO"


def test_pilar2_public_organ_noise_and_no_neighbor_bleed_in_resolver():
    """Public organs become ORGAO_PUBLICO, process codes are rejected, and neighbor names never bleed."""
    assert is_public_organ_name("Fundo Municipal de Saúde de Chã Grande") is True
    assert is_public_organ_name("Município de Chã Grande") is True
    assert is_public_organ_name("Prefeitura Municipal de Recife") is True
    assert is_public_organ_name("Instituto Federal de Goiás") is True
    assert is_public_organ_name("Vênus Transportes e Locações Eireli ME") is False
    assert is_public_organ_name("Fundação Petros") is False

    assert is_noisy_entity_name("21/CPL/SEMUS/2019") is True
    assert is_noisy_entity_name("tinha sede em Orlândia") is True
    assert is_noisy_entity_name("Vênus Transportes e Locações Eireli ME") is False

    page_text = (
        "Contrato nº 6/2018, firmado entre o Fundo Municipal de Saúde de Chã Grande, "
        "CNPJ 08.625.167/0001-50, e a Vênus Transportes e Locações Eireli ME, CNPJ 20.939.276/0001-47, "
        "tendo sido constatado pagamento sem comprovação no valor de R$ 277.287,86."
    )
    raw = extract_entities_from_page_text(page_text, page_num=7, section_type="RESULTADOS_EXAMES", report_id=2012274)
    resolved = resolve_and_enrich_report_entities(
        raw, [], [{"page_number": 7, "section_type": "RESULTADOS_EXAMES", "page_text": page_text}], report_id=2012274
    )
    by_cnpj = {r["normalized_value"]: r for r in resolved if r["entity_type"] in ("CNPJ", "CNPJ_DIGITO_DIVERGENTE")}
    assert by_cnpj["08625167000150"]["entity_role"] == "ORGAO_PUBLICO"
    assert by_cnpj["08625167000150"]["entity_name"] is None
    assert by_cnpj["20939276000147"]["entity_name"] == "Vênus Transportes e Locações Eireli ME"


def test_v53_report_level_classifier_all_three_pillars_and_nondestructive_db(tmp_path: Path, monkeypatch):
    """Verifies clause-isolated quote filtering, organ/noise repair, acronym coreference, and non-destructive v5.3 storage."""
    db_path = tmp_path / "v53_suite.db"
    conn = init_db(db_path=db_path)
    try:
        # Report 2001175: Multi-CNPJ contrast clause (same sentence: target + benign quoted vendor)
        conn.execute(
            """
            INSERT INTO reports (id, external_number, title, service_type, audited_unit, uf, published_date, published_year, pdf_url, page_count, status)
            VALUES (2001175, '2001175', 'Avaliação IFG', 'Avaliação', 'IFG', 'GO', '2026-01-10', 2026, 'http://eaud/2001175', 2, 'INDEXED')
            """
        )
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2001175, 1, 'RESULTADOS_EXAMES', 0, ?)",
            (
                "3.1. Sobrepreço na ARP 14/2025.\n\n"
                "Evidenciou-se sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA, CNPJ 12.345.678/0001-95, "
                "enquanto o signatário da ARP 14/2025 é um dos fornecedores cotados pelo Instituto, CNPJ 34.816.295/0001-90.\n\n"
                "Além disso, verificou-se atestado emitido pela empresa INTERPRIME Comercial Ltda, CNPJ 11.222.333/0001-44.",
            ),
        )
        # Deliberately seed flawed v5.2 rows (quote flagged as ALVO_ACHADO, process-code noise on target, etc.)
        conn.executemany(
            """
            INSERT INTO report_entities (
                report_id, page_number, section_type, entity_type, raw_value, normalized_value,
                cnpj_root, entity_name, canonical_name, entity_role, infraction_category,
                bracc_trail_group, is_negated, monetary_amount_brl, context_snippet, source_origin
            ) VALUES (?, 1, 'RESULTADOS_EXAMES', 'CNPJ', ?, ?, ?, ?, ?, ?, 'SUPERFATURAMENTO_SOBREPRECO', 'TRILHA_SOBREPRECO_SUPERFATURAMENTO', 0, ?, ?, 'PAGE_TEXT')
            """,
            [
                (2001175, "12.345.678/0001-95", "12345678000195", "12345678", "21/CPL/SEMUS/2019", "21 cpl semus 2019", "ALVO_ACHADO", 120000.0, "sobrepreço pela contratada ALFA REDES LTDA"),
                (2001175, "34.816.295/0001-90", "34816295000190", "34816295", None, None, "ALVO_ACHADO", 0.0, "um dos fornecedores cotados pelo Instituto"),
                (2001175, "11.222.333/0001-44", "11222333000144", "11222333", "INTERPRIME Comercial Ltda", "interprime comercial", "ALVO_ACHADO", 0.0, "atestado emitido pela empresa INTERPRIME"),
            ],
        )

        # Report 2012274: Public organ neighbor bleed + noisy v5.2 role CONTEXTO_GERAL
        conn.execute(
            """
            INSERT INTO reports (id, external_number, title, service_type, audited_unit, uf, published_date, published_year, pdf_url, page_count, status)
            VALUES (2012274, '2012274', 'Fiscalização Chã Grande', 'Apuração', 'Chã Grande', 'PE', '2025-05-01', 2025, 'http://eaud/2012274', 15, 'INDEXED')
            """
        )
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2012274, 7, 'INTRODUCAO', 0, ?)",
            ("Contrato nº 6/2018 firmado entre o Fundo Municipal de Saúde de Chã Grande, CNPJ 08.625.167/0001-50, e a Vênus Transportes e Locações Eireli ME, CNPJ 20.939.276/0001-47.",),
        )
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2012274, 15, 'RESULTADOS_EXAMES', 0, ?)",
            ("Constatou-se não comprovação de despesas pela empresa Vênus Transportes e Locações Eireli ME, CNPJ 20.939.276/0001-47, no montante de R$ 277.287,86.",),
        )
        conn.executemany(
            """
            INSERT INTO report_entities (
                report_id, page_number, section_type, entity_type, raw_value, normalized_value,
                cnpj_root, entity_name, canonical_name, entity_role, infraction_category,
                bracc_trail_group, is_negated, monetary_amount_brl, context_snippet, source_origin
            ) VALUES (?, 7, 'INTRODUCAO', 'CNPJ', ?, ?, ?, 'Vênus Transportes e Locações Eireli ME', 'venus transportes e locacoes', 'CONTEXTO_GERAL', 'OUTRAS_IRREGULARIDADES', 'TRILHA_GERAL_IRREGULARIDADES', 0, 0.0, 'Contrato nº 6/2018', 'PAGE_TEXT')
            """,
            [
                (2012274, "08.625.167/0001-50", "08625167000150", "08625167"),
                (2012274, "20.939.276/0001-47", "20939276000147", "20939276"),
            ],
        )

        # Report 2018452: Acronym intra-report co-reference (CBDE CNPJ only on Annex p. 25, finding on p. 14)
        conn.execute(
            """
            INSERT INTO reports (id, external_number, title, service_type, audited_unit, uf, published_date, published_year, pdf_url, page_count, status)
            VALUES (2018452, '2018452', 'Desporto Escolar', 'Avaliação', 'MInfra', 'DF', '2026-02-01', 2026, 'http://eaud/2018452', 25, 'INDEXED')
            """
        )
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 6, 'SUMARIO', 1, ?)",
            ("2.5. Confederação Brasileira do Desporto Escolar (CBDE) ....... 14",),
        )
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 14, 'RESULTADOS_EXAMES', 0, ?)",
            ("Constatou-se violação aos princípios da impessoalidade e moralidade pela CBDE na destinação de R$ 200.000,00 sem critérios objetivos.",),
        )
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 25, 'ANEXOS', 0, ?)",
            ("Entidade parceira: Confederação Brasileira do Desporto Escolar (CBDE) 03.953.020/0001-75.",),
        )
        conn.execute(
            """
            INSERT INTO report_entities (
                report_id, page_number, section_type, entity_type, raw_value, normalized_value,
                cnpj_root, entity_name, canonical_name, entity_role, infraction_category,
                bracc_trail_group, is_negated, monetary_amount_brl, context_snippet, source_origin
            ) VALUES (
                2018452, 25, 'ANEXOS', 'CNPJ', '03.953.020/0001-75', '03953020000175',
                '03953020', 'Confederação Brasileira do Desporto Escolar (CBDE)', 'confederacao brasileira do desporto escolar cbde',
                'CONTEXTO_GERAL', 'OUTRAS_IRREGULARIDADES', 'TRILHA_GERAL_IRREGULARIDADES', 0, 0.0,
                'Confederação Brasileira do Desporto Escolar (CBDE) 03.953.020/0001-75', 'PAGE_TEXT'
            )
            """
        )
        conn.commit()

        all_v53 = []
        for rid in (2001175, 2012274, 2018452):
            all_v53.extend(classify_report_entities_v53(conn, rid))
        persist_v53_classifications(conn, all_v53, commit=True)

        by_key = {(r["report_id"], r["cnpj"]): r for r in all_v53}

        # Check 2001175 assertions
        r_alfa = by_key[(2001175, "12345678000195")]
        assert r_alfa["v53_role"] == "ALVO_ACHADO"
        assert r_alfa["v53_entity_name"] == "ALFA REDES LTDA"
        assert r_alfa["v53_name_repaired"] == 1

        r_quote = by_key[(2001175, "34816295000190")]
        assert r_quote["v52_role"] == "ALVO_ACHADO"
        assert r_quote["v53_role"] == "FORNECEDOR_COTACAO_REFERENCIA"

        r_cert = by_key[(2001175, "11222333000144")]
        assert r_cert["v53_role"] == "EMITENTE_ATESTADO"

        # Check 2012274 assertions
        r_fundo = by_key[(2012274, "08625167000150")]
        assert r_fundo["v53_role"] == "ORGAO_PUBLICO"
        assert r_fundo["v53_entity_name"] is None
        assert r_fundo["v53_name_repaired"] == 1

        r_venus = by_key[(2012274, "20939276000147")]
        assert r_venus["v53_role"] == "ALVO_ACHADO"
        assert r_venus["v53_damage_brl"] >= 277287.86

        # Check 2018452 acronym co-reference promotion
        r_cbde = by_key[(2018452, "03953020000175")]
        assert r_cbde["v52_role"] == "CONTEXTO_GERAL"
        assert r_cbde["v53_role"] == "ALVO_ACHADO"
        assert r_cbde["v53_coref_promoted"] == 1
        assert r_cbde["v53_evidence_page"] == 14
        assert r_cbde["v53_infraction_category"] == "CONFLITO_INTERESSES_NEPOTISMO"

        # Verify report_entities (v5.2 baseline) remained 100% untouched!
        v52_quote = conn.execute(
            "SELECT entity_role FROM report_entities WHERE report_id = 2001175 AND normalized_value = '34816295000190'"
        ).fetchone()
        assert v52_quote["entity_role"] == "ALVO_ACHADO"
        v52_cbde = conn.execute(
            "SELECT entity_role FROM report_entities WHERE report_id = 2018452 AND normalized_value = '03953020000175'"
        ).fetchone()
        assert v52_cbde["entity_role"] == "CONTEXTO_GERAL"

        # Verify API stats & dossier expose deterministic_v53 cleanly
        monkeypatch.setattr("src.cgu_lakehouse.api.app.get_connection", lambda: init_db(db_path=db_path))
        client = TestClient(app)
        st = client.get("/api/v1/stats").json()
        assert st["deterministic_v53"]["classified_entities"] == 6
        assert st["deterministic_v53"]["confirmed_targets"] == 3
        assert st["deterministic_v53"]["benign_quotes_filtered"] == 1
        assert st["deterministic_v53"]["cert_issuers_filtered"] == 1
        assert st["deterministic_v53"]["public_organs_filtered"] == 1
        assert st["deterministic_v53"]["coref_promoted"] == 1

        dossier = client.get("/api/v1/llm/company/03.953.020/0001-75").json()
        assert len(dossier["deterministic_v53"]) == 1
        assert dossier["deterministic_v53"][0]["v53_role"] == "ALVO_ACHADO"
        assert dossier["deterministic_v53"][0]["v53_coref_promoted"] is True
    finally:
        conn.close()
