"""Tests for v2 LLM Forensic Enrichment (migrations, digest/evidence builder, quote grounding, and async pipeline)."""

from __future__ import annotations

import argparse
import asyncio
import json

import httpx

from src.cgu_lakehouse.database.db import get_connection, init_db
from src.cgu_lakehouse.llm.evidence_builder import (
    build_entity_evidence_pack,
    build_report_digest,
    verify_quote_grounding,
)
from scripts.enrich_reports_v2 import process_single_report


def _seed_sample_db(tmp_path):
    db_path = tmp_path / "llm_v2_test.db"
    conn = init_db(db_path=db_path)
    conn.execute(
        """
        INSERT INTO reports (
            id, external_number, title, service_type, audited_unit, uf,
            published_date, published_year, executive_summary, pdf_url, page_count, status
        ) VALUES (
            2001175, '2000937', 'Contratação de rede lógica pelo IFG', 'Avaliação',
            'Instituto Federal Goiano', 'GO', '10/01/2026', 2026,
            'Avaliação apontou sobrepreço na ARP 14/2025.', 'https://example.org/2001175', 2, 'INDEXED'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text)
        VALUES (2001175, 1, 'RESULTADOS_EXAMES', 0, ?)
        """,
        (
            "3.1. Sobrepreço na Ata de Registro de Preços.\n\n"
            "Evidenciou-se sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA (CNPJ 12.345.678/0001-95), "
            "enquanto o signatário da ARP 14/2025 foi apenas um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90).",
        ),
    )
    conn.execute(
        """
        INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text)
        VALUES (2001175, 2, 'RESULTADOS_EXAMES', 0, ?)
        """,
        (
            "Constatou-se ainda pagamento antecipado sem comprovação em favor da empresa da tabela abaixo.\n\n"
            "Tabela 1 - Empresas pagas.",
        ),
    )
    conn.execute(
        """
        INSERT INTO report_tables (
            report_id, page_number, page_end, table_index, headers_json, rows_json, markdown_table
        ) VALUES (
            2001175, 2, 2, 1, '["Empresa", "CNPJ", "Valor"]',
            '[["BETA LTDA", "59.764.126/0002-66", "R$ 50.000,00"]]',
            '| Empresa | CNPJ | Valor |\n| --- | --- | --- |\n| BETA LTDA | 59.764.126/0002-66 | R$ 50.000,00 |'
        )
        """
    )
    for norm, name, snippet in [
        ("12345678000195", "ALFA REDES LTDA", "Evidenciou-se sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA"),
        ("34816295000190", "FORNECEDOR COTADO SA", "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)"),
        ("59764126000266", "BETA LTDA", "BETA LTDA | 59.764.126/0002-66 | R$ 50.000,00"),
    ]:
        conn.execute(
            """
            INSERT INTO report_entities (
                report_id, page_number, section_type, entity_type, raw_value,
                normalized_value, entity_name, entity_role, infraction_category,
                context_snippet, source_origin
            ) VALUES (2001175, 1, 'RESULTADOS_EXAMES', 'CNPJ', ?, ?, ?, 'CONTEXTO_GERAL', 'OUTRAS_IRREGULARIDADES', ?, 'PAGE_TEXT')
            """,
            (norm, norm, name, snippet),
        )
    conn.commit()
    return conn, db_path


def test_schema_migration_and_evidence_builders(tmp_path):
    conn, _ = _seed_sample_db(tmp_path)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
        }
        assert "report_llm_extractions" in tables
        assert "entity_llm_judgments" in tables
        assert "v_llm_confirmed_targets" in tables

        digest = build_report_digest(conn, 2001175)
        assert digest is not None
        assert "ALFA REDES LTDA" in digest["digest_text"]
        assert "3.1. Sobrepreço" in digest["digest_text"]

        # Table hit should include preceding page prose context
        pack_beta = build_entity_evidence_pack(conn, 2001175, "59764126000266")
        assert pack_beta["hit_count"] >= 1
        assert "pagamento antecipado" in pack_beta["evidence_pack_text"]
        assert "59.764.126/0002-66" in pack_beta["evidence_pack_text"]
    finally:
        conn.close()


