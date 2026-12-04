"""
V2 Parallel LLM Enrichment Pipeline for CGU Audit Lakehouse.

Architecture:
1. Reads compact Report Digests & signal-ranked Entity Evidence Packs from SQLite (never mutating raw tables).
2. Calls llm-key-gateway asynchronously in parallel:
   - Stage 0 (Report Digest): full forensic summary, report_severity, findings, damages, entities, recommendations -> report_llm_extractions.
   - Stage A (Micro-Batch Triage): classifies every CNPJ with evidence pack, clean entity_name & literal quote grounding -> entity_llm_judgments.
   - Optional Stage 0+A Fusion: handles both Digest and Triage in 1 Flash-Lite call for small reports (<= fuse_max_entities).
   - Stage B (Adversarial Judge): challenges every ALVO_IRREGULARIDADE_CONFIRMADA / PARTICIPANTE_CONLUIO_COTACAO / inconclusive / damaged / low-confidence / unverified-quote entity on stronger models (with optional intra-report micro-batching).
3. Preserves all legacy regex scripts & tables intact alongside immutable v2 LLM provenance.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cgu_lakehouse.config import DB_PATH
from cgu_lakehouse.database.db import get_connection
from cgu_lakehouse.llm.evidence_builder import (
    build_entity_evidence_pack,
    build_report_digest,
    verify_quote_grounding,
)
from cgu_lakehouse.llm.schemas import (
    CGUStatus,
    EntityBatchResponse,
    EntityJudgmentItem,
    EntityRoleLLM,
    FusedDigestAndTriageResponse,
    GEMINI_ENTITY_BATCH_SCHEMA,
    GEMINI_FUSED_DIGEST_TRIAGE_SCHEMA,
    GEMINI_JUDGE_BATCH_SCHEMA,
    GEMINI_JUDGE_SCHEMA,
    GEMINI_REPORT_DIGEST_SCHEMA,
    JudgeBatchResponse,
    JudgeVerdict,
    ReportDigestExtraction,
    align_trails_for_typologies,
)
from cgu_lakehouse.parsers.validators import is_public_organ_name

PILOT_REPORT_IDS = [
    2001175,
    1197591,
    1257715,
    2012274,
    1977660,
    1811701,
    2018452,
    865256,
    860082,
    2017780,
]

_RE_NOISY_PROCESS = re.compile(r"^\s*\d+\s*/")
_INVALID_ENTITY_NAMES = {
    "",
    "N/D",
    "ND",
    "NA",
    "N/A",
    "-",
    "DESCONHECIDO",
    "NAO INFORMADO",
    "NÃO INFORMADO",
    "NONE",
    "NULL",
}

DIGEST_SYSTEM_PROMPT = (
    "Você é um Auditor-Chefe Forense da Controladoria-Geral da União (CGU). "
    "Analise o dossiê do relatório oficial da CGU e extraia ESTRUTURADAMENTE: "
    "1) se há irregularidade confirmada e a gravidade_relatorio EXATA entre: "
    "'NENHUMA' (sem achado), 'FALHA_FORMAL_GESTOR' (apenas falha administrativa/formal de controle interno ou fiscalização do gestor público, sem fraude nem dano/sobrepreço de empresa privada) ou "
    "'IRREGULARIDADE_GRAVE_COM_EMPRESA' (fraude, sobrepreço, superfaturamento, direcionamento, conluio, pagamento sem lastro ou desvio envolvendo empresa/entidade privada ou OS); "
    "2) tipo de órgão auditado; 3) resumo forense objetivo; "
    "4) lista de achados/constatações com tipologia canônica, valor de dano em BRL (número), "
    "modalidade/contrato/processo, cnpjs_envolvidos e CITAÇÃO LITERAL copiada exatamente do trecho. "
    "REGRA ESTRITA para achados[].cnpjs_envolvidos: inclua APENAS CNPJs de responsáveis, beneficiários irregulares ou participantes de conluio no achado; NUNCA inclua em cnpjs_envolvidos empresas citadas apenas como cotação legítima/referência de mercado ou órgãos públicos auditados; "
    "5) entidades privadas e públicas citadas com seu papel real; 6) recomendações-chave. "
    "Nunca invente CNPJs ou trechos não presentes no texto."
)

TRIAGE_SYSTEM_PROMPT = (
    "Você é um Especialista em Auditoria Pública Brasileira e Detecção de Fraudes (CGU / TCU). "
    "Para CADA bloco [ENTIDADE i] (com CNPJ e Evidence Pack), extraia em 'entity_name' a razão social/nome exato associado EXCLUSIVAMENTE àquele CNPJ no texto (nunca copie o nome de outra empresa/órgão vizinho nem número de processo/pregão) e classifique o papel REAL daquela empresa:\n"
    "- ALVO_IRREGULARIDADE_CONFIRMADA (status_cgu=CONFIRMADA): empresa/entidade privada acusada, favorecida ou contratada com irregularidade/dano/infração confirmada pela CGU (inclui pagamentos sem comprovação da regular aplicação à contratada e violação comprovada a princípios como impessoalidade/moralidade).\n"
    "- PARTICIPANTE_CONLUIO_COTACAO (status_cgu=CONFIRMADA): empresa que enviou cotação/proposta simulada ou fraudulenta, possui sócios/endereço/IP em comum com concorrentes, CNPJ baixado/inapto/de fachada, ou participou de montagem/conluio em pesquisa de preços ou dispensa.\n"
    "- INDICIO_EM_APURACAO (status_cgu=INCONCLUSIVA): irregularidade ainda em apuração, contraditório ou recomendação preventiva sem imputação definitiva.\n"
    "- FORNECEDOR_COTACAO_REFERENCIA (status_cgu=AFASTADA): empresa citada APENAS em pesquisa de preços legítima, orçamento referencial idôneo ou ata/pregão paradigma de mercado sem indício de conluio.\n"
    "- BENEFICIARIO_CONTRATADO_REGULAR: contratada/participante regular sem irregularidade imputada a ela (PROIBIDO usar BENEFICIARIO_CONTRATADO_REGULAR quando o texto apontar impropriedade, violação de impessoalidade/moralidade, dano ou pagamento não comprovado envolvendo a entidade — nesses casos use ALVO_IRREGULARIDADE_CONFIRMADA ou INDICIO_EM_APURACAO e NUNCA combine papel regular com status_cgu=INCONCLUSIVA!).\n"
    "- ORGAO_PUBLICO: órgão público, prefeitura, fundo municipal, ministério, universidade/instituto federal ou entidade estatal.\n"
    "- DEFESA_ACOLHIDA (status_cgu=AFASTADA): responsabilidade formalmente afastada ou justificativa acolhida pela CGU.\n"
    "- OUTRO: menção incidental.\n"
    "OBRIGATÓRIO: devolva exatamente 1 julgamento por CNPJ informado, preencha 'entity_name' com o nome limpo extraído do texto, e preencha evidencia_literal com uma frase CONTÍNUA copiada literalmente do Evidence Pack correspondente (15 a 220 caracteres). Ao citar tabela, copie UMA única linha contínua da tabela (nunca junte o título da tabela com uma linha distante pulando colunas)."
)

JUDGE_SYSTEM_PROMPT = (
    "Você é o JUIZ ADVERSARIAL SÊNIOR da Auditoria CGU. Sua missão é evitar falsos positivos E falsos negativos na rotulagem de empresas. "
    "Examine com ceticismo o rótulo sugerido na Triagem e confira no Evidence Pack:\n"
    "1) Cotação legítima vs. Conluio: se a empresa foi apenas referência idônea de preço/ata sem vínculo suspeito, rebaixe para FORNECEDOR_COTACAO_REFERENCIA (mantem_alvo=false); se houver evidência de proposta fictícia, simulação, sócios em comum ou CNPJ inapto/baixado, confirme PARTICIPANTE_CONLUIO_COTACAO (mantem_alvo=true, status_cgu_final=CONFIRMADA).\n"
    "2) Trata-se de órgão público, autarquia, universidade/IF, UASG, fundo municipal ou unidade gestora? Se sim -> ORGAO_PUBLICO (mantem_alvo=false).\n"
    "3) O achado trata apenas de falha interna/formal do gestor público sem participação, benefício irregular ou pagamento sem comprovação à empresa? Se houver pagamento não comprovado à empresa ou violação a impessoalidade/moralidade imputada à entidade, NÃO deixe como BENEFICIARIO_CONTRATADO_REGULAR: classifique como ALVO_IRREGULARIDADE_CONFIRMADA (mantem_alvo=true) ou INDICIO_EM_APURACAO conforme o texto.\n"
    "4) A irregularidade citada pertence a OUTRA empresa mencionada no mesmo parágrafo/tabela?\n"
    "5) A defesa foi acolhida ou o prejuízo foi elidido?\n"
    "Confirme ou corrija 'entity_name' para a razão social exata daquele CNPJ no texto (nunca número de processo ou nome de empresa vizinha). Ao citar tabela, copie UMA única linha contínua da tabela sem pular colunas. "
    "Se o papel ALVO_IRREGULARIDADE_CONFIRMADA ou PARTICIPANTE_CONLUIO_COTACAO resistir à auditoria, mantenha mantem_alvo=true e forneça a melhor evidencia_literal contínua do texto; "
    "caso contrário, corrija mantem_alvo=false e ajuste papel_final/status_cgu_final com justificativa objetiva."
)

FUSED_DIGEST_TRIAGE_SYSTEM_PROMPT = (
    "Você é Auditor-Chefe Forense e Especialista em Detecção de Fraudes da Controladoria-Geral da União (CGU). "
    "Nesta chamada única, execute com total consistência interna duas tarefas complementares e devolva JSON estrito com as chaves 'relatorio' e 'julgamentos':\n\n"
    "=== TAREFA 1 ('relatorio' — Stage 0 Dossiê Forense) ===\n"
    f"{DIGEST_SYSTEM_PROMPT}\n\n"
    "=== TAREFA 2 ('julgamentos' — Stage A Triagem por Entidade) ===\n"
    f"{TRIAGE_SYSTEM_PROMPT}\n\n"
    "REGRAS DE COERÊNCIA INTERNA: mantenha perfeita consistência entre 'relatorio' e 'julgamentos' "
    "(nunca aponte em achados[].cnpjs_envolvidos uma empresa que foi classificada como FORNECEDOR_COTACAO_REFERENCIA ou ORGAO_PUBLICO); "
    "retorne exatamente 1 item em 'julgamentos' para cada bloco [ENTIDADE i] usando os 14 dígitos puros em 'cnpj', e copie 'evidencia_literal' de cada julgamento exclusivamente do Evidence Pack correspondente àquele CNPJ."
)

JUDGE_BATCH_SYSTEM_PROMPT = (
    "Você é o JUIZ ADVERSARIAL SÊNIOR da Auditoria CGU, avaliando em lote múltiplas entidades escaladas do MESMO relatório CGU. "
    "Examine com rigor e independência cada bloco [AUDITORIA_JUIZ i], aplicando TODAS as regras abaixo a cada entidade:\n"
    "1) Cotação legítima vs. Conluio: se a empresa foi apenas referência idônea de preço/ata sem vínculo suspeito, rebaixe para FORNECEDOR_COTACAO_REFERENCIA (mantem_alvo=false); se houver evidência de proposta fictícia, simulação, sócios em comum ou CNPJ inapto/baixado, confirme PARTICIPANTE_CONLUIO_COTACAO (mantem_alvo=true, status_cgu_final=CONFIRMADA).\n"
    "2) Trata-se de órgão público, autarquia, universidade/IF, UASG, fundo municipal ou unidade gestora? Se sim -> ORGAO_PUBLICO (mantem_alvo=false).\n"
    "3) O achado trata apenas de falha interna/formal do gestor público sem participação, benefício irregular ou pagamento sem comprovação à empresa? Se houver pagamento não comprovado à empresa ou violação a impessoalidade/moralidade imputada à entidade, NÃO deixe como BENEFICIARIO_CONTRATADO_REGULAR: classifique como ALVO_IRREGULARIDADE_CONFIRMADA (mantem_alvo=true) ou INDICIO_EM_APURACAO conforme o texto.\n"
    "4) A irregularidade citada pertence a OUTRA empresa mencionada no mesmo parágrafo/tabela?\n"
    "5) A defesa foi acolhida ou o prejuízo foi elidido?\n"
    "REGRAS DO LOTE ADVERSARIAL:\n"
    "- Aproveite o contraste entre blocos do mesmo relatório quando pertinente (por exemplo, separar a contratada responsabilizada de uma empresa citada apenas como cotação de referência no mesmo achado/tabela).\n"
    "- NUNCA misture CNPJs, nomes, valores de dano ou citações entre blocos diferentes.\n"
    "- Confirme ou corrija 'entity_name' para a razão social exata daquele CNPJ no texto (nunca número de processo ou nome de empresa vizinha). Ao citar tabela, copie UMA única linha contínua sem pular colunas.\n"
    "- Devolva JSON estrito com a chave 'vereditos' contendo EXATAMENTE 1 veredito por CNPJ informado (14 dígitos puros no campo 'cnpj'), e preencha 'evidencia_literal' com trecho contínuo copiado exclusivamente do Evidence Pack daquele CNPJ."
)


def _pick_clean_entity_name(*candidates: Optional[str]) -> Optional[str]:
    for cand in candidates:
        clean = re.sub(r"\s+", " ", (cand or "")).strip(" -:;.,")
        if not clean or clean.upper() in _INVALID_ENTITY_NAMES:
            continue
        if _RE_NOISY_PROCESS.match(clean):
            continue
        if sum(1 for ch in clean if ch.isalpha()) < 3:
            continue
        return clean
    return None


def select_target_report_ids(
    conn: sqlite3.Connection,
    *,
    explicit_ids: Optional[List[int]],
    wave: str,
    limit: int,
    prompt_version: str,
    overwrite: bool,
    min_year: Optional[int] = None,
    max_year: Optional[int] = None,
) -> List[int]:
    if explicit_ids:
        return explicit_ids[:limit] if limit > 0 else explicit_ids

    if wave == "pilot":
        return PILOT_REPORT_IDS[:limit] if limit > 0 else list(PILOT_REPORT_IDS)

    where_done = ""
    params: List[Any] = []
    if not overwrite:
        where_done = (
            "AND r.id NOT IN (SELECT report_id FROM report_llm_extractions WHERE prompt_version = ?)"
        )
        params.append(prompt_version)

    where_year = ""
    if min_year is not None:
        where_year += " AND r.published_year >= ?"
        params.append(int(min_year))
    if max_year is not None:
        where_year += " AND r.published_year <= ?"
        params.append(int(max_year))

    if wave == "1":
        sql = f"""
            SELECT r.id FROM reports r
            WHERE r.status = 'INDEXED'
              AND r.id IN (SELECT DISTINCT report_id FROM report_entities WHERE entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE'))
              {where_done}
              {where_year}
            ORDER BY CASE WHEN COALESCE(r.service_type, '') LIKE 'Apura%' THEN 0 ELSE 1 END,
                     r.published_year DESC, r.id DESC
        """
    elif wave == "2":
        sql = f"""
            SELECT r.id FROM reports r
            WHERE r.status = 'INDEXED'
              AND r.id NOT IN (SELECT DISTINCT report_id FROM report_entities WHERE entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE'))
              {where_done}
              {where_year}
            ORDER BY r.published_year DESC, r.id DESC
        """
    else:
        sql = f"""
            SELECT r.id FROM reports r
            WHERE r.status = 'INDEXED'
              {where_done}
              {where_year}
            ORDER BY
                CASE WHEN r.id IN (SELECT DISTINCT report_id FROM report_entities WHERE entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE')) THEN 0 ELSE 1 END,
                CASE WHEN COALESCE(r.service_type, '') LIKE 'Apura%' THEN 0 ELSE 1 END,
                r.published_year DESC, r.id DESC
        """

    if limit > 0:
        sql += f" LIMIT {int(limit)}"
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [int(r[0]) for r in rows]


def get_report_target_cnpjs(conn: sqlite3.Connection, report_id: int) -> List[str]:
    rows = conn.execute(
        """
        SELECT DISTINCT normalized_value
        FROM report_entities
        WHERE report_id = ?
          AND entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE')
          AND source_origin != 'REVERSE_BRACC_LINK'
          AND normalized_value IS NOT NULL
        ORDER BY normalized_value
        """,
        (report_id,),
    ).fetchall()
    return [str(r[0]) for r in rows]


def persist_digest_result(
    conn: sqlite3.Connection,
    *,
    report_id: int,
    prompt_version: str,
    gateway_res: Dict[str, Any],
    parsed: ReportDigestExtraction,
) -> None:
    conn.execute(
        """
        INSERT INTO report_llm_extractions (
            report_id, prompt_version, model_id, key_alias, has_confirmed_irregularity,
            report_severity, executive_summary_forensic, findings_json, entities_json,
            recommendations_json, raw_json, latency_ms, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OK')
        ON CONFLICT(report_id, prompt_version) DO UPDATE SET
            model_id = excluded.model_id,
            key_alias = excluded.key_alias,
            has_confirmed_irregularity = excluded.has_confirmed_irregularity,
            report_severity = excluded.report_severity,
            executive_summary_forensic = excluded.executive_summary_forensic,
            findings_json = excluded.findings_json,
            entities_json = excluded.entities_json,
            recommendations_json = excluded.recommendations_json,
            raw_json = excluded.raw_json,
            latency_ms = excluded.latency_ms,
            status = 'OK',
            created_at = CURRENT_TIMESTAMP
        """,
        (
            report_id,
            prompt_version,
            gateway_res.get("model_id"),
            gateway_res.get("key_alias"),
            1 if parsed.tem_irregularidade_confirmada else 0,
            parsed.gravidade_relatorio,
            parsed.resumo_forense,
            json.dumps([f.model_dump() for f in parsed.achados], ensure_ascii=False),
            json.dumps([e.model_dump() for e in parsed.entidades_citadas], ensure_ascii=False),
            json.dumps(parsed.recomendacoes_chave, ensure_ascii=False),
            json.dumps(gateway_res.get("parsed_json") or {}, ensure_ascii=False),
            int(gateway_res.get("latency_ms") or 0),
        ),
    )
    conn.commit()


def persist_entity_judgments(
    conn: sqlite3.Connection,
    rows: List[Dict[str, Any]],
) -> None:
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO entity_llm_judgments (
            report_id, cnpj, prompt_version, entity_name, triage_model_id, judge_model_id,
            entity_role_llm, typologies_json, cgu_status, damage_brl, literal_quote,
            quote_verified, confidence, judge_reviewed, judge_overrode, judge_rationale,
            bracc_aligned_trails_json, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(report_id, cnpj, prompt_version) DO UPDATE SET
            entity_name = COALESCE(excluded.entity_name, entity_llm_judgments.entity_name),
            triage_model_id = excluded.triage_model_id,
            judge_model_id = excluded.judge_model_id,
            entity_role_llm = excluded.entity_role_llm,
            typologies_json = excluded.typologies_json,
            cgu_status = excluded.cgu_status,
            damage_brl = excluded.damage_brl,
            literal_quote = excluded.literal_quote,
            quote_verified = excluded.quote_verified,
            confidence = excluded.confidence,
            judge_reviewed = excluded.judge_reviewed,
            judge_overrode = excluded.judge_overrode,
            judge_rationale = excluded.judge_rationale,
            bracc_aligned_trails_json = excluded.bracc_aligned_trails_json,
            raw_json = excluded.raw_json,
            created_at = CURRENT_TIMESTAMP
        """,
        [
            (
                r["report_id"],
                r["cnpj"],
                r["prompt_version"],
                r.get("entity_name"),
                r.get("triage_model_id"),
                r.get("judge_model_id"),
                r["entity_role_llm"],
                json.dumps(r["typologies"], ensure_ascii=False),
                r["cgu_status"],
                r["damage_brl"],
                r["literal_quote"],
                1 if r["quote_verified"] else 0,
                r["confidence"],
                1 if r["judge_reviewed"] else 0,
                1 if r["judge_overrode"] else 0,
                r.get("judge_rationale"),
                json.dumps(r["bracc_aligned_trails"], ensure_ascii=False),
                json.dumps(r.get("raw_json") or {}, ensure_ascii=False),
            )
            for r in rows
        ],
    )
    conn.commit()


def _pick_grounded_prefilter_quote(pack: Dict[str, Any]) -> Tuple[str, bool]:
    """Selects a grounded literal excerpt (15-220 chars) from an Evidence Pack."""
    source_text = pack.get("source_text") or ""
    candidates: List[str] = []
    v53_snip = re.sub(r"\s+", " ", (pack.get("v53_evidence_snippet") or "")).strip()
    if v53_snip:
        candidates.append(v53_snip[:220])
    for line in (pack.get("evidence_pack_text") or "").splitlines():
        s = re.sub(r"\s+", " ", line).strip()
        if not s or s.startswith(("CNPJ_ALVO:", "RELATORIO #", "TIPO:", "[PAG ", "[TABELA ", "TITULO_ACHADO:", "PARAGRAFO_ANTERIOR:", "---")):
            continue
        s = re.sub(r"^(?:TRECHO_PROSA:|NARRATIVA_PAG_\d+:)\s*", "", s).strip()
        if len(s) >= 20:
            candidates.append(s[:220])
    for cand in candidates:
        if verify_quote_grounding(cand, source_text):
            return cand, True
    if candidates:
        return candidates[0], False
    fallback = (pack.get("entity_name") or pack.get("formatted_cnpj") or "")[:220]
    return fallback, verify_quote_grounding(fallback, source_text)


async def call_gateway(
    client: httpx.AsyncClient,
    gateway_url: str,
    payload: Dict[str, Any],
    model_candidates: Optional[List[str]] = None,
    fallback_tier: Optional[str] = None,
) -> Dict[str, Any]:
    if not model_candidates:
        resp = await client.post(f"{gateway_url.rstrip('/')}/v1/generate", json=payload)
        resp.raise_for_status()
        return resp.json()

    last_exc: Optional[Exception] = None
    for mid in model_candidates:
        pinned_payload = {
            **payload,
            "tier": payload.get("tier") or "judge",
            "model_id": mid,
            "allow_fallback": False,
        }
        try:
            resp = await client.post(f"{gateway_url.rstrip('/')}/v1/generate", json=pinned_payload)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_exc = exc
            continue
    if fallback_tier:
        fb_payload = {
            **payload,
            "tier": fallback_tier,
            "allow_fallback": True,
        }
        fb_payload.pop("model_id", None)
        resp = await client.post(f"{gateway_url.rstrip('/')}/v1/generate", json=fb_payload)
        resp.raise_for_status()
        return resp.json()
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("No model candidates succeeded")


async def run_stage_a_chunk(
    client: httpx.AsyncClient,
    gateway_url: str,
    packs: List[Dict[str, Any]],
    job_tag: str,
    triage_models: Optional[List[str]] = None,
    triage_fallback_tier: Optional[str] = None,
) -> Tuple[Dict[str, EntityJudgmentItem], Dict[str, Any]]:
    blocks = []
    for idx, p in enumerate(packs, 1):
        blocks.append(f"### [ENTIDADE {idx}] CNPJ={p['cnpj']} ###\n{p['evidence_pack_text']}")
    prompt = (
        f"Analise independentemente as {len(packs)} entidades abaixo e devolva um objeto JSON com a chave "
        f"'julgamentos' contendo exatamente {len(packs)} itens (um para cada CNPJ, usando os 14 dígitos puros no campo 'cnpj').\n\n"
        + "\n\n====================================\n\n".join(blocks)
    )
    gw_res = await call_gateway(
        client,
        gateway_url,
        {
            "prompt": prompt,
            "system_instruction": TRIAGE_SYSTEM_PROMPT,
            "tier": "triage",
            "response_schema": GEMINI_ENTITY_BATCH_SCHEMA,
            "expect_json": True,
            "temperature": 0.05,
            "max_output_tokens": 4096,
            "job_tag": job_tag,
        },
        model_candidates=triage_models,
        fallback_tier=triage_fallback_tier,
    )
    raw = gw_res.get("parsed_json")
    if isinstance(raw, list):
        raw = {"julgamentos": raw}
    parsed = EntityBatchResponse.model_validate(raw or {"julgamentos": []})
    by_cnpj: Dict[str, EntityJudgmentItem] = {}
    for item in parsed.julgamentos:
        digits = "".join(ch for ch in item.cnpj if ch.isdigit())
        if len(digits) == 14:
            item.cnpj = digits
            by_cnpj[digits] = item
    return by_cnpj, gw_res


def _normalize_cnpj_14(raw_cnpj: Any) -> str:
    digits = "".join(ch for ch in str(raw_cnpj or "") if ch.isdigit())
    return digits if len(digits) == 14 else ""


async def run_stage_0a_fused(
    client: httpx.AsyncClient,
    gateway_url: str,
    digest: Dict[str, Any],
    packs: List[Dict[str, Any]],
    job_tag: str,
    triage_models: Optional[List[str]] = None,
    triage_fallback_tier: Optional[str] = None,
) -> Tuple[ReportDigestExtraction, Dict[str, EntityJudgmentItem], Dict[str, Any], Dict[str, Any]]:
    """Executes Stage 0 Digest and Stage A Entity Triage in a single triage-tier call."""
    blocks = [
        f"### [ENTIDADE {idx}] CNPJ={p['cnpj']} ###\n{p['evidence_pack_text']}"
        for idx, p in enumerate(packs, 1)
    ]
    prompt = (
        f"Analise o dossiê completo do relatório CGU e classifique independentemente cada uma das {len(packs)} entidades abaixo.\n"
        f"Devolva um objeto JSON com duas chaves:\n"
        f"- 'relatorio': dossiê forense completo do relatório;\n"
        f"- 'julgamentos': lista com exatamente {len(packs)} itens (um para cada CNPJ abaixo, usando os 14 dígitos puros em 'cnpj').\n\n"
        f"=== PARTE 1: DOSSIÊ DO RELATÓRIO CGU ===\n{digest['digest_text']}\n\n"
        f"=== PARTE 2: ENTIDADES PARA TRIAGEM ({len(packs)} CNPJs) ===\n"
        + "\n\n====================================\n\n".join(blocks)
    )
    gw_res = await call_gateway(
        client,
        gateway_url,
        {
            "prompt": prompt,
            "system_instruction": FUSED_DIGEST_TRIAGE_SYSTEM_PROMPT,
            "tier": "triage",
            "response_schema": GEMINI_FUSED_DIGEST_TRIAGE_SCHEMA,
            "expect_json": True,
            "temperature": 0.05,
            "max_output_tokens": 8192,
            "job_tag": job_tag,
        },
        model_candidates=triage_models,
        fallback_tier=triage_fallback_tier,
    )
    raw = gw_res.get("parsed_json")
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("relatorio"), dict)
        or not isinstance(raw.get("julgamentos"), list)
    ):
        raise ValueError("Fused Stage 0+A response missing required 'relatorio' object or 'julgamentos' list")

    parsed = FusedDigestAndTriageResponse.model_validate(raw)
    expected_cnpjs = {p["cnpj"] for p in packs}
    by_cnpj: Dict[str, EntityJudgmentItem] = {}
    for item in parsed.julgamentos:
        digits = _normalize_cnpj_14(item.cnpj)
        if digits and digits in expected_cnpjs:
            item.cnpj = digits
            by_cnpj[digits] = item

    digest_gw_res = {**gw_res, "parsed_json": raw["relatorio"]}
    return parsed.relatorio, by_cnpj, digest_gw_res, gw_res


def _format_judge_candidate_block(
    pack: Dict[str, Any],
    triage_item: EntityJudgmentItem,
    triage_quote_verified: bool,
) -> str:
    candidate_name = _pick_clean_entity_name(triage_item.entity_name, pack.get("entity_name")) or "N/D"
    return (
        f"PROPOSTA DA TRIAGEM INICIAL:\n"
        f"- CNPJ: {pack['cnpj']} ({pack['formatted_cnpj']})\n"
        f"- Nome sugerido: {candidate_name}\n"
        f"- Papel sugerido: {triage_item.papel}\n"
        f"- Status CGU sugerido: {triage_item.status_cgu}\n"
        f"- Tipologias: {triage_item.tipologias}\n"
        f"- Dano sugerido (R$): {triage_item.dano_brl}\n"
        f"- Confiança: {triage_item.confianca} | Citação literal verificada no texto: {triage_quote_verified}\n"
        f"- Evidência citada na triagem: \"{triage_item.evidencia_literal}\"\n\n"
        f"TEXTO ORIGINAL (EVIDENCE PACK):\n{pack['evidence_pack_text']}"
    )


async def run_stage_b_judge(
    client: httpx.AsyncClient,
    gateway_url: str,
    pack: Dict[str, Any],
    triage_item: EntityJudgmentItem,
    triage_quote_verified: bool,
    job_tag: str,
    tier: str = "judge",
    judge_models: Optional[List[str]] = None,
    judge_fallback_tier: Optional[str] = "triage",
) -> Tuple[JudgeVerdict, Dict[str, Any]]:
    prompt = _format_judge_candidate_block(pack, triage_item, triage_quote_verified)
    gw_res = await call_gateway(
        client,
        gateway_url,
        {
            "prompt": prompt,
            "system_instruction": JUDGE_SYSTEM_PROMPT,
            "tier": tier,
            "response_schema": GEMINI_JUDGE_SCHEMA,
            "expect_json": True,
            "temperature": 0.05,
            "max_output_tokens": 2048,
            "job_tag": job_tag,
        },
        model_candidates=judge_models,
        fallback_tier=judge_fallback_tier,
    )
    verdict = JudgeVerdict.model_validate(gw_res.get("parsed_json") or {})
    verdict.cnpj = pack["cnpj"]
    return verdict, gw_res


async def run_stage_b_judge_batch(
    client: httpx.AsyncClient,
    gateway_url: str,
    candidates: List[Tuple[Dict[str, Any], EntityJudgmentItem, bool]],
    job_tag: str,
    tier: str = "judge",
    judge_models: Optional[List[str]] = None,
    judge_fallback_tier: Optional[str] = "triage",
) -> Tuple[Dict[str, JudgeVerdict], Dict[str, Any]]:
    """Audits up to judge_batch_size escalated entities from the same report in 1 Judge call."""
    blocks = [
        f"### [AUDITORIA_JUIZ {idx}] CNPJ={pack['cnpj']} ({pack['formatted_cnpj']}) ###\n"
        + _format_judge_candidate_block(pack, t_item, qv)
        for idx, (pack, t_item, qv) in enumerate(candidates, 1)
    ]
    prompt = (
        f"Audite adversarialmente de forma independente cada uma das {len(candidates)} entidades abaixo do mesmo relatório CGU.\n"
        f"Devolva um objeto JSON com a chave 'vereditos' contendo exatamente {len(candidates)} vereditos "
        f"(um para cada CNPJ listado, usando os 14 dígitos puros no campo 'cnpj').\n\n"
        + "\n\n====================================\n\n".join(blocks)
    )
    gw_res = await call_gateway(
        client,
        gateway_url,
        {
            "prompt": prompt,
            "system_instruction": JUDGE_BATCH_SYSTEM_PROMPT,
            "tier": tier,
            "response_schema": GEMINI_JUDGE_BATCH_SCHEMA,
            "expect_json": True,
            "temperature": 0.05,
            "max_output_tokens": 8192,
            "job_tag": job_tag,
        },
        model_candidates=judge_models,
        fallback_tier=judge_fallback_tier,
    )
    raw = gw_res.get("parsed_json")
    if isinstance(raw, list):
        raw = {"vereditos": raw}
    elif isinstance(raw, dict) and "vereditos" not in raw and "cnpj" in raw:
        raw = {"vereditos": [raw]}
    parsed = JudgeBatchResponse.model_validate(raw or {"vereditos": []})
    expected_cnpjs = {p["cnpj"] for p, _, _ in candidates}
    by_cnpj: Dict[str, JudgeVerdict] = {}
    for verdict in parsed.vereditos:
        digits = _normalize_cnpj_14(verdict.cnpj)
        if digits and digits in expected_cnpjs:
            verdict.cnpj = digits
            by_cnpj[digits] = verdict
    return by_cnpj, gw_res


async def process_single_report(
    report_id: int,
    conn: sqlite3.Connection,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    args: argparse.Namespace,
) -> Dict[str, Any]:
    # 1. Build digest & packs deterministically on main connection
    already_digest = None
    if not args.overwrite:
        already_digest = conn.execute(
            "SELECT 1 FROM report_llm_extractions WHERE report_id = ? AND prompt_version = ?",
            (report_id, args.prompt_version),
        ).fetchone()

    digest = None if already_digest else build_report_digest(conn, report_id)
    target_cnpjs = get_report_target_cnpjs(conn, report_id)

    if not args.overwrite and target_cnpjs:
        existing_cnpjs = {
            r[0]
            for r in conn.execute(
                "SELECT cnpj FROM entity_llm_judgments WHERE report_id = ? AND prompt_version = ?",
                (report_id, args.prompt_version),
            ).fetchall()
        }
        pending_cnpjs = [c for c in target_cnpjs if c not in existing_cnpjs]
    else:
        pending_cnpjs = target_cnpjs

    packs = [build_entity_evidence_pack(conn, report_id, cnpj) for cnpj in pending_cnpjs]
    prefilter_public_organs = bool(getattr(args, "prefilter_public_organs", True))
    prefiltered_packs: List[Dict[str, Any]] = []
    llm_packs: List[Dict[str, Any]] = []
    for p in packs:
        if (
            prefilter_public_organs
            and p.get("v53_role") == "ORGAO_PUBLICO"
            and is_public_organ_name(p.get("entity_name"))
        ):
            prefiltered_packs.append(p)
        else:
            llm_packs.append(p)

    pack_by_cnpj = {p["cnpj"]: p for p in packs}
    raw_triage_models = getattr(args, "triage_models", None) or ""
    raw_judge_models = getattr(args, "judge_models", None) or ""
    triage_models = [m.strip() for m in raw_triage_models.split(",") if m.strip()] or None
    judge_models = [m.strip() for m in raw_judge_models.split(",") if m.strip()] or None
    if getattr(args, "production_cascade", False) and not judge_models:
        judge_models = ["gemini-3.6-flash", "gemini-3-flash-preview"]
    raw_fb_tier = getattr(args, "judge_fallback_tier", "triage")
    judge_fallback_tier = (str(raw_fb_tier).strip() or None) if raw_fb_tier is not None else None

    judge_batch_size = max(1, int(getattr(args, "judge_batch_size", 1)))
    fuse_digest_triage = bool(getattr(args, "fuse_digest_triage", False))
    fuse_max_entities = max(1, int(getattr(args, "fuse_max_entities", 8)))

    async def _do_digest() -> Optional[Tuple[Dict[str, Any], ReportDigestExtraction]]:
        if not digest:
            return None
        async with sem:
            prompt = (
                "Extraia o dossiê forense estruturado deste relatório CGU em JSON estrito:\n\n"
                + digest["digest_text"]
            )
            gw_res = await call_gateway(
                client,
                args.gateway_url,
                {
                    "prompt": prompt,
                    "system_instruction": DIGEST_SYSTEM_PROMPT,
                    "tier": "triage",
                    "response_schema": GEMINI_REPORT_DIGEST_SCHEMA,
                    "expect_json": True,
                    "temperature": 0.05,
                    "max_output_tokens": 4096,
                    "job_tag": f"digest-{args.prompt_version}",
                },
                model_candidates=triage_models,
            )
            parsed = ReportDigestExtraction.model_validate(gw_res.get("parsed_json") or {})
            return gw_res, parsed

    async def _retry_missing_triage(
        missing: List[Dict[str, Any]],
        fallback_model: str,
    ) -> Dict[str, Tuple[EntityJudgmentItem, str]]:
        retried: Dict[str, Tuple[EntityJudgmentItem, str]] = {}
        for mp in missing:
            async with sem:
                s_map, s_res = await run_stage_a_chunk(
                    client,
                    args.gateway_url,
                    [mp],
                    job_tag=f"triage-retry-{args.prompt_version}",
                    triage_models=triage_models,
                )
            item = s_map.get(mp["cnpj"]) or EntityJudgmentItem(
                cnpj=mp["cnpj"],
                entity_name=mp.get("entity_name"),
                papel=EntityRoleLLM.OUTRO.value,
                confianca=0.0,
            )
            retried[mp["cnpj"]] = (item, str(s_res.get("model_id") or fallback_model))
        return retried

    async def _do_triage_chunk(chunk: List[Dict[str, Any]]) -> Dict[str, Tuple[EntityJudgmentItem, str]]:
        async with sem:
            by_cnpj, gw_res = await run_stage_a_chunk(
                client,
                args.gateway_url,
                chunk,
                job_tag=f"triage-{args.prompt_version}",
                triage_models=triage_models,
            )
        results: Dict[str, Tuple[EntityJudgmentItem, str]] = {}
        triage_model = str(gw_res.get("model_id") or "")
        missing = [p for p in chunk if p["cnpj"] not in by_cnpj]
        for p in chunk:
            if p["cnpj"] in by_cnpj:
                results[p["cnpj"]] = (by_cnpj[p["cnpj"]], triage_model)

        # Retry any omitted CNPJs individually so zero targets are silently dropped
        if missing:
            results.update(await _retry_missing_triage(missing, triage_model))
        return results

    chunks = [
        llm_packs[i : i + args.micro_batch_size]
        for i in range(0, len(llm_packs), max(1, args.micro_batch_size))
    ]

    digest_out: Optional[Tuple[Dict[str, Any], ReportDigestExtraction]] = None
    triage_by_cnpj: Dict[str, Tuple[EntityJudgmentItem, str]] = {}
    used_fused_0a = False
    saved_0a_calls = 0

    can_fuse_0a = (
        fuse_digest_triage
        and (digest is not None)
        and (0 < len(llm_packs) <= fuse_max_entities)
    )
    if can_fuse_0a:
        assert digest is not None
        try:
            async with sem:
                parsed_d, fused_map, digest_gw_res, gw_fused = await run_stage_0a_fused(
                    client,
                    args.gateway_url,
                    digest,
                    llm_packs,
                    job_tag=f"fused-0a-{args.prompt_version}",
                    triage_models=triage_models,
                )
            used_fused_0a = True
            digest_out = (digest_gw_res, parsed_d)
            triage_model = str(gw_fused.get("model_id") or "")
            for p in llm_packs:
                if p["cnpj"] in fused_map:
                    triage_by_cnpj[p["cnpj"]] = (fused_map[p["cnpj"]], triage_model)
            missing = [p for p in llm_packs if p["cnpj"] not in fused_map]
            if missing:
                print(
                    f"  [WARN] Stage 0+A fused omitted {len(missing)}/{len(llm_packs)} CNPJs on #{report_id}; retrying unitarily.",
                    flush=True,
                )
                triage_by_cnpj.update(await _retry_missing_triage(missing, triage_model))
            saved_0a_calls = max(0, (1 + len(chunks)) - (1 + len(missing)))
        except Exception as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None and exc.response.status_code == 429:
                raise
            print(
                f"  [WARN] Stage 0+A fused fallback triggered for #{report_id}: {type(exc).__name__}: {exc}",
                flush=True,
            )

    if not used_fused_0a:
        digest_task = asyncio.create_task(_do_digest())
        triage_tasks = [asyncio.create_task(_do_triage_chunk(ch)) for ch in chunks]

        digest_out = await digest_task
        triage_outputs = await asyncio.gather(*triage_tasks) if triage_tasks else []

        triage_by_cnpj = {}
        for d in triage_outputs:
            triage_by_cnpj.update(d)

    # Stage B Adversarial Judge on targets, collusive quotes, pending/damaged entities, low-confidence, or unverified quotes
    judge_candidates: List[Tuple[str, Dict[str, Any], EntityJudgmentItem, bool]] = []
    triage_grounding: Dict[str, bool] = {}
    target_roles = {
        EntityRoleLLM.ALVO_IRREGULARIDADE_CONFIRMADA.value,
        EntityRoleLLM.PARTICIPANTE_CONLUIO_COTACAO.value,
    }
    for cnpj, (t_item, _) in triage_by_cnpj.items():
        pack = pack_by_cnpj[cnpj]
        qv = verify_quote_grounding(t_item.evidencia_literal, pack["source_text"])
        triage_grounding[cnpj] = qv
        needs_judge = (
            not args.skip_judge
            and (
                t_item.papel in target_roles
                or t_item.papel == EntityRoleLLM.INDICIO_EM_APURACAO.value
                or t_item.status_cgu == "INCONCLUSIVA"
                or t_item.dano_brl > 0.0
                or t_item.confianca < 0.80
                or not qv
            )
        )
        if needs_judge:
            judge_candidates.append((cnpj, pack, t_item, qv))

    judge_results: Dict[str, Tuple[JudgeVerdict, Dict[str, Any]]] = {}
    judge_batch_calls = 0
    judge_api_calls = 0

    async def _judge_single_with_fallback(
        cnpj: str,
        pack: Dict[str, Any],
        t_item: EntityJudgmentItem,
        qv: bool,
        *,
        initial_tag: str,
    ) -> Optional[Tuple[JudgeVerdict, Dict[str, Any]]]:
        nonlocal judge_api_calls
        try:
            judge_api_calls += 1
            async with sem:
                return await run_stage_b_judge(
                    client,
                    args.gateway_url,
                    pack,
                    t_item,
                    qv,
                    job_tag=initial_tag,
                    tier="judge",
                    judge_models=judge_models,
                    judge_fallback_tier=judge_fallback_tier,
                )
        except Exception as exc:
            print(
                f"  [WARN] Stage B Judge fallback triggered for #{report_id} CNPJ={cnpj}: {type(exc).__name__}: {exc}",
                flush=True,
            )
            fb_models = list(reversed(judge_models)) if judge_models else None
            try:
                judge_api_calls += 1
                async with sem:
                    return await run_stage_b_judge(
                        client,
                        args.gateway_url,
                        pack,
                        t_item,
                        qv,
                        job_tag=f"judge-fallback-{args.prompt_version}",
                        tier="judge" if fb_models else (judge_fallback_tier or "triage"),
                        judge_models=fb_models,
                        judge_fallback_tier=judge_fallback_tier,
                    )
            except Exception as fb_exc:
                print(
                    f"  [WARN] Stage B Judge fallback failed for #{report_id} CNPJ={cnpj}: {type(fb_exc).__name__}: {fb_exc}",
                    flush=True,
                )
                return None

    async def _run_judge_chunk(chunk: List[Tuple[str, Dict[str, Any], EntityJudgmentItem, bool]]) -> None:
        nonlocal judge_batch_calls, judge_api_calls
        if len(chunk) == 1:
            c, p, ti, g = chunk[0]
            res = await _judge_single_with_fallback(c, p, ti, g, initial_tag=f"judge-{args.prompt_version}")
            if res is not None:
                judge_results[c] = res
            return

        judge_batch_calls += 1
        judge_api_calls += 1
        try:
            async with sem:
                batch_map, j_gw = await run_stage_b_judge_batch(
                    client,
                    args.gateway_url,
                    [(p, ti, g) for _, p, ti, g in chunk],
                    job_tag=f"judge-batch-{args.prompt_version}",
                    tier="judge",
                    judge_models=judge_models,
                    judge_fallback_tier=judge_fallback_tier,
                )
        except Exception as exc:
            print(
                f"  [WARN] Stage B Judge batch fallback triggered for #{report_id} ({len(chunk)} CNPJs): {type(exc).__name__}: {exc}",
                flush=True,
            )
            is_429 = (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response is not None
                and exc.response.status_code == 429
            )
            if is_429 and judge_models and judge_fallback_tier:
                return
            fb_res_list = await asyncio.gather(
                *[
                    _judge_single_with_fallback(
                        c, p, ti, g, initial_tag=f"judge-fallback-{args.prompt_version}"
                    )
                    for c, p, ti, g in chunk
                ]
            )
            for (c, _, _, _), res in zip(chunk, fb_res_list):
                if res is not None:
                    judge_results[c] = res
            return

        missing_judge: List[Tuple[str, Dict[str, Any], EntityJudgmentItem, bool]] = []
        for c, p, ti, g in chunk:
            if c in batch_map:
                judge_results[c] = (batch_map[c], j_gw)
            else:
                missing_judge.append((c, p, ti, g))

        if missing_judge:
            print(
                f"  [WARN] Stage B Judge batch omitted {len(missing_judge)}/{len(chunk)} CNPJs on #{report_id}; retrying unitarily.",
                flush=True,
            )
            retry_res_list = await asyncio.gather(
                *[
                    _judge_single_with_fallback(
                        c, p, ti, g, initial_tag=f"judge-retry-{args.prompt_version}"
                    )
                    for c, p, ti, g in missing_judge
                ]
            )
            for (c, _, _, _), res in zip(missing_judge, retry_res_list):
                if res is not None:
                    judge_results[c] = res

    if judge_candidates:
        if judge_batch_size <= 1 or len(judge_candidates) == 1:
            unit_res_list = await asyncio.gather(
                *[
                    _judge_single_with_fallback(c, p, ti, g, initial_tag=f"judge-{args.prompt_version}")
                    for c, p, ti, g in judge_candidates
                ]
            )
            for (c, _, _, _), res in zip(judge_candidates, unit_res_list):
                if res is not None:
                    judge_results[c] = res
        else:
            judge_chunks = [
                judge_candidates[i : i + judge_batch_size]
                for i in range(0, len(judge_candidates), judge_batch_size)
            ]
            await asyncio.gather(*[_run_judge_chunk(ch) for ch in judge_chunks])

    saved_judge_calls = max(0, len(judge_candidates) - judge_api_calls)
    api_calls_saved = saved_0a_calls + saved_judge_calls

    final_rows: List[Dict[str, Any]] = []
    for p in prefiltered_packs:
        quote_pf, qv_pf = _pick_grounded_prefilter_quote(p)
        clean_name = _pick_clean_entity_name(p.get("entity_name"))
        final_rows.append(
            {
                "report_id": report_id,
                "cnpj": p["cnpj"],
                "prompt_version": args.prompt_version,
                "entity_name": clean_name,
                "triage_model_id": "deterministic_v53_prefilter",
                "judge_model_id": None,
                "entity_role_llm": EntityRoleLLM.ORGAO_PUBLICO.value,
                "typologies": [],
                "cgu_status": CGUStatus.AFASTADA.value,
                "damage_brl": 0.0,
                "literal_quote": quote_pf,
                "quote_verified": qv_pf,
                "confidence": 0.99,
                "judge_reviewed": False,
                "judge_overrode": False,
                "judge_rationale": None,
                "bracc_aligned_trails": [],
                "raw_json": {"prefilter": "deterministic_v53", "v53_role": "ORGAO_PUBLICO"},
            }
        )

    overrides = 0
    for cnpj, (t_item, triage_model) in triage_by_cnpj.items():
        pack = pack_by_cnpj[cnpj]
        qv_triage = triage_grounding[cnpj]
        if cnpj in judge_results:
            verdict, j_gw = judge_results[cnpj]
            role_final = verdict.papel_final
            status_final = verdict.status_cgu_final
            tips_final = verdict.tipologias_finais
            dano_final = verdict.dano_brl_final
            quote_final = verdict.evidencia_literal or t_item.evidencia_literal
            qv_final = verify_quote_grounding(quote_final, pack["source_text"])
            conf_final = verdict.confianca_final
            clean_name = _pick_clean_entity_name(verdict.entity_name, t_item.entity_name, pack.get("entity_name"))
            overrode = role_final != t_item.papel or status_final != t_item.status_cgu
            if overrode:
                overrides += 1
            final_rows.append(
                {
                    "report_id": report_id,
                    "cnpj": cnpj,
                    "prompt_version": args.prompt_version,
                    "entity_name": clean_name,
                    "triage_model_id": triage_model,
                    "judge_model_id": j_gw.get("model_id"),
                    "entity_role_llm": role_final,
                    "typologies": tips_final,
                    "cgu_status": status_final,
                    "damage_brl": dano_final,
                    "literal_quote": quote_final,
                    "quote_verified": qv_final,
                    "confidence": conf_final,
                    "judge_reviewed": True,
                    "judge_overrode": overrode,
                    "judge_rationale": verdict.justificativa_juiz,
                    "bracc_aligned_trails": align_trails_for_typologies(tips_final),
                    "raw_json": {"triage": t_item.model_dump(), "judge": verdict.model_dump()},
                }
            )
        else:
            clean_name = _pick_clean_entity_name(t_item.entity_name, pack.get("entity_name"))
            final_rows.append(
                {
                    "report_id": report_id,
                    "cnpj": cnpj,
                    "prompt_version": args.prompt_version,
                    "entity_name": clean_name,
                    "triage_model_id": triage_model,
                    "judge_model_id": None,
                    "entity_role_llm": t_item.papel,
                    "typologies": t_item.tipologias,
                    "cgu_status": t_item.status_cgu,
                    "damage_brl": t_item.dano_brl,
                    "literal_quote": t_item.evidencia_literal,
                    "quote_verified": qv_triage,
                    "confidence": t_item.confianca,
                    "judge_reviewed": False,
                    "judge_overrode": False,
                    "judge_rationale": None,
                    "bracc_aligned_trails": align_trails_for_typologies(t_item.tipologias),
                    "raw_json": {"triage": t_item.model_dump()},
                }
            )

    # Reconcile Digest findings against verified Entity Judgments before atomic persistence
    if digest_out is not None:
        gw_d, parsed_d = digest_out
        non_target_cnpjs = {
            r["cnpj"]
            for r in final_rows
            if r["entity_role_llm"]
            in (
                EntityRoleLLM.FORNECEDOR_COTACAO_REFERENCIA.value,
                EntityRoleLLM.ORGAO_PUBLICO.value,
                EntityRoleLLM.DEFESA_ACOLHIDA.value,
            )
        }
        if non_target_cnpjs:
            for finding in parsed_d.achados:
                finding.cnpjs_envolvidos = [
                    c
                    for c in finding.cnpjs_envolvidos
                    if "".join(ch for ch in str(c) if ch.isdigit()) not in non_target_cnpjs
                ]
        persist_digest_result(
            conn,
            report_id=report_id,
            prompt_version=args.prompt_version,
            gateway_res=gw_d,
            parsed=parsed_d,
        )

    persist_entity_judgments(conn, final_rows)
    confirmed_cnt = sum(
        1
        for r in final_rows
        if r["entity_role_llm"] in target_roles
        and r["cgu_status"] == "CONFIRMADA"
    )
    qv_cnt = sum(1 for r in final_rows if r["quote_verified"])
    return {
        "report_id": report_id,
        "digest_ok": digest_out is not None or bool(already_digest),
        "entities_judged": len(final_rows),
        "prefiltered_public_organs": len(prefiltered_packs),
        "confirmed_targets": confirmed_cnt,
        "judge_reviewed": len(judge_results),
        "judge_overrides": overrides,
        "quotes_verified": qv_cnt,
        "fused_0a": used_fused_0a,
        "judge_batch_calls": judge_batch_calls,
        "api_calls_saved": api_calls_saved,
    }


async def run_pipeline(args: argparse.Namespace) -> None:
    conn = get_connection(args.db_path)
    try:
        explicit_ids = (
            [int(x.strip()) for x in args.report_ids.split(",") if x.strip()]
            if args.report_ids
            else None
        )
        report_ids = select_target_report_ids(
            conn,
            explicit_ids=explicit_ids,
            wave=args.wave,
            limit=args.limit,
            prompt_version=args.prompt_version,
            overwrite=args.overwrite,
            min_year=args.min_year,
            max_year=args.max_year,
        )
        year_window = (
            f", Janela={args.min_year or '..'}-{args.max_year or '..'}"
            if (args.min_year is not None or args.max_year is not None)
            else ""
        )
        judge_batch_size = max(1, int(getattr(args, "judge_batch_size", 6)))
        fuse_digest_triage = bool(getattr(args, "fuse_digest_triage", True))
        fuse_max_entities = max(1, int(getattr(args, "fuse_max_entities", 8)))
        print(
            f"=== Enrich Reports v2 (Prompt={args.prompt_version}, Wave={args.wave}{year_window}, "
            f"Relatorios={len(report_ids)}, Concorrencia={args.concurrency}, "
            f"JudgeBatch={judge_batch_size}, Fuse0A={fuse_digest_triage}(<={fuse_max_entities})) ===",
            flush=True,
        )
        if not report_ids:
            print("Nenhum relatorio pendente.", flush=True)
            return

        sem = asyncio.Semaphore(max(1, args.concurrency))
        report_sem = asyncio.Semaphore(max(2, args.concurrency))

        async def _bounded_report(rid: int) -> Dict[str, Any]:
            async with report_sem:
                return await process_single_report(rid, conn, client, sem, args)

        async with httpx.AsyncClient(timeout=240.0) as client:
            tasks = [asyncio.create_task(_bounded_report(rid)) for rid in report_ids]
            done_cnt = 0
            consecutive_errors = 0
            total_calls_saved = 0
            for fut in asyncio.as_completed(tasks):
                try:
                    res = await fut
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    consecutive_errors += 1
                    print(
                        f"  [ERR] Falha ao processar relatorio (consecutivos={consecutive_errors}): {type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    if consecutive_errors >= 10:
                        print(
                            f"=== [PAUSA] Cota diaria/limite atingido apos {done_cnt} relatorios concluidos "
                            f"(chamadas economizadas={total_calls_saved}). "
                            f"Re-execute o comando para retomar do checkpoint SQLite. ===",
                            flush=True,
                        )
                        for t in tasks:
                            if not t.done():
                                t.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        break
                    continue

                consecutive_errors = 0
                done_cnt += 1
                total_calls_saved += int(res.get("api_calls_saved", 0))
                print(
                    f"  [OK {done_cnt}/{len(report_ids)}] #{res['report_id']}: digest={res['digest_ok']} "
                    f"(fused0A={res.get('fused_0a', False)}) | ents={res['entities_judged']} "
                    f"(prefilter={res.get('prefiltered_public_organs', 0)}) | confirmados={res['confirmed_targets']} | "
                    f"juiz={res['judge_reviewed']} (batches={res.get('judge_batch_calls', 0)}, overrides={res['judge_overrides']}) | "
                    f"quotes_ok={res['quotes_verified']}/{res['entities_judged']} | saved={res.get('api_calls_saved', 0)}",
                    flush=True,
                )
            print(
                f"=== Ciclo concluido: {done_cnt}/{len(report_ids)} relatorios processados | "
                f"Total de chamadas economizadas: {total_calls_saved} ===",
                flush=True,
            )
    finally:
        conn.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CGU Audit Lakehouse V2 Parallel LLM Enrichment Pipeline")
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8100", help="llm-key-gateway base URL")
    parser.add_argument("--report-ids", default=None, help="Comma-separated list of explicit report IDs")
    parser.add_argument("--wave", choices=["pilot", "1", "2", "all"], default="pilot", help="Target wave")
    parser.add_argument("--min-year", type=int, default=None, help="Minimum published_year filter (e.g. 2022 for CGU ∩ PNCP window)")
    parser.add_argument("--max-year", type=int, default=None, help="Maximum published_year filter (e.g. 2026)")
    parser.add_argument("--limit", type=int, default=0, help="Max reports (0 = all in selection)")
    parser.add_argument("--concurrency", type=int, default=5, help="Concurrent gateway requests")
    parser.add_argument("--micro-batch-size", type=int, default=8, help="Entities per Stage A micro-batch")
    parser.add_argument(
        "--judge-batch-size",
        type=int,
        default=6,
        help="Max escalated entities per Stage B Judge micro-batch (1 = single-entity mode)",
    )
    parser.add_argument(
        "--fuse-digest-triage",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fuse Stage 0 Digest + Stage A Triage into 1 call for small reports (default: enabled)",
    )
    parser.add_argument(
        "--fuse-max-entities",
        type=int,
        default=8,
        help="Max non-public CNPJs to trigger Stage 0+A fusion",
    )
    parser.add_argument("--prompt-version", default="v2.2", help="Prompt provenance tag")
    parser.add_argument("--triage-models", default="", help="Comma-separated explicit models for Stage 0 + Stage A")
    parser.add_argument("--judge-models", default="", help="Comma-separated explicit models for Stage B Judge")
    parser.add_argument(
        "--judge-fallback-tier",
        default="triage",
        help="Fallback gateway tier when all explicit --judge-models fail (empty disables fallback)",
    )
    parser.add_argument(
        "--production-cascade",
        action="store_true",
        help="Enable selective cascade (flash-lite Stage 0/A + Top Flash Stage B Judge with triage fallback)",
    )
    parser.add_argument(
        "--prefilter-public-organs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Skip Stage A/B LLM calls for deterministic_v53 ORGAO_PUBLICO entities (default: enabled)",
    )
    parser.add_argument("--skip-judge", action="store_true", help="Skip Stage B Adversarial Judge")
    parser.add_argument("--overwrite", action="store_true", help="Re-run even if prompt_version exists")
    parser.add_argument("--db-path", type=Path, default=DB_PATH, help="SQLite DB path")
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    asyncio.run(run_pipeline(args))


if __name__ == "__main__":
    main()
