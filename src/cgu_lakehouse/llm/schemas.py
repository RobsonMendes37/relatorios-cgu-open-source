"""Strict Pydantic schemas, BR-ACC trail alignments, and Gemini responseSchema JSON specs."""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


class EntityRoleLLM(str, Enum):
    ALVO_IRREGULARIDADE_CONFIRMADA = "ALVO_IRREGULARIDADE_CONFIRMADA"
    INDICIO_EM_APURACAO = "INDICIO_EM_APURACAO"
    PARTICIPANTE_CONLUIO_COTACAO = "PARTICIPANTE_CONLUIO_COTACAO"
    BENEFICIARIO_CONTRATADO_REGULAR = "BENEFICIARIO_CONTRATADO_REGULAR"
    FORNECEDOR_COTACAO_REFERENCIA = "FORNECEDOR_COTACAO_REFERENCIA"
    ORGAO_PUBLICO = "ORGAO_PUBLICO"
    DEFESA_ACOLHIDA = "DEFESA_ACOLHIDA"
    OUTRO = "OUTRO"


class ReportSeverity(str, Enum):
    NENHUMA = "NENHUMA"
    FALHA_FORMAL_GESTOR = "FALHA_FORMAL_GESTOR"
    IRREGULARIDADE_GRAVE_COM_EMPRESA = "IRREGULARIDADE_GRAVE_COM_EMPRESA"


class CGUStatus(str, Enum):
    CONFIRMADA = "CONFIRMADA"
    AFASTADA = "AFASTADA"
    INCONCLUSIVA = "INCONCLUSIVA"


class TypologyCode(str, Enum):
    SUPERFATURAMENTO_SOBREPRECO = "SUPERFATURAMENTO_SOBREPRECO"
    DIRECIONAMENTO_LICITACAO = "DIRECIONAMENTO_LICITACAO"
    CONLUIO_CARTEL_FRAUDE = "CONLUIO_CARTEL_FRAUDE"
    EMPRESA_FACHADA_LARANJA = "EMPRESA_FACHADA_LARANJA"
    DISPENSA_INEXIGIBILIDADE_INDEVIDA = "DISPENSA_INEXIGIBILIDADE_INDEVIDA"
    INEXECUCAO_OBRA_SERVICO = "INEXECUCAO_OBRA_SERVICO"
    PAGAMENTO_SEM_LASTRO = "PAGAMENTO_SEM_LASTRO"
    IRREGULARIDADE_FISCAL_HABILITACAO = "IRREGULARIDADE_FISCAL_HABILITACAO"
    CONFLITO_INTERESSES_NEPOTISMO = "CONFLITO_INTERESSES_NEPOTISMO"
    ADITIVO_IRREGULAR = "ADITIVO_IRREGULAR"
    SUBCONTRATACAO_ILEGAL = "SUBCONTRATACAO_ILEGAL"
    DESVIO_CONVENIO = "DESVIO_CONVENIO"
    FALTA_FISCALIZACAO = "FALTA_FISCALIZACAO"
    OUTRAS_IRREGULARIDADES = "OUTRAS_IRREGULARIDADES"