def test_verify_quote_grounding():
    src = "Evidenciou-se sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA (CNPJ 12.345.678/0001-95)."
    assert verify_quote_grounding("sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA", src) is True
    assert verify_quote_grounding("empresa condenada por lavagem de dinheiro no exterior em 2019", src) is False


def test_mocked_async_stage_a_and_stage_b_roundtrip(tmp_path):
    conn, db_path = _seed_sample_db(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tag = body.get("job_tag", "")
        if tag.startswith("digest-"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "model_id": "gemini-3.5-flash-lite",
                    "key_alias": "key_01",
                    "latency_ms": 120,
                    "parsed_json": {
                        "tem_irregularidade_confirmada": True,
                        "orgao_auditado_tipo": "Instituto Federal",
                        "resumo_forense": "Sobrepreço de R$ 120 mil identificado.",
                        "achados": [
                            {
                                "titulo": "Sobrepreço na ARP 14/2025",
                                "tipologia": "SUPERFATURAMENTO_SOBREPRECO",
                                "descricao": "Sobrepreço apontado contra ALFA REDES LTDA.",
                                "valor_dano_brl": 120000.0,
                                "cnpjs_envolvidos": ["12345678000195"],
                                "evidencia_literal": "Evidenciou-se sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                            }
                        ],
                        "entidades_citadas": [
                            {"nome": "ALFA REDES LTDA", "cnpj": "12345678000195", "papel": "ALVO_IRREGULARIDADE_CONFIRMADA"},
                            {"nome": "FORNECEDOR COTADO SA", "cnpj": "34816295000190", "papel": "FORNECEDOR_COTACAO_REFERENCIA"},
                        ],
                        "recomendacoes_chave": ["Instaurar tomada de contas especial."],
                    },
                },
            )
        if tag.startswith("triage-"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "model_id": "gemini-3.5-flash-lite",
                    "key_alias": "key_02",
                    "latency_ms": 140,
                    "parsed_json": {
                        "julgamentos": [
                            {
                                "cnpj": "12345678000195",
                                "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                                "tipologias": ["SUPERFATURAMENTO_SOBREPRECO"],
                                "status_cgu": "CONFIRMADA",
                                "dano_brl": 120000.0,
                                "evidencia_literal": "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                                "confianca": 0.94,
                            },
                            {
                                "cnpj": "34816295000190",
                                "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                                "tipologias": ["SUPERFATURAMENTO_SOBREPRECO"],
                                "status_cgu": "CONFIRMADA",
                                "dano_brl": 0.0,
                                "evidencia_literal": "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)",
                                "confianca": 0.65,
                            },
                            {
                                "cnpj": "59764126000266",
                                "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                                "tipologias": ["PAGAMENTO_SEM_LASTRO"],
                                "status_cgu": "CONFIRMADA",
                                "dano_brl": 50000.0,
                                "evidencia_literal": "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo",
                                "confianca": 0.88,
                            },
                        ]
                    },
                },
            )
        # Judge Stage B challenges quoted vendor 34816295000190 and keeps the real targets
        prompt_txt = body.get("prompt", "")
        if "34816295000190" in prompt_txt:
            verdict = {
                "cnpj": "34816295000190",
                "mantem_alvo": False,
                "papel_final": "FORNECEDOR_COTACAO_REFERENCIA",
                "tipologias_finais": [],
                "status_cgu_final": "AFASTADA",
                "dano_brl_final": 0.0,
                "evidencia_literal": "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)",
                "confianca_final": 0.96,
                "justificativa_juiz": "Empresa citada apenas como referência na cotação de preços, não como acusada.",
            }
        else:
            verdict = {
                "cnpj": "12345678000195" if "12345678000195" in prompt_txt else "59764126000266",
                "mantem_alvo": True,
                "papel_final": "ALVO_IRREGULARIDADE_CONFIRMADA",
                "tipologias_finais": ["SUPERFATURAMENTO_SOBREPRECO"] if "12345678000195" in prompt_txt else ["PAGAMENTO_SEM_LASTRO"],
                "status_cgu_final": "CONFIRMADA",
                "dano_brl_final": 120000.0 if "12345678000195" in prompt_txt else 50000.0,
                "evidencia_literal": (
                    "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA"
                    if "12345678000195" in prompt_txt
                    else "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo"
                ),
                "confianca_final": 0.95,
                "justificativa_juiz": "Imputação direta confirmada no texto.",
            }
        return httpx.Response(
            200,
            json={"ok": True, "model_id": "gemini-3.8-flash", "key_alias": "key_03", "latency_ms": 210, "parsed_json": verdict},
        )

    args = argparse.Namespace(
        gateway_url="http://gateway.local",
        micro_batch_size=8,
        prompt_version="v2.0",
        skip_judge=False,
        overwrite=True,
    )
    try:
        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await process_single_report(2001175, conn, client, asyncio.Semaphore(4), args)

        res = asyncio.run(_run())

        assert res["digest_ok"] is True
        assert res["entities_judged"] == 3
        assert res["confirmed_targets"] == 2
        assert res["judge_overrides"] == 1
        assert res["quotes_verified"] == 3

        rows = conn.execute(
            "SELECT cnpj FROM v_llm_confirmed_targets ORDER BY cnpj"
        ).fetchall()
        assert [r[0] for r in rows] == ["12345678000195", "59764126000266"]

        quoted = conn.execute(
            "SELECT entity_role_llm, judge_overrode FROM entity_llm_judgments WHERE cnpj = '34816295000190'"
        ).fetchone()
        assert quoted["entity_role_llm"] == "FORNECEDOR_COTACAO_REFERENCIA"
        assert quoted["judge_overrode"] == 1
    finally:
        conn.close()


