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


def test_v53_prefilter_name_repair_cascade_fallback_and_trail_alignment(tmp_path):
    """Verifies v5.3 ORGAO_PUBLICO prefilter, repaired name in Evidence Pack, Judge cascade fallback, and BR-ACC trails."""
    from src.cgu_lakehouse.llm.schemas import align_trails_for_typologies

    trails_conc = align_trails_for_typologies(["CONLUIO_CARTEL_FRAUDE", "DISPENSA_INEXIGIBILIDADE_INDEVIDA"])
    assert "CONLUIO_PROPOSTAS_SOCIOS_COMUNS" in trails_conc
    assert "FUGA_MODALIDADE" in trails_conc
    assert "FRACIONAMENTO_DESPESA" in trails_conc

    conn, _ = _seed_sample_db(tmp_path)
    try:
        # Replace BETA LTDA with a public organ pre-classified by v5.3 and repair ALFA name in v5.3 table
        conn.execute(
            """
            INSERT INTO report_pages (report_id, page_number, section_type, is_toc_page, page_text)
            VALUES (2001175, 3, 'INTRODUCAO', 0, ?)
            """,
            (
                "A Prefeitura Municipal de Goiania (CNPJ 01.612.092/0001-23) firmou o contrato sob auditoria. "
                "ALFA REDES E TECNOLOGIA LTDA (CNPJ 12.345.678/0001-95) recebeu valores acima do referencial.",
            ),
        )
        conn.execute(
            """
            INSERT INTO report_entities (
                report_id, page_number, section_type, entity_type, raw_value,
                normalized_value, entity_name, entity_role, infraction_category,
                context_snippet, source_origin
            ) VALUES (
                2001175, 3, 'INTRODUCAO', 'CNPJ', '01.612.092/0001-23',
                '01612092000123', 'PREFEITURA MUNICIPAL DE GOIANIA', 'CONTEXTO_GERAL', 'OUTRAS_IRREGULARIDADES',
                'Prefeitura Municipal de Goiania (CNPJ 01.612.092/0001-23) firmou o contrato', 'PAGE_TEXT'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO entity_deterministic_v53 (
                report_id, cnpj, cnpj_root, v52_entity_name, v53_entity_name,
                v52_role, v53_role, v53_infraction_category, v53_evidence_snippet,
                v53_coref_promoted, v53_name_repaired
            ) VALUES
            (
                2001175, '01612092000123', '01612092', 'PREFEITURA MUNICIPAL DE GOIANIA', 'PREFEITURA MUNICIPAL DE GOIANIA',
                'CONTEXTO_GERAL', 'ORGAO_PUBLICO', 'OUTRAS_IRREGULARIDADES', 'A Prefeitura Municipal de Goiania (CNPJ 01.612.092/0001-23) firmou o contrato sob auditoria.',
                0, 0
            ),
            (
                2001175, '12345678000195', '12345678', 'NOME QUEBRADO ANTERIOR', 'ALFA REDES E TECNOLOGIA LTDA',
                'CONTEXTO_GERAL', 'ALVO_ACHADO', 'SUPERFATURAMENTO_SOBREPRECO', 'sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA',
                0, 1
            )
            """
        )
        conn.commit()

        pack_alfa = build_entity_evidence_pack(conn, 2001175, "12345678000195")
        assert pack_alfa["entity_name"] == "ALFA REDES E TECNOLOGIA LTDA"
        assert "ALFA REDES E TECNOLOGIA LTDA" in pack_alfa["evidence_pack_text"]

        seen_triage_prompts = []
        judge_models_tried = []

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
                        "latency_ms": 20,
                        "parsed_json": {
                            "tem_irregularidade_confirmada": True,
                            "gravidade_relatorio": "IRREGULARIDADE_GRAVE_COM_EMPRESA",
                            "orgao_auditado_tipo": "Instituto Federal",
                            "resumo_forense": "Sobrepreco.",
                            "achados": [],
                            "entidades_citadas": [],
                            "recomendacoes_chave": [],
                        },
                    },
                )
            if tag.startswith("triage-"):
                seen_triage_prompts.append(body.get("prompt", ""))
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_01",
                        "latency_ms": 30,
                        "parsed_json": {
                            "julgamentos": [
                                {
                                    "cnpj": "12345678000195",
                                    "entity_name": "ALFA REDES E TECNOLOGIA LTDA",
                                    "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                                    "tipologias": ["SUPERFATURAMENTO_SOBREPRECO"],
                                    "status_cgu": "CONFIRMADA",
                                    "dano_brl": 120000.0,
                                    "evidencia_literal": "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                                    "confianca": 0.94,
                                },
                                {
                                    "cnpj": "34816295000190",
                                    "entity_name": "FORNECEDOR COTADO SA",
                                    "papel": "FORNECEDOR_COTACAO_REFERENCIA",
                                    "tipologias": [],
                                    "status_cgu": "AFASTADA",
                                    "dano_brl": 0.0,
                                    "evidencia_literal": "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)",
                                    "confianca": 0.97,
                                },
                                {
                                    "cnpj": "59764126000266",
                                    "entity_name": "BETA LTDA",
                                    "papel": "BENEFICIARIO_CONTRATADO_REGULAR",
                                    "tipologias": [],
                                    "status_cgu": "AFASTADA",
                                    "dano_brl": 0.0,
                                    "evidencia_literal": "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo",
                                    "confianca": 0.90,
                                },
                            ]
                        },
                    },
                )

            # Judge cascade: explicit top models fail 429 -> must fall back smoothly to triage tier!
            mid = body.get("model_id") or f"fallback:{body.get('tier')}"
            judge_models_tried.append((mid, body.get("allow_fallback")))
            if body.get("model_id") in ("gemini-3.6-flash", "gemini-3-flash-preview"):
                return httpx.Response(429, json={"error": "daily limit reached"})
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "model_id": "gemini-3.5-flash-lite",
                    "key_alias": "key_02",
                    "latency_ms": 40,
                    "parsed_json": {
                        "cnpj": "12345678000195",
                        "entity_name": "ALFA REDES E TECNOLOGIA LTDA",
                        "mantem_alvo": True,
                        "papel_final": "ALVO_IRREGULARIDADE_CONFIRMADA",
                        "tipologias_finais": ["SUPERFATURAMENTO_SOBREPRECO"],
                        "status_cgu_final": "CONFIRMADA",
                        "dano_brl_final": 120000.0,
                        "evidencia_literal": "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                        "confianca_final": 0.95,
                        "justificativa_juiz": "Confirmado via fallback de cascata.",
                    },
                },
            )

        args = argparse.Namespace(
            gateway_url="http://gateway.local",
            micro_batch_size=8,
            prompt_version="v2.2",
            skip_judge=False,
            overwrite=True,
            production_cascade=True,
            judge_fallback_tier="triage",
            prefilter_public_organs=True,
        )

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await process_single_report(2001175, conn, client, asyncio.Semaphore(4), args)

        res = asyncio.run(_run())
        assert res["prefiltered_public_organs"] == 1
        assert res["entities_judged"] == 4
        # 01612092000123 must NOT be sent to Stage A LLM!
        assert all("01612092000123" not in p for p in seen_triage_prompts)
        assert judge_models_tried == [
            ("gemini-3.6-flash", False),
            ("gemini-3-flash-preview", False),
            ("fallback:triage", True),
        ]

        pref_row = conn.execute(
            "SELECT triage_model_id, entity_role_llm, quote_verified, judge_reviewed FROM entity_llm_judgments WHERE cnpj = '01612092000123'"
        ).fetchone()
        assert pref_row["triage_model_id"] == "deterministic_v53_prefilter"
        assert pref_row["entity_role_llm"] == "ORGAO_PUBLICO"
        assert pref_row["quote_verified"] == 1
        assert pref_row["judge_reviewed"] == 0

        alfa_row = conn.execute(
            "SELECT bracc_aligned_trails_json FROM entity_llm_judgments WHERE cnpj = '12345678000195'"
        ).fetchone()
        assert "ADITIVO_EXCESSIVO" in json.loads(alfa_row["bracc_aligned_trails_json"])

        # Strict mode (judge_fallback_tier="") must NOT fall back to triage tier when explicit models fail
        from scripts.enrich_reports_v2 import call_gateway
        import pytest

        async def _strict():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                await call_gateway(
                    client,
                    "http://gateway.local",
                    {"prompt": "Judge test", "tier": "judge", "job_tag": "judge-strict"},
                    model_candidates=["gemini-3.6-flash", "gemini-3-flash-preview"],
                    fallback_tier=None,
                )

        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(_strict())
    finally:
        conn.close()