TYPOLOGY_TO_BRACC_TRAILS: Dict[str, List[str]] = {
    TypologyCode.SUPERFATURAMENTO_SOBREPRECO.value: [
        "SOBREPRECO",
        "outliers_preco_compras",
        "jogo_planilha_aditivos",
        "ADITIVO_EXCESSIVO",
        "aditivo_precoce",
        "estouro_aditivos",
        "PROPOSTA_NO_TETO_COMPETITIVO",
        "proposta_no_teto_competitivo",
    ],
    TypologyCode.DIRECIONAMENTO_LICITACAO.value: [
        "EDITAL_RELAMPAGO",
        "CRONOLOGIA_REVERSA",
        "cronologia",
        "licitante_unico",
        "LICITANTE_UNICO_COMPETITIVO",
        "licitante_unico_competitivo",
        "desclassificacao_menor_preco",
        "CANCELAMENTO_CONCORRENTE_EDITAL",
        "cancelamento_concorrente_edital",
        "PROPOSTA_NO_TETO_COMPETITIVO",
        "proposta_no_teto_competitivo",
        "FUGA_MODALIDADE",
        "inexigibilidade",
        "FRACIONAMENTO_DESPESA",
    ],
    TypologyCode.CONLUIO_CARTEL_FRAUDE.value: [
        "cartel_comunidades",
        "colusao_cartel_cluster_louvain",
        "CLUSTER_COLUSAO_GDS",
        "CONLUIO_PROPOSTAS_SOCIOS_COMUNS",
        "conluio_propostas_socios_comuns",
        "cover_bidding",
        "conluio_societario",
        "empresas_espelho",
        "LICITANTE_UNICO_COMPETITIVO",
        "licitante_unico_competitivo",
        "CANCELAMENTO_CONCORRENTE_EDITAL",
        "cancelamento_concorrente_edital",
        "CO_VENCEDOR_RECORRENTE_COMPETITIVO",
        "co_vencedor_recorrente_competitivo",
        "PROPOSTA_NO_TETO_COMPETITIVO",
        "proposta_no_teto_competitivo",
        "SOCIO_EMPRESA_SANCIONADA",
        "ENDERECO_COMPARTILHADO",
        "FUGA_MODALIDADE",
    ],
    TypologyCode.EMPRESA_FACHADA_LARANJA.value: [
        "DEPENDENCIA_MUNICIPAL",
        "dependencia",
        "concentracao",
        "mei_acima_teto",
        "FRAUDE_BENEFICIO_ME_EPP",
        "salto_quantico_contratos",
        "CAPITAL_SOCIAL_IRRISORIO",
        "EMPRESA_BEBE",
        "INCOMPATIBILIDADE_CNAE",
        "SOCIO_EMPRESA_SANCIONADA",
        "FORNECEDOR_INAPTO_BAIXADO",
        "ENDERECO_COMPARTILHADO",
        "CAPITAL_SOCIAL_IRRISORIO",
        "EMPRESA_BEBE",
        "INCOMPATIBILIDADE_CNAE",
        "SOCIO_EMPRESA_SANCIONADA",
        "ENDERECO_COMPARTILHADO",
    ],
    TypologyCode.DISPENSA_INEXIGIBILIDADE_INDEVIDA.value: [
        "FUGA_MODALIDADE",
        "FUGA_DISPENSA",
        "modalidade",
        "FRACIONAMENTO_DESPESA",
        "VIGENCIA_EFEMERA_ALTO_VALOR",
        "FRACIONAMENTO_DESPESA",
        "carona_srp",
        "fracionamento_mesmo_dia",
        "inexigibilidade",
        "inexigibilidade_recorrente",
    ],
    TypologyCode.INEXECUCAO_OBRA_SERVICO.value: [
        "estouro_aditivos",
        "ADITIVO_EXCESSIVO",
        "aditivo_precoce",
        "SOBREPRECO",
        "VIGENCIA_EFEMERA_ALTO_VALOR",
        "INIDONEIDADE_CEIS",
        "SANCAO_HISTORICA_CGU",
        "INIDONEIDADE_CEIS",
        "SANCAO_HISTORICA_CGU",
    ],
    TypologyCode.PAGAMENTO_SEM_LASTRO.value: [
        "CRONOLOGIA_REVERSA",
        "cronologia",
        "VIGENCIA_EFEMERA_ALTO_VALOR",
        "INIDONEIDADE_CEIS",
        "SANCAO_HISTORICA_CGU",
        "ADITIVO_EXCESSIVO",
        "FUGA_MODALIDADE",
        "EMENDA_PARLAMENTAR_ALVO",
    ],
    TypologyCode.IRREGULARIDADE_FISCAL_HABILITACAO.value: [
        "INIDONEIDADE_CEIS",
        "SANCAO_HISTORICA_CGU",
        "sancao_cnep",
        "sancao_cepim",
        "fornecedor_situacao_inapta_baixada",
        "FORNECEDOR_INAPTO_BAIXADO",
        "sancao_cepim",
        "fornecedor_situacao_inapta_baixada",
        "mei_acima_teto",
        "FRAUDE_BENEFICIO_ME_EPP",
    ],
    TypologyCode.CONFLITO_INTERESSES_NEPOTISMO.value: [
        "SOCIO_SERVIDOR_PEP",
        "conflito_interesses_doacao",
        "triangulo_doador_contratado",
        "candidato_contratou_fornecedor_campanha",
        "candidato_socio_contratado",
        "ciclos_financeiros",
        "servidor_federal_socio",
        "pep_socio_contratado",
        "servidor_contratado_proprio_orgao",
    ],
    TypologyCode.ADITIVO_IRREGULAR.value: [
        "estouro_aditivos",
        "ADITIVO_EXCESSIVO",
        "aditivo_precoce",
        "jogo_planilha_aditivos",
        "SOBREPRECO",
    ],
    TypologyCode.SUBCONTRATACAO_ILEGAL.value: [
        "DEPENDENCIA_MUNICIPAL",
        "conluio_societario",
        "SOCIO_EMPRESA_SANCIONADA",
        "FUGA_MODALIDADE",
    ],
    TypologyCode.DESVIO_CONVENIO.value: [
        "emenda_fornecedor_sancionado",
        "triangulacao_emendas",
        "EMENDA_PARLAMENTAR_ALVO",
        "DEPENDENCIA_MUNICIPAL",
        "FUGA_MODALIDADE",
    ],
    TypologyCode.FALTA_FISCALIZACAO.value: [
        "CRONOLOGIA_REVERSA",
        "morosidade_julgamento",
        "ADITIVO_EXCESSIVO",
        "aditivo_precoce",
    ],
    TypologyCode.OUTRAS_IRREGULARIDADES.value: [],
}

