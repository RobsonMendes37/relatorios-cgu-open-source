"""
V2 Parallel LLM Enrichment Pipeline for CGU Audit Lakehouse.

Architecture:
1. Reads compact Report Digests & signal-ranked Entity Evidence Packs from SQLite (never mutating raw tables).
2. Calls llm-key-gateway asynchronously in parallel:
   - Stage 0 (Report Digest): full forensic summary, report_severity, findings, damages, entities, recommendations -> report_llm_extractions.
   - Stage A (Micro-Batch Triage): classifies every CNPJ with evidence pack, clean entity_name & literal quote grounding -> entity_llm_judgments.
   - Stage B (Adversarial Judge): challenges every ALVO_IRREGULARIDADE_CONFIRMADA / PARTICIPANTE_CONLUIO_COTACAO / low-confidence / unverified quote on stronger models.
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
    EntityBatchResponse,
    EntityJudgmentItem,
    EntityRoleLLM,
    GEMINI_ENTITY_BATCH_SCHEMA,
    GEMINI_JUDGE_SCHEMA,
    GEMINI_REPORT_DIGEST_SCHEMA,
    JudgeVerdict,
    ReportDigestExtraction,
    align_trails_for_typologies,
)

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

    if wave == "1":
        sql = f"""
            SELECT r.id FROM reports r
            WHERE r.status = 'INDEXED'
              AND r.id IN (SELECT DISTINCT report_id FROM report_entities WHERE entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE'))
              {where_done}
            ORDER BY CASE WHEN COALESCE(r.service_type, '') LIKE 'Apura%' THEN 0 ELSE 1 END,
                     r.published_year DESC, r.id DESC
        """
    elif wave == "2":
        sql = f"""
            SELECT r.id FROM reports r
            WHERE r.status = 'INDEXED'
              AND r.id NOT IN (SELECT DISTINCT report_id FROM report_entities WHERE entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE'))
              {where_done}
            ORDER BY r.published_year DESC, r.id DESC
        """
    else:
        sql = f"""
            SELECT r.id FROM reports r
            WHERE r.status = 'INDEXED'
              {where_done}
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


async def call_gateway(
    client: httpx.AsyncClient,
    gateway_url: str,
    payload: Dict[str, Any],
    model_candidates: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if not model_candidates:
        resp = await client.post(f"{gateway_url.rstrip('/')}/v1/generate", json=payload)
        resp.raise_for_status()
        return resp.json()

    last_exc: Optional[Exception] = None
    for mid in model_candidates:
        pinned_payload = {
            **payload,
            "tier": "judge",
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
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("No model candidates succeeded")


async def run_stage_a_chunk(
    client: httpx.AsyncClient,
    gateway_url: str,
    packs: List[Dict[str, Any]],
    job_tag: str,
    triage_models: Optional[List[str]] = None,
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


async def run_stage_b_judge(
    client: httpx.AsyncClient,
    gateway_url: str,
    pack: Dict[str, Any],
    triage_item: EntityJudgmentItem,
    triage_quote_verified: bool,
    job_tag: str,
    tier: str = "judge",
    judge_models: Optional[List[str]] = None,
) -> Tuple[JudgeVerdict, Dict[str, Any]]:
    candidate_name = _pick_clean_entity_name(triage_item.entity_name, pack.get("entity_name")) or "N/D"
    prompt = (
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
    )
    verdict = JudgeVerdict.model_validate(gw_res.get("parsed_json") or {})
    verdict.cnpj = pack["cnpj"]
    return verdict, gw_res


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
    pack_by_cnpj = {p["cnpj"]: p for p in packs}
    raw_triage_models = getattr(args, "triage_models", None) or ""
    raw_judge_models = getattr(args, "judge_models", None) or ""
    triage_models = [m.strip() for m in raw_triage_models.split(",") if m.strip()] or None
    judge_models = [m.strip() for m in raw_judge_models.split(",") if m.strip()] or None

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
                cnpj=mp["cnpj"], entity_name=mp.get("entity_name"), papel=EntityRoleLLM.OUTRO.value, confianca=0.0
            )
            results[mp["cnpj"]] = (item, str(s_res.get("model_id") or triage_model))
        return results

    chunks = [
        packs[i : i + args.micro_batch_size]
        for i in range(0, len(packs), max(1, args.micro_batch_size))
    ]
    digest_task = asyncio.create_task(_do_digest())
    triage_tasks = [asyncio.create_task(_do_triage_chunk(ch)) for ch in chunks]

    digest_out = await digest_task
    triage_outputs = await asyncio.gather(*triage_tasks) if triage_tasks else []

    triage_by_cnpj: Dict[str, Tuple[EntityJudgmentItem, str]] = {}
    for d in triage_outputs:
        triage_by_cnpj.update(d)

    # Stage B Adversarial Judge on targets, collusive quotes, pending/damaged entities, low-confidence, or unverified quotes
    judge_tasks = {}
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
            async def _run_j(p=pack, ti=t_item, g=qv):
                async with sem:
                    return await run_stage_b_judge(
                        client,
                        args.gateway_url,
                        p,
                        ti,
                        g,
                        job_tag=f"judge-{args.prompt_version}",
                        tier="judge",
                        judge_models=judge_models,
                    )

            judge_tasks[cnpj] = asyncio.create_task(_run_j())

    judge_results: Dict[str, Tuple[JudgeVerdict, Dict[str, Any]]] = {}
    if judge_tasks:
        gathered = await asyncio.gather(*judge_tasks.values(), return_exceptions=True)
        for cnpj, res in zip(judge_tasks.keys(), gathered):
            if not isinstance(res, Exception):
                judge_results[cnpj] = res
            else:
                print(
                    f"  [WARN] Stage B Judge fallback triggered for #{report_id} CNPJ={cnpj}: {type(res).__name__}: {res}",
                    flush=True,
                )
                pack = pack_by_cnpj[cnpj]
                t_item, _ = triage_by_cnpj[cnpj]
                qv = triage_grounding[cnpj]
                fb_models = list(reversed(judge_models)) if judge_models else None
                try:
                    async with sem:
                        judge_results[cnpj] = await run_stage_b_judge(
                            client,
                            args.gateway_url,
                            pack,
                            t_item,
                            qv,
                            job_tag=f"judge-fallback-{args.prompt_version}",
                            tier="judge" if fb_models else "triage",
                            judge_models=fb_models,
                        )
                except Exception as fb_exc:
                    print(
                        f"  [WARN] Stage B Judge fallback failed for #{report_id} CNPJ={cnpj}: {type(fb_exc).__name__}: {fb_exc}",
                        flush=True,
                    )

    final_rows: List[Dict[str, Any]] = []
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
        "confirmed_targets": confirmed_cnt,
        "judge_reviewed": len(judge_results),
        "judge_overrides": overrides,
        "quotes_verified": qv_cnt,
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
        )
        print(
            f"=== Enrich Reports v2 (Prompt={args.prompt_version}, Wave={args.wave}, Relatorios={len(report_ids)}, Concorrencia={args.concurrency}) ===",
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

        async with httpx.AsyncClient(timeout=180.0) as client:
            tasks = [asyncio.create_task(_bounded_report(rid)) for rid in report_ids]
            done_cnt = 0
            consecutive_errors = 0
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
                            f"=== [PAUSA] Cota diaria/limite atingido apos {done_cnt} relatorios concluidos. "
                            f"Re-execute o comando para retomar do checkpoint SQLite. ===",
                            flush=True,
                        )
                        for t in tasks:
                            if not t.done():
                                t.cancel()
                        break
                    continue

                consecutive_errors = 0
                done_cnt += 1
                print(
                    f"  [OK {done_cnt}/{len(report_ids)}] #{res['report_id']}: digest={res['digest_ok']} | ents={res['entities_judged']} | "
                    f"confirmados={res['confirmed_targets']} | juiz={res['judge_reviewed']} (overrides={res['judge_overrides']}) | "
                    f"quotes_ok={res['quotes_verified']}/{res['entities_judged']}",
                    flush=True,
                )
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="CGU Audit Lakehouse V2 Parallel LLM Enrichment Pipeline")
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8100", help="llm-key-gateway base URL")
    parser.add_argument("--report-ids", default=None, help="Comma-separated list of explicit report IDs")
    parser.add_argument("--wave", choices=["pilot", "1", "2", "all"], default="pilot", help="Target wave")
    parser.add_argument("--limit", type=int, default=0, help="Max reports (0 = all in selection)")
    parser.add_argument("--concurrency", type=int, default=5, help="Concurrent gateway requests")
    parser.add_argument("--micro-batch-size", type=int, default=8, help="Entities per Stage A micro-batch")
    parser.add_argument("--prompt-version", default="v2.2", help="Prompt provenance tag")
    parser.add_argument("--triage-models", default="", help="Comma-separated explicit models for Stage 0 + Stage A")
    parser.add_argument("--judge-models", default="", help="Comma-separated explicit models for Stage B Judge")
    parser.add_argument("--skip-judge", action="store_true", help="Skip Stage B Adversarial Judge")
    parser.add_argument("--overwrite", action="store_true", help="Re-run even if prompt_version exists")
    parser.add_argument("--db-path", type=Path, default=DB_PATH, help="SQLite DB path")
    args = parser.parse_args()
    asyncio.run(run_pipeline(args))


if __name__ == "__main__":
    main()