def test_signal_ranked_acronym_expansion_and_neighbor_leak_guard(tmp_path):
    """Verifies CBDE-style acronym lookup skips SUMARIO and prevents neighbor-leaked names on public organs."""
    db_path = tmp_path / "v21_evidence.db"
    conn = init_db(db_path=db_path)
    try:
        conn.execute(
            """
            INSERT INTO reports (id, external_number, title, service_type, audited_unit, uf, published_date, published_year, pdf_url, page_count, status)
            VALUES (2018452, '2018452', 'Avaliação Desporto Escolar', 'Avaliação', 'MInfra', 'DF', '2026-01-01', 2026, 'https://example.org/2018452', 25, 'INDEXED')
            """
        )
        # SUMARIO mentions CBDE but must be skipped
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 6, 'SUMARIO', 0, ?)",
            ("2.5. Confederação Brasileira do Desporto Escolar (CBDE) ..... 14",),
        )
        # Body finding mentions only acronym CBDE (without CNPJ)
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 14, 'RESULTADOS_EXAMES', 0, ?)",
            ("Constatou-se violação aos princípios da impessoalidade e moralidade pela CBDE no repasse de R$ 200.000,00 sem critérios.",),
        )
        # Annex only has the CNPJ and full name
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 25, 'ANEXOS', 0, ?)",
            ("Confederação Brasileira do Desporto Escolar (CBDE) 03.953.020/0001-75 https://ecgu.cgu.gov.br/relatorio/1",),
        )
        # Public organ CNPJ in the same DB where old regex leaked 'Vênus Transportes'
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 7, 'INTRODUCAO', 0, ?)",
            ("Contrato firmado entre o Fundo Municipal de Saúde de Chã Grande, CNPJ 08.625.167/0001-50, e a Vênus Transportes e Locações, CNPJ 20.939.276/0001-47.",),
        )
        conn.execute(
            "INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text) VALUES (2018452, 15, 'CONCLUSAO', 0, ?)",
            ("Não comprovação pela Vênus Transportes, CNPJ 20.939.276/0001-47, de R$ 277.287,86.",),
        )
        conn.execute(
            """
            INSERT INTO report_entities (report_id, page_number, section_type, entity_type, raw_value, normalized_value, entity_name, entity_role, infraction_category, source_origin)
            VALUES
              (2018452, 25, 'ANEXOS', 'CNPJ', '03953020000175', '03953020000175', 'Confederação Brasileira do Desporto Escolar (CBDE)', 'CONTEXTO_GERAL', 'OUTRAS_IRREGULARIDADES', 'PAGE_TEXT'),
              (2018452, 7, 'INTRODUCAO', 'CNPJ', '08625167000150', '08625167000150', 'Vênus Transportes e Locações Eireli ME', 'CONTEXTO_GERAL', 'OUTRAS_IRREGULARIDADES', 'PAGE_TEXT')
            """
        )
        conn.commit()

        pack_cbde = build_entity_evidence_pack(conn, 2018452, "03953020000175")
        assert pack_cbde["entity_name"] == "Confederação Brasileira do Desporto Escolar (CBDE)"
        assert "impessoalidade e moralidade" in pack_cbde["evidence_pack_text"]
        assert "SUMARIO" not in pack_cbde["evidence_pack_text"]
        assert "03.953.020/0001-75" in pack_cbde["evidence_pack_text"]

        # Leaked neighbor name before public organ CNPJ must be rejected so Venus finding does not leak into Fundo Municipal pack
        pack_fundo = build_entity_evidence_pack(conn, 2018452, "08625167000150")
        assert pack_fundo["entity_name"] is None
        assert "R$ 277.287,86" not in pack_fundo["evidence_pack_text"]
    finally:
        conn.close()