_ROLE_VALUES = [e.value for e in EntityRoleLLM]
_SEVERITY_VALUES = [e.value for e in ReportSeverity]
_STATUS_VALUES = [e.value for e in CGUStatus]
_TYPOLOGY_VALUES = [e.value for e in TypologyCode]


def coerce_role(val: Any) -> str:
    s = str(val or "").strip().upper()
    if s in _ROLE_VALUES:
        return s
    # Must precede COTAC check so simulated/collusive quote actors are never collapsed to benign references
    if "CONLUIO" in s or "SIMULAD" in s or "FICTIC" in s or "FRAUDE_COT" in s:
        return EntityRoleLLM.PARTICIPANTE_CONLUIO_COTACAO.value
    if "ALVO" in s or "IRREGULARIDADE" in s:
        return EntityRoleLLM.ALVO_IRREGULARIDADE_CONFIRMADA.value
    if "INDICIO" in s or "APURAC" in s:
        return EntityRoleLLM.INDICIO_EM_APURACAO.value
    if "COTAC" in s or "REFERENCIA" in s:
        return EntityRoleLLM.FORNECEDOR_COTACAO_REFERENCIA.value
    if "ORGAO" in s or "PUBLIC" in s:
        return EntityRoleLLM.ORGAO_PUBLICO.value
    if "DEFESA" in s or "ACOLHIDA" in s:
        return EntityRoleLLM.DEFESA_ACOLHIDA.value
    if "REGULAR" in s or "CONTRATAD" in s or "BENEFICIARIO" in s:
        return EntityRoleLLM.BENEFICIARIO_CONTRATADO_REGULAR.value
    return EntityRoleLLM.OUTRO.value


def coerce_severity(val: Any) -> str:
    s = str(val or "").strip().upper()
    if s in _SEVERITY_VALUES:
        return s
    if "GRAVE" in s or "EMPRESA" in s or "DANO" in s or "FRAUDE" in s:
        return ReportSeverity.IRREGULARIDADE_GRAVE_COM_EMPRESA.value
    if "FORMAL" in s or "GESTOR" in s:
        return ReportSeverity.FALHA_FORMAL_GESTOR.value
    return ReportSeverity.NENHUMA.value


def coerce_status(val: Any) -> str:
    s = str(val or "").strip().upper()
    if s in _STATUS_VALUES:
        return s
    if "CONFIRM" in s:
        return CGUStatus.CONFIRMADA.value
    if "AFAS" in s or "ELID" in s or "SANEAD" in s:
        return CGUStatus.AFASTADA.value
    return CGUStatus.INCONCLUSIVA.value


def coerce_typologies(vals: Any) -> List[str]:
    if not isinstance(vals, list):
        return []
    out: List[str] = []
    seen = set()
    for v in vals:
        s = str(v or "").strip().upper()
        norm = s if s in _TYPOLOGY_VALUES else TypologyCode.OUTRAS_IRREGULARIDADES.value
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def align_trails_for_typologies(typologies: List[str]) -> List[str]:
    trails: List[str] = []
    seen = set()
    for typ in typologies:
        for t in TYPOLOGY_TO_BRACC_TRAILS.get(typ, []):
            if t not in seen:
                seen.add(t)
                trails.append(t)
    return trails