def test_select_target_report_ids_temporal_window(tmp_path):
    """Validates --min-year / --max-year filtering for the CGU ∩ PNCP window (e.g. 2022-2026)."""
    from scripts.enrich_reports_v2 import select_target_report_ids

    conn, _ = _seed_sample_db(tmp_path)
    try:
        # Existing seeded report 2001175 has published_year=2026; insert 2018 and 2024 indexed reports with CNPJs
        for rid, yr in [(1800001, 2018), (2400001, 2024)]:
            conn.execute(
                """
                INSERT INTO reports (
                    id, external_number, title, service_type, audited_unit, locality, uf,
                    published_date, published_year, executive_summary, pdf_url, page_count, status
                ) VALUES (?, ?, ?, 'Apuração', 'Prefeitura Teste', 'Municipio Teste', 'CE', ?, ?, 'Resumo.', ?, 1, 'INDEXED')
                """,
                (rid, str(rid), f"Relatório {yr}", f"10/01/{yr}", yr, f"https://example.org/{rid}"),
            )
            conn.execute(
                """
                INSERT INTO report_entities (
                    report_id, page_number, section_type, entity_type, raw_value,
                    normalized_value, entity_name, entity_role, infraction_category,
                    context_snippet, source_origin
                ) VALUES (?, 1, 'ACHADO', 'CNPJ', '12.345.678/0001-95', '12345678000195', 'ALFA LTDA', 'ALVO_ACHADO', 'OUTRAS_IRREGULARIDADES', 'Trecho.', 'PAGE_TEXT')
                """,
                (rid,),
            )
        conn.commit()

        ids_all = select_target_report_ids(
            conn, explicit_ids=None, wave="1", limit=0, prompt_version="v2.2", overwrite=False
        )
        assert set(ids_all) == {2001175, 2400001, 1800001}

        ids_window = select_target_report_ids(
            conn,
            explicit_ids=None,
            wave="1",
            limit=0,
            prompt_version="v2.2",
            overwrite=False,
            min_year=2022,
            max_year=2026,
        )
        assert ids_window == [2400001, 2001175]
        assert 1800001 not in ids_window
    finally:
        conn.close()