def test_collusion_role_view_severity_and_clean_name_priority(tmp_path):
    """Verifies PARTICIPANTE_CONLUIO_COTACAO role coercion, view inclusion, report_severity, and Judge fallback."""
    from src.cgu_lakehouse.llm.schemas import EntityRoleLLM, coerce_role

    assert coerce_role("PARTICIPANTE_CONLUIO_COTACAO") == EntityRoleLLM.PARTICIPANTE_CONLUIO_COTACAO.value

    conn, _ = _seed_sample_db(tmp_path)
    try:
        # Simulate dirty old regex name on CNPJ 12345678000195 and 34816295000190
        conn.execute(
            "UPDATE report_entities SET entity_name = '21/CPL/SEMUS/2019' WHERE normalized_value = '12345678000195'"
        )
        conn.commit()

        seen_judge_tiers = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            tag = body.get("job_tag", "")
            if tag.startswith("digest-"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_01",
                        "latency_ms": 80,
                        "parsed_json": {
                            "tem_irregularidade_confirmada": True,
                            "gravidade_relatorio": "IRREGULARIDADE_GRAVE_COM_EMPRESA",
                            "orgao_auditado_tipo": "Instituto Federal",
                            "resumo_forense": "Conluio e sobrepreço identificados.",
                            "achados": [],
                            "entidades_citadas": [],
                            "recomendacoes_chave": [],
                        },
                    },
                )
            if tag.startswith("triage-"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_02",
                        "latency_ms": 90,
                        "parsed_json": {
                            "julgamentos": [
                                {
                                    "cnpj": "12345678000195",
                                    "entity_name": "ALFA REDES LTDA",
                                    "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                                    "tipologias": ["SUPERFATURAMENTO_SOBREPRECO"],
                                    "status_cgu": "CONFIRMADA",
                                    "dano_brl": 120000.0,
                                    "evidencia_literal": "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                                    "confianca": 0.94,
                                },
                                {
                                    "cnpj": "34816295000190",
                                    "entity_name": "CONLUIO COTACAO LTDA",
                                    "papel": "PARTICIPANTE_CONLUIO_COTACAO",
                                    "tipologias": ["CONLUIO_CARTEL_FRAUDE"],
                                    "status_cgu": "CONFIRMADA",
                                    "dano_brl": 0.0,
                                    "evidencia_literal": "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)",
                                    "confianca": 0.90,
                                },
                                {
                                    "cnpj": "59764126000266",
                                    "entity_name": "BETA LTDA",
                                    "papel": "BENEFICIARIO_CONTRATADO_REGULAR",
                                    "tipologias": [],
                                    "status_cgu": "AFASTADA",
                                    "dano_brl": 0.0,
                                    "evidencia_literal": "BETA LTDA | 59.764.126/0002-66 | R$ 50.000,00",
                                    "confianca": 0.95,
                                },
                            ]
                        },
                    },
                )
            # Fail initial judge tier to test clean fallback retry on tier="triage"
            tier = body.get("tier")
            seen_judge_tiers.append(tier)
            if tier == "judge":
                return httpx.Response(503, text="Upstream temporary overload")

            prompt_txt = body.get("prompt", "")
            is_conluio = "34816295000190" in prompt_txt
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "model_id": "gemini-3.5-flash-lite",
                    "key_alias": "key_03",
                    "latency_ms": 100,
                    "parsed_json": {
                        "cnpj": "34816295000190" if is_conluio else "12345678000195",
                        "entity_name": "CONLUIO COTACAO LTDA" if is_conluio else "ALFA REDES LTDA",
                        "mantem_alvo": True,
                        "papel_final": "PARTICIPANTE_CONLUIO_COTACAO" if is_conluio else "ALVO_IRREGULARIDADE_CONFIRMADA",
                        "tipologias_finais": ["CONLUIO_CARTEL_FRAUDE"] if is_conluio else ["SUPERFATURAMENTO_SOBREPRECO"],
                        "status_cgu_final": "CONFIRMADA",
                        "dano_brl_final": 0.0 if is_conluio else 120000.0,
                        "evidencia_literal": (
                            "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)"
                            if is_conluio
                            else "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA"
                        ),
                        "confianca_final": 0.93,
                        "justificativa_juiz": "Confirmado após fallback.",
                    },
                },
            )

        args = argparse.Namespace(
            gateway_url="http://gateway.local",
            micro_batch_size=8,
            prompt_version="v2.1",
            skip_judge=False,
            overwrite=True,
        )

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await process_single_report(2001175, conn, client, asyncio.Semaphore(4), args)

        res = asyncio.run(_run())
        assert res["confirmed_targets"] == 2
        assert res["judge_reviewed"] == 2
        assert "triage" in seen_judge_tiers

        sev = conn.execute(
            "SELECT report_severity FROM report_llm_extractions WHERE report_id = 2001175 AND prompt_version = 'v2.1'"
        ).fetchone()
        assert sev["report_severity"] == "IRREGULARIDADE_GRAVE_COM_EMPRESA"

        alfa = conn.execute(
            "SELECT entity_name FROM entity_llm_judgments WHERE cnpj = '12345678000195' AND prompt_version = 'v2.1'"
        ).fetchone()
        assert alfa["entity_name"] == "ALFA REDES LTDA"

        view_cnpjs = [
            r[0]
            for r in conn.execute(
                "SELECT cnpj FROM v_llm_confirmed_targets WHERE prompt_version = 'v2.1' ORDER BY cnpj"
            ).fetchall()
        ]
        assert view_cnpjs == ["12345678000195", "34816295000190"]
    finally:
        conn.close()