class FindingItem(BaseModel):
    titulo: str = ""
    tipologia: str = TypologyCode.OUTRAS_IRREGULARIDADES.value
    descricao: str = ""
    valor_dano_brl: Optional[float] = None
    modalidade_licitacao: Optional[str] = None
    processo_ou_contrato: Optional[str] = None
    cnpjs_envolvidos: List[str] = Field(default_factory=list)
    evidencia_literal: str = ""

    @field_validator("tipologia", mode="before")
    @classmethod
    def _norm_tip(cls, v: Any) -> str:
        s = str(v or "").strip().upper()
        return s if s in _TYPOLOGY_VALUES else TypologyCode.OUTRAS_IRREGULARIDADES.value


class ReportEntityMention(BaseModel):
    nome: str = ""
    cnpj: Optional[str] = None
    papel: str = EntityRoleLLM.OUTRO.value

    @field_validator("papel", mode="before")
    @classmethod
    def _norm_papel(cls, v: Any) -> str:
        return coerce_role(v)


class ReportDigestExtraction(BaseModel):
    tem_irregularidade_confirmada: bool = False
    gravidade_relatorio: str = ReportSeverity.NENHUMA.value
    orgao_auditado_tipo: str = ""
    resumo_forense: str = ""
    achados: List[FindingItem] = Field(default_factory=list)
    entidades_citadas: List[ReportEntityMention] = Field(default_factory=list)
    recomendacoes_chave: List[str] = Field(default_factory=list)

    @field_validator("gravidade_relatorio", mode="before")
    @classmethod
    def _norm_sev(cls, v: Any) -> str:
        return coerce_severity(v)


class EntityJudgmentItem(BaseModel):
    cnpj: str
    entity_name: Optional[str] = None
    papel: str = EntityRoleLLM.OUTRO.value
    tipologias: List[str] = Field(default_factory=list)
    status_cgu: str = CGUStatus.INCONCLUSIVA.value
    dano_brl: float = 0.0
    evidencia_literal: str = ""
    confianca: float = 0.5

    @field_validator("papel", mode="before")
    @classmethod
    def _norm_papel(cls, v: Any) -> str:
        return coerce_role(v)

    @field_validator("status_cgu", mode="before")
    @classmethod
    def _norm_status(cls, v: Any) -> str:
        return coerce_status(v)

    @field_validator("tipologias", mode="before")
    @classmethod
    def _norm_tips(cls, v: Any) -> List[str]:
        return coerce_typologies(v)

    @field_validator("dano_brl", mode="before")
    @classmethod
    def _norm_dano(cls, v: Any) -> float:
        try:
            return max(0.0, float(v or 0.0))
        except (ValueError, TypeError):
            return 0.0

    @field_validator("confianca", mode="before")
    @classmethod
    def _norm_conf(cls, v: Any) -> float:
        try:
            return max(0.0, min(1.0, float(v if v is not None else 0.5)))
        except (ValueError, TypeError):
            return 0.5


class EntityBatchResponse(BaseModel):
    julgamentos: List[EntityJudgmentItem] = Field(default_factory=list)


class JudgeVerdict(BaseModel):
    cnpj: str
    entity_name: Optional[str] = None
    mantem_alvo: bool = False
    papel_final: str = EntityRoleLLM.OUTRO.value
    tipologias_finais: List[str] = Field(default_factory=list)
    status_cgu_final: str = CGUStatus.INCONCLUSIVA.value
    dano_brl_final: float = 0.0
    evidencia_literal: str = ""
    confianca_final: float = 0.5
    justificativa_juiz: str = ""

    @field_validator("papel_final", mode="before")
    @classmethod
    def _norm_papel(cls, v: Any) -> str:
        return coerce_role(v)

    @field_validator("status_cgu_final", mode="before")
    @classmethod
    def _norm_status(cls, v: Any) -> str:
        return coerce_status(v)

    @field_validator("tipologias_finais", mode="before")
    @classmethod
    def _norm_tips(cls, v: Any) -> List[str]:
        return coerce_typologies(v)

    @field_validator("dano_brl_final", mode="before")
    @classmethod
    def _norm_dano(cls, v: Any) -> float:
        try:
            return max(0.0, float(v or 0.0))
        except (ValueError, TypeError):
            return 0.0

    @field_validator("confianca_final", mode="before")
    @classmethod
    def _norm_conf(cls, v: Any) -> float:
        try:
            return max(0.0, min(1.0, float(v if v is not None else 0.5)))
        except (ValueError, TypeError):
            return 0.5