def test_stage_b_judge_batch_reduces_calls_and_retries_omitted_cnpj(tmp_path):
    """Verifies Stage B micro-batching cuts Judge calls, retries omitted CNPJs unitarily, and falls back on 500."""
    conn, _ = _seed_sample_db(tmp_path)
    try:
        call_tags = []

        def _triage_payload():
            return {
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
                        "entity_name": "FORNECEDOR COTADO SA",
                        "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                        "tipologias": ["SUPERFATURAMENTO_SOBREPRECO"],
                        "status_cgu": "CONFIRMADA",
                        "dano_brl": 0.0,
                        "evidencia_literal": "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)",
                        "confianca": 0.65,
                    },
                    {
                        "cnpj": "59764126000266",
                        "entity_name": "BETA LTDA",
                        "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                        "tipologias": ["PAGAMENTO_SEM_LASTRO"],
                        "status_cgu": "CONFIRMADA",
                        "dano_brl": 50000.0,
                        "evidencia_literal": "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo",
                        "confianca": 0.88,
                    },
                ]
            }

        def _verdict_for(cnpj: str):
            if cnpj == "34816295000190":
                return {
                    "cnpj": "34816295000190",
                    "entity_name": "FORNECEDOR COTADO SA",
                    "mantem_alvo": False,
                    "papel_final": "FORNECEDOR_COTACAO_REFERENCIA",
                    "tipologias_finais": [],
                    "status_cgu_final": "AFASTADA",
                    "dano_brl_final": 0.0,
                    "evidencia_literal": "um dos fornecedores cotados pelo Instituto (CNPJ 34.816.295/0001-90)",
                    "confianca_final": 0.96,
                    "justificativa_juiz": "Empresa citada apenas como cotação de referência.",
                }
            if cnpj == "12345678000195":
                return {
                    "cnpj": "12345678000195",
                    "entity_name": "ALFA REDES LTDA",
                    "mantem_alvo": True,
                    "papel_final": "ALVO_IRREGULARIDADE_CONFIRMADA",
                    "tipologias_finais": ["SUPERFATURAMENTO_SOBREPRECO"],
                    "status_cgu_final": "CONFIRMADA",
                    "dano_brl_final": 120000.0,
                    "evidencia_literal": "sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                    "confianca_final": 0.95,
                    "justificativa_juiz": "Imputação direta confirmada no texto.",
                }
            return {
                "cnpj": "59764126000266",
                "entity_name": "BETA LTDA",
                "mantem_alvo": True,
                "papel_final": "ALVO_IRREGULARIDADE_CONFIRMADA",
                "tipologias_finais": ["PAGAMENTO_SEM_LASTRO"],
                "status_cgu_final": "CONFIRMADA",
                "dano_brl_final": 50000.0,
                "evidencia_literal": "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo",
                "confianca_final": 0.95,
                "justificativa_juiz": "Pagamento antecipado sem lastro confirmado.",
            }

        fail_batch = False

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            tag = body.get("job_tag", "")
            call_tags.append(tag)
            if tag.startswith("digest-"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_01",
                        "latency_ms": 40,
                        "parsed_json": {
                            "tem_irregularidade_confirmada": True,
                            "gravidade_relatorio": "IRREGULARIDADE_GRAVE_COM_EMPRESA",
                            "orgao_auditado_tipo": "Instituto Federal",
                            "resumo_forense": "Sobrepreço e pagamento sem lastro.",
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
                        "latency_ms": 50,
                        "parsed_json": _triage_payload(),
                    },
                )
            if tag.startswith("judge-batch-"):
                if fail_batch:
                    return httpx.Response(500, text="Temporary batch parse failure")
                # Intentionally omit 59764126000266 to exercise unit retry path
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.6-flash",
                        "key_alias": "key_03",
                        "latency_ms": 110,
                        "parsed_json": {
                            "vereditos": [
                                _verdict_for("12345678000195"),
                                _verdict_for("34816295000190"),
                            ]
                        },
                    },
                )
            prompt_txt = body.get("prompt", "")
            target_cnpj = next(
                c for c in ("12345678000195", "34816295000190", "59764126000266") if c in prompt_txt
            )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "model_id": "gemini-3.6-flash",
                    "key_alias": "key_04",
                    "latency_ms": 70,
                    "parsed_json": _verdict_for(target_cnpj),
                },
            )

        args = argparse.Namespace(
            gateway_url="http://gateway.local",
            micro_batch_size=8,
            judge_batch_size=6,
            fuse_digest_triage=False,
            prompt_version="v2.2",
            skip_judge=False,
            overwrite=True,
        )

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await process_single_report(2001175, conn, client, asyncio.Semaphore(4), args)

        # Scenario 1: batch returns 2/3 CNPJs + 1 unitary retry
        res = asyncio.run(_run())
        assert call_tags.count("judge-batch-v2.2") == 1
        assert call_tags.count("judge-retry-v2.2") == 1
        assert res["judge_batch_calls"] == 1
        assert res["api_calls_saved"] == 1
        assert res["judge_reviewed"] == 3
        assert res["judge_overrides"] == 1
        assert res["confirmed_targets"] == 2
        assert res["quotes_verified"] == 3

        quoted = conn.execute(
            "SELECT entity_role_llm, judge_overrode FROM entity_llm_judgments WHERE cnpj = '34816295000190' AND prompt_version = 'v2.2'"
        ).fetchone()
        assert quoted["entity_role_llm"] == "FORNECEDOR_COTACAO_REFERENCIA"
        assert quoted["judge_overrode"] == 1

        # Scenario 2: batch HTTP 500 -> graceful unitary fallback for all 3 entities
        call_tags.clear()
        fail_batch = True
        res_fb = asyncio.run(_run())
        assert call_tags.count("judge-batch-v2.2") == 1
        assert call_tags.count("judge-fallback-v2.2") == 3
        assert res_fb["judge_reviewed"] == 3
        assert res_fb["confirmed_targets"] == 2
    finally:
        conn.close()


