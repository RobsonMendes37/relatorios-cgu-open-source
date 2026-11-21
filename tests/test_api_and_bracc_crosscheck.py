"""Tests for FastAPI endpoints and the 4-layer BR-ACC cross-check."""

import sqlite3
import pytest
from fastapi.testclient import TestClient
from pathlib import Path

from src.cgu_lakehouse.database.db import init_db
from src.cgu_lakehouse.api.app import app
from src.cgu_lakehouse.parsers.embeddings import generate_embedding, vector_to_blob


@pytest.fixture
def test_client(tmp_path: Path, monkeypatch):
    """Sets up an isolated SQLite test database and patches get_connection."""
    db_file = tmp_path / "test_cgu.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    init_db(conn)

    # Insert mock reports and entities for testing
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO reports (id, title, audited_unit, published_year, uf, page_count, pdf_url, status, quality_score)
        VALUES (9001, 'Auditoria Obras BR-101', 'DNIT', 2024, 'DF', 10, 'http://eaud/9001', 'INDEXED', 95)
        """
    )
    cursor.execute(
        """
        INSERT INTO reports (id, title, audited_unit, published_year, uf, page_count, pdf_url, status, quality_score)
        VALUES (9002, 'Auditoria Hospital Regional', 'MS', 2023, 'SP', 15, 'http://eaud/9002', 'INDEXED', 90)
        """
    )

    # Layer 1 test: CNPJ Exato (14 digits)
    cursor.execute(
        """
        INSERT INTO report_entities (
            report_id, page_number, section_type, entity_type, raw_value,
            normalized_value, cnpj_root, entity_name, canonical_name,
            entity_role, infraction_category, bracc_trail_group, is_negated,
            confidence_score, context_snippet
        ) VALUES (
            9001, 3, 'RESULTADOS_EXAMES', 'CNPJ', '00.000.000/0001-91',
            '00000000000191', '00000000', 'CONSTRUTORA ALFA LTDA', 'construtora alfa',
            'ALVO_ACHADO', 'SUPERFATURAMENTO_SOBREPRECO', 'TRILHA_SOBREPRECO_SUPERFATURAMENTO', 0,
            1.0, 'Superfaturamento no contrato de terraplanagem.'
        )
        """
    )

    # Layer 2 test: Branch CNPJ (Root Match 8 digits: root '11222333' for branch '0002')
    cursor.execute(
        """
        INSERT INTO report_entities (
            report_id, page_number, section_type, entity_type, raw_value,
            normalized_value, cnpj_root, entity_name, canonical_name,
            entity_role, infraction_category, bracc_trail_group, is_negated,
            confidence_score, context_snippet
        ) VALUES (
            9001, 7, 'RESULTADOS_EXAMES', 'CNPJ', '11.222.333/0002-62',
            '11222333000262', '11222333', 'BETA ENGENHARIA FILIAL', 'beta engenharia filial',
            'ALVO_ACHADO', 'DIRECIONAMENTO_LICITACAO', 'TRILHA_DIRECIONAMENTO_RESTRICAO', 0,
            1.0, 'Direcionamento no edital em favor da filial.'
        )
        """
    )

    # Layer 3 test: Canonical Name Match (No CNPJ in entity, only canonical name)
    cursor.execute(
        """
        INSERT INTO report_entities (
            report_id, page_number, section_type, entity_type, raw_value,
            normalized_value, cnpj_root, entity_name, canonical_name,
            entity_role, infraction_category, bracc_trail_group, is_negated,
            confidence_score, context_snippet
        ) VALUES (
            9002, 5, 'RESULTADOS_EXAMES', 'RAZAO_SOCIAL', 'GAMA EQUIPAMENTOS MEDICOS LTDA',
            'gama equipamentos medicos', NULL, 'GAMA EQUIPAMENTOS MEDICOS LTDA', 'gama equipamentos medicos',
            'ALVO_ACHADO', 'PAGAMENTO_SEM_COMPROVACAO', 'TRILHA_LIQUIDACAO_PAGAMENTO', 0,
            0.90, 'Pagamento realizado sem ateste de entrega dos aparelhos.'
        )
        """
    )

    # Layer 4 test: FTS5 and Contract
    cursor.execute(
        """
        INSERT INTO fts_search (report_id, page_number, source_type, title, audited_unit, content)
        VALUES (9002, 8, 'PAGE', 'Auditoria Hospital Regional', 'MS', 'A empresa ZETA TECNOLOGIA E SERVICOS foi citada na execucao.')
        """
    )
    cursor.execute(
        """
        INSERT INTO report_entities (
            report_id, page_number, section_type, entity_type, raw_value,
            normalized_value, cnpj_root, entity_role, infraction_category,
            bracc_trail_group, is_negated, confidence_score, context_snippet
        ) VALUES (
            9002, 8, 'RESULTADOS_EXAMES', 'CONTRATO', 'Contrato 45/2023',
            '45/2023', NULL, 'ALVO_ACHADO', 'ALTERACAO_CONTRATUAL_ACRESCIMO',
            'TRILHA_ADITIVOS_CONTRATUAIS', 0, 0.95, 'Aditivo contratual irregular.'
        )
        """
    )

    cursor.execute(
        """
        INSERT INTO report_llm_extractions (
            report_id, prompt_version, model_id, key_alias, has_confirmed_irregularity,
            report_severity, executive_summary_forensic, findings_json, entities_json,
            recommendations_json, latency_ms, status
        ) VALUES (
            9001, 'v2.2', 'gemini-3.5-flash-lite', 'key_01', 1,
            'IRREGULARIDADE_GRAVE_COM_EMPRESA', 'Superfaturamento confirmado na BR-101.',
            '[{"titulo": "Superfaturamento", "tipologia": "SUPERFATURAMENTO_SOBREPRECO", "valor_dano_brl": 250000.0}]',
            '[{"nome": "CONSTRUTORA ALFA LTDA", "cnpj": "00000000000191", "papel": "ALVO_IRREGULARIDADE_CONFIRMADA"}]',
            '["Instaurar TCE"]', 1200, 'OK'
        )
        """
    )
    cursor.execute(
        """
        INSERT INTO entity_llm_judgments (
            report_id, cnpj, prompt_version, entity_name, triage_model_id, judge_model_id,
            entity_role_llm, typologies_json, cgu_status, damage_brl, literal_quote,
            quote_verified, confidence, judge_reviewed, judge_overrode, judge_rationale,
            bracc_aligned_trails_json
        ) VALUES (
            9001, '00000000000191', 'v2.2', 'CONSTRUTORA ALFA LTDA',
            'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite',
            'ALVO_IRREGULARIDADE_CONFIRMADA', '["SUPERFATURAMENTO_SOBREPRECO"]',
            'CONFIRMADA', 250000.0, 'Superfaturamento no contrato de terraplanagem.',
            1, 0.96, 1, 0, 'Imputação confirmada com dano quantificado.',
            '["SOBREPRECO", "outliers_preco_compras"]'
        )
        """
    )

    conn.commit()
    conn.close()

    # Monkeypatch get_connection to return this test DB
    def mock_get_conn():
        c = sqlite3.connect(str(db_file))
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON;")
        return c

    monkeypatch.setattr("src.cgu_lakehouse.api.app.get_connection", mock_get_conn)
    return TestClient(app)


def test_portal_and_health(test_client: TestClient):
    # GET /
    res_portal = test_client.get("/")
    assert res_portal.status_code == 200
    assert "CGU Audit Lakehouse" in res_portal.text

    # GET /api/v1/health
    res_health = test_client.get("/api/v1/health")
    assert res_health.status_code == 200
    assert res_health.json()["status"] == "healthy"


def test_stats_and_reports_api(test_client: TestClient):
    # GET /api/v1/stats
    res_stats = test_client.get("/api/v1/stats")
    assert res_stats.status_code == 200
    stats = res_stats.json()
    assert stats["total_reports"] >= 2
    assert stats["indexed_reports"] >= 2

    # GET /api/v1/reports
    res_reps = test_client.get("/api/v1/reports?limit=10")
    assert res_reps.status_code == 200
    assert len(res_reps.json()["data"]) == 2

    # GET /api/v1/reports/9001
    res_det = test_client.get("/api/v1/reports/9001")
    assert res_det.status_code == 200
    detail = res_det.json()
    assert detail["report"]["id"] == 9001
    assert len(detail["entities"]) >= 2


def test_crosscheck_4_layers(test_client: TestClient):
    # 1. Match Layer 1: CNPJ Exato
    res_l1 = test_client.post(
        "/api/v1/forensic/cross-check",
        json={"vendors": [{"cnpj": "00.000.000/0001-91", "name": "Qualquer Nome"}]},
    )
    assert res_l1.status_code == 200
    m1 = res_l1.json()["results"][0]["matches"][0]
    assert m1["match_layer"] == "MATCH_1_CNPJ_EXACT"
    assert m1["report_id"] == 9001

    # 2. Match Layer 2: CNPJ Root (Query has Headquarters 0001, DB has Branch 0002)
    res_l2 = test_client.post(
        "/api/v1/forensic/cross-check",
        json={"vendors": [{"cnpj": "11.222.333/0001-00", "name": "Beta Matriz"}]},
    )
    assert res_l2.status_code == 200
    m2 = res_l2.json()["results"][0]["matches"][0]
    assert m2["match_layer"] == "MATCH_2_CNPJ_ROOT_8"
    assert m2["report_id"] == 9001

    # 3. Match Layer 3: Canonical Name Match
    res_l3 = test_client.post(
        "/api/v1/forensic/cross-check",
        json={"vendors": [{"name": "Gama Equipamentos Médicos S/A"}]},
    )
    assert res_l3.status_code == 200
    m3 = res_l3.json()["results"][0]["matches"][0]
    assert m3["match_layer"] == "MATCH_3_CANONICAL_NAME"
    assert m3["report_id"] == 9002

    # 4. Match Layer 4: Contract Match
    res_l4 = test_client.post(
        "/api/v1/forensic/cross-check",
        json={"vendors": [{"contract_number": "45/2023"}]},
    )
    assert res_l4.status_code == 200
    m4 = res_l4.json()["results"][0]["matches"][0]
    assert m4["match_layer"] == "MATCH_4_REVERSE_FTS_AND_CONTRACT"
    assert m4["report_id"] == 9002


def test_llm_v2_api_export_and_hybrid_crosscheck(test_client: TestClient):
    # 1. Stats includes llm_enrichment block
    st = test_client.get("/api/v1/stats").json()
    assert st["llm_enrichment"]["enriched_reports"] == 1
    assert st["llm_enrichment"]["confirmed_targets"] == 1
    assert "v2.2" in st["llm_enrichment"]["prompt_versions"]

    # 2. Report detail includes llm_extractions and llm_judgments
    det = test_client.get("/api/v1/reports/9001").json()
    assert len(det["llm_extractions"]) == 1
    assert det["llm_extractions"][0]["report_severity"] == "IRREGULARIDADE_GRAVE_COM_EMPRESA"
    assert len(det["llm_judgments"]) == 1
    assert det["llm_judgments"][0]["entity_role_llm"] == "ALVO_IRREGULARIDADE_CONFIRMADA"
    assert det["llm_judgments"][0]["quote_verified"] is True

    # 3. Forensic cross-check attaches llm_judgment for BR-ACC backend
    cc = test_client.post(
        "/api/v1/forensic/cross-check",
        json={"vendors": [{"cnpj": "00.000.000/0001-91", "name": "Construtora Alfa"}]},
    ).json()
    v_res = cc["results"][0]
    assert v_res["llm_confirmed_targets_count"] == 1
    m_llm = v_res["matches"][0]["llm_judgment"]
    assert m_llm is not None
    assert m_llm["entity_role_llm"] == "ALVO_IRREGULARIDADE_CONFIRMADA"
    assert m_llm["damage_brl"] == 250000.0
    assert "SOBREPRECO" in m_llm["bracc_aligned_trails"]

    # 4. Open-source export endpoints /api/v1/llm/targets and /api/v1/llm/company/{cnpj}
    targets = test_client.get("/api/v1/llm/targets?uf=DF&quote_verified_only=true").json()
    assert targets["count"] == 1
    assert targets["data"][0]["cnpj"] == "00000000000191"

    dossier = test_client.get("/api/v1/llm/company/00.000.000/0001-91").json()
    assert dossier["summary"]["llm_confirmed_targets_count"] == 1
    assert dossier["summary"]["llm_max_damage_brl"] == 250000.0
    assert "SOBREPRECO" in dossier["summary"]["bracc_aligned_trails"]