class JudgeBatchResponse(BaseModel):
    vereditos: List[JudgeVerdict] = Field(default_factory=list)


class FusedDigestAndTriageResponse(BaseModel):
    relatorio: ReportDigestExtraction = Field(default_factory=ReportDigestExtraction)
    julgamentos: List[EntityJudgmentItem] = Field(default_factory=list)


# Flat OpenAPI-subset JSON schemas accepted directly by Gemini responseSchema
GEMINI_REPORT_DIGEST_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "tem_irregularidade_confirmada": {"type": "BOOLEAN"},
        "gravidade_relatorio": {"type": "STRING", "enum": _SEVERITY_VALUES},
        "orgao_auditado_tipo": {"type": "STRING"},
        "resumo_forense": {"type": "STRING"},
        "achados": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "titulo": {"type": "STRING"},
                    "tipologia": {"type": "STRING", "enum": _TYPOLOGY_VALUES},
                    "descricao": {"type": "STRING"},
                    "valor_dano_brl": {"type": "NUMBER", "nullable": True},
                    "modalidade_licitacao": {"type": "STRING", "nullable": True},
                    "processo_ou_contrato": {"type": "STRING", "nullable": True},
                    "cnpjs_envolvidos": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "evidencia_literal": {"type": "STRING"},
                },
                "required": ["titulo", "tipologia", "descricao", "evidencia_literal"],
            },
        },
        "entidades_citadas": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "nome": {"type": "STRING"},
                    "cnpj": {"type": "STRING", "nullable": True},
                    "papel": {"type": "STRING", "enum": _ROLE_VALUES},
                },
                "required": ["nome", "papel"],
            },
        },
        "recomendacoes_chave": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": [
        "tem_irregularidade_confirmada",
        "gravidade_relatorio",
        "orgao_auditado_tipo",
        "resumo_forense",
        "achados",
        "entidades_citadas",
        "recomendacoes_chave",
    ],
}

GEMINI_ENTITY_BATCH_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "julgamentos": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "cnpj": {"type": "STRING"},
                    "entity_name": {"type": "STRING"},
                    "papel": {"type": "STRING", "enum": _ROLE_VALUES},
                    "tipologias": {"type": "ARRAY", "items": {"type": "STRING", "enum": _TYPOLOGY_VALUES}},
                    "status_cgu": {"type": "STRING", "enum": _STATUS_VALUES},
                    "dano_brl": {"type": "NUMBER"},
                    "evidencia_literal": {"type": "STRING"},
                    "confianca": {"type": "NUMBER"},
                },
                "required": [
                    "cnpj",
                    "entity_name",
                    "papel",
                    "tipologias",
                    "status_cgu",
                    "dano_brl",
                    "evidencia_literal",
                    "confianca",
                ],
            },
        }
    },
    "required": ["julgamentos"],
}

GEMINI_JUDGE_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "cnpj": {"type": "STRING"},
        "entity_name": {"type": "STRING"},
        "mantem_alvo": {"type": "BOOLEAN"},
        "papel_final": {"type": "STRING", "enum": _ROLE_VALUES},
        "tipologias_finais": {"type": "ARRAY", "items": {"type": "STRING", "enum": _TYPOLOGY_VALUES}},
        "status_cgu_final": {"type": "STRING", "enum": _STATUS_VALUES},
        "dano_brl_final": {"type": "NUMBER"},
        "evidencia_literal": {"type": "STRING"},
        "confianca_final": {"type": "NUMBER"},
        "justificativa_juiz": {"type": "STRING"},
    },
    "required": [
        "cnpj",
        "entity_name",
        "mantem_alvo",
        "papel_final",
        "tipologias_finais",
        "status_cgu_final",
        "dano_brl_final",
        "evidencia_literal",
        "confianca_final",
        "justificativa_juiz",
    ],
}

GEMINI_JUDGE_BATCH_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "vereditos": {
            "type": "ARRAY",
            "items": GEMINI_JUDGE_SCHEMA,
        }
    },
    "required": ["vereditos"],
}

GEMINI_FUSED_DIGEST_TRIAGE_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "relatorio": GEMINI_REPORT_DIGEST_SCHEMA,
        "julgamentos": GEMINI_ENTITY_BATCH_SCHEMA["properties"]["julgamentos"],
    },
    "required": ["relatorio", "julgamentos"],
}