def test_fused_stage_0a_single_call_and_fallback(tmp_path):
    """Verifies single-call Stage 0+A fusion, clean raw_json separation, HTTP 500 fallback, and size guard."""
    conn, _ = _seed_sample_db(tmp_path)
    try:
        seen_tags = []
        fail_fused = False

        digest_obj = {
            "tem_irregularidade_confirmada": True,
            "gravidade_relatorio": "IRREGULARIDADE_GRAVE_COM_EMPRESA",
            "orgao_auditado_tipo": "Instituto Federal",
            "resumo_forense": "Sobrepreço de R$ 120 mil identificado.",
            "achados": [
                {
                    "titulo": "Sobrepreço na ARP 14/2025",
                    "tipologia": "SUPERFATURAMENTO_SOBREPRECO",
                    "descricao": "Sobrepreço apontado contra ALFA REDES LTDA.",
                    "valor_dano_brl": 120000.0,
                    "cnpjs_envolvidos": ["12345678000195", "34816295000190"],
                    "evidencia_literal": "Evidenciou-se sobrepreço de R$ 120.000,00 pela contratada ALFA REDES LTDA",
                }
            ],
            "entidades_citadas": [
                {"nome": "ALFA REDES LTDA", "cnpj": "12345678000195", "papel": "ALVO_IRREGULARIDADE_CONFIRMADA"},
                {"nome": "FORNECEDOR COTADO SA", "cnpj": "34816295000190", "papel": "FORNECEDOR_COTACAO_REFERENCIA"},
            ],
            "recomendacoes_chave": ["Instaurar TCE."],
        }
        julgamentos_list = [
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
                "papel": "ALVO_IRREGULARIDADE_CONFIRMADA",
                "tipologias": ["PAGAMENTO_SEM_LASTRO"],
                "status_cgu": "CONFIRMADA",
                "dano_brl": 50000.0,
                "evidencia_literal": "pagamento antecipado sem comprovação em favor da empresa da tabela abaixo",
                "confianca": 0.91,
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            tag = body.get("job_tag", "")
            seen_tags.append(tag)
            if tag.startswith("fused-0a-"):
                if fail_fused:
                    return httpx.Response(500, text="Fused output truncated")
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_01",
                        "latency_ms": 95,
                        "parsed_json": {
                            "relatorio": digest_obj,
                            "julgamentos": julgamentos_list,
                        },
                    },
                )
            if tag.startswith("digest-"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "model_id": "gemini-3.5-flash-lite",
                        "key_alias": "key_01",
                        "latency_ms": 40,
                        "parsed_json": digest_obj,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "model_id": "gemini-3.5-flash-lite",
                    "key_alias": "key_02",
                    "latency_ms": 50,
                    "parsed_json": {"julgamentos": julgamentos_list},
                },
            )

        args = argparse.Namespace(
            gateway_url="http://gateway.local",
            micro_batch_size=8,
            fuse_digest_triage=True,
            fuse_max_entities=8,
            prompt_version="v2.2",
            skip_judge=True,
            overwrite=True,
        )

        async def _run(run_args):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await process_single_report(2001175, conn, client, asyncio.Semaphore(4), run_args)

        # Scenario 1: happy path (1 fused call for both Digest and Triage)
        res = asyncio.run(_run(args))
        assert seen_tags == ["fused-0a-v2.2"]
        assert res["fused_0a"] is True
        assert res["api_calls_saved"] == 1
        assert res["digest_ok"] is True
        assert res["entities_judged"] == 3
        assert res["confirmed_targets"] == 2

        ext = conn.execute(
            "SELECT raw_json, findings_json FROM report_llm_extractions WHERE report_id = 2001175 AND prompt_version = 'v2.2'"
        ).fetchone()
        raw_saved = json.loads(ext["raw_json"])
        assert "julgamentos" not in raw_saved
        assert raw_saved["gravidade_relatorio"] == "IRREGULARIDADE_GRAVE_COM_EMPRESA"
        findings_saved = json.loads(ext["findings_json"])
        assert findings_saved[0]["cnpjs_envolvidos"] == ["12345678000195"]

        # Scenario 2: fused HTTP 500 -> clean fallback to separate digest- + triage-
        seen_tags.clear()
        fail_fused = True
        res_fb = asyncio.run(_run(args))
        assert seen_tags[0] == "fused-0a-v2.2"
        assert set(seen_tags[1:]) == {"digest-v2.2", "triage-v2.2"}
        assert res_fb["fused_0a"] is False
        assert res_fb["digest_ok"] is True
        assert res_fb["entities_judged"] == 3

        # Scenario 3: entity count (3) > fuse_max_entities (2) -> bypass fusion completely
        seen_tags.clear()
        fail_fused = False
        args_guard = argparse.Namespace(**{**vars(args), "fuse_max_entities": 2})
        res_guard = asyncio.run(_run(args_guard))
        assert all(not t.startswith("fused-0a-") for t in seen_tags)
        assert set(seen_tags) == {"digest-v2.2", "triage-v2.2"}
        assert res_guard["fused_0a"] is False
    finally:
        conn.close()


def test_cli_defaults_enable_quota_optimizations():
    """Verifies CLI default flags activate quota optimizations while retaining v2.2 checkpoint."""
    from scripts.enrich_reports_v2 import build_arg_parser

    parser = build_arg_parser()
    defaults = parser.parse_args([])
    assert defaults.prompt_version == "v2.2"
    assert defaults.micro_batch_size == 8
    assert defaults.judge_batch_size == 6
    assert defaults.fuse_digest_triage is True
    assert defaults.fuse_max_entities == 8
    assert defaults.prefilter_public_organs is True

    overridden = parser.parse_args(
        ["--no-fuse-digest-triage", "--judge-batch-size", "1", "--fuse-max-entities", "5"]
    )
    assert overridden.fuse_digest_triage is False
    assert overridden.judge_batch_size == 1
    assert overridden.fuse_max_entities == 5