def test_v22_escalation_inconclusive_damage_and_digest_reconciliation(tmp_path):
    """Verifies Judge escalation for INCONCLUSIVA/damage_brl>0 and deterministic removal of non-target CNPJs from Digest."""
    conn, _ = _seed_sample_db(tmp_path)
    try:
        judged_cnpjs = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            tag = body.get("job_tag", "")
            if tag.startswith("digest-"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_01",
                        "latency_ms": 60,
                        "parsed_json": {
                            "tem_irregularidade_confirmada": True,
                            "gravidade_relatorio": "IRREGULARIDADE_GRAVE_COM_EMPRESA",
                            "orgao_auditado_tipo": "Instituto Federal",
                            "resumo_forense": "Sobrepreço de R$ 120 mil.",
                            "achados": [
                                {
                                    "titulo": "Sobrepreço",
                                    "tipologia": "SUPERFATURAMENTO_SOBREPRECO",
                                    "descricao": "Sobrepreço.",
                                    "valor_dano_brl": 120000.0,
                                    "cnpjs_envolvidos": ["12.345.678/0001-95", "34.816.295/0001-90"],
                                    "evidencia_literal": "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                                }
                            ],
                            "entidades_citadas": [],
                            "recomendacoes_chave": [],
                        },
                    },
                )
            if tag.startswith("triage-"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_02",
                        "latency_ms": 70,
                        "parsed_json": {
                            "julgamentos": [
                                {
                                    "cnpj": "12345678000195",
                                    "entity_name": "ALFA REDES LTDA",
                                    # Simulates conflicting REGULAR + INCONCLUSIVA (must escalate to Judge!)
                                    "papel": "BENEFICIARIO_CONTRATADO_REGULAR",
                                    "tipologias": [],
                                    "status_cgu": "INCONCLUSIVA",
                                    "dano_brl": 0.0,
                                    "evidencia_literal": "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                                    "confianca": 0.95,
                                },
                                {
                                    "cnpj": "34816295000190",
                                    "entity_name": "FORNECEDOR COTADO SA",
                                    "papel": "FORNECEDOR_COTACAO_REFERENCIA",
                                    "tipologias": [],
                                    "status_cgu": "AFASTADA",
                                    "dano_brl": 0.0,
                                    "evidencia_literal": "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)",
                                    "confianca": 0.96,
                                },
                                {
                                    "cnpj": "59764126000266",
                                    "entity_name": "BETA LTDA",
                                    # Simulates INDICIO_EM_APURACAO with damage > 0 (must escalate to Judge!)
                                    "papel": "INDICIO_EM_APURACAO",
                                    "tipologias": ["PAGAMENTO_SEM_LASTRO"],
                                    "status_cgu": "INCONCLUSIVA",
                                    "dano_brl": 50000.0,
                                    "evidencia_literal": "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo",
                                    "confianca": 0.92,
                                },
                            ]
                        },
                    },
                )

            prompt_txt = body.get("prompt", "")
            cnpj = "12345678000195" if "12345678000195" in prompt_txt else "59764126000266"
            judged_cnpjs.append(cnpj)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "model_id": "gemini-3.6-flash",
                    "key_alias": "key_03",
                    "latency_ms": 90,
                    "parsed_json": {
                        "cnpj": cnpj,
                        "entity_name": "ALFA REDES LTDA" if cnpj == "12345678000195" else "BETA LTDA",
                        "mantem_alvo": True,
                        "papel_final": "ALVO_IRREGULARIDADE_CONFIRMADA",
                        "tipologias_finais": ["SUPERFATURAMENTO_SOBREPRECO"] if cnpj == "12345678000195" else ["PAGAMENTO_SEM_LASTRO"],
                        "status_cgu_final": "CONFIRMADA",
                        "dano_brl_final": 120000.0 if cnpj == "12345678000195" else 50000.0,
                        "evidencia_literal": (
                            "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA"
                            if cnpj == "12345678000195"
                            else "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo"
                        ),
                        "confianca_final": 0.96,
                        "justificativa_juiz": "Corrigido pelo Juiz.",
                    },
                },
            )

        args = argparse.Namespace(
            gateway_url="http://gateway.local",
            micro_batch_size=8,
            prompt_version="v2.2",
            skip_judge=False,
            overwrite=True,
        )

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await process_single_report(2001175, conn, client, asyncio.Semaphore(4), args)

        res = asyncio.run(_run())
        assert sorted(judged_cnpjs) == ["12345678000195", "59764126000266"]
        assert res["judge_reviewed"] == 2
        assert res["confirmed_targets"] == 2

        row = conn.execute(
            "SELECT findings_json FROM report_llm_extractions WHERE report_id = 2001175 AND prompt_version = 'v2.2'"
        ).fetchone()
        findings = json.loads(row["findings_json"])
        # Non-target benign quote vendor 34.816.295/0001-90 deterministically stripped from Digest finding
        assert findings[0]["cnpjs_envolvidos"] == ["12.345.678/0001-95"]
    finally:
        conn.close()
