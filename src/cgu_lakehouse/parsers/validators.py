"""Forensic validators, entity extraction, canonicalization, entity resolution and negation detection."""

import re
import unicodedata
from typing import Optional, Tuple, List, Dict, Any

# ---------------------------------------------------------------------------
# 1. CNPJ and CPF Validators
# ---------------------------------------------------------------------------

def is_valid_cnpj(cnpj_digits: str) -> bool:
    """Validates 14-digit CNPJ using standard modulo-11 check digits."""
    digits = "".join(ch for ch in str(cnpj_digits) if ch.isdigit())
    if len(digits) != 14 or len(set(digits)) == 1:
        return False

    weights1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    s1 = sum(int(d) * w for d, w in zip(digits[:12], weights1))
    r1 = s1 % 11
    d1 = 0 if r1 < 2 else 11 - r1
    if int(digits[12]) != d1:
        return False

    weights2 = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    s2 = sum(int(d) * w for d, w in zip(digits[:13], weights2))
    r2 = s2 % 11
    d2 = 0 if r2 < 2 else 11 - r2
    return int(digits[13]) == d2


def extract_cnpj_info(raw_cnpj: str) -> Tuple[str, str, str, float]:
    """
    Receives raw CNPJ string (e.g. 'XX.XXX.XXX/YYYY-ZZ' or digits) and returns:
    (entity_type, normalized_14_digits, cnpj_root_8_digits, confidence_score).

    If the CGU auditor made a typing error in the 2 check digits, the company is
    NOT discarded: classified as 'CNPJ_DIGITO_DIVERGENTE' preserving the 8-digit root!
    """
    digits = "".join(ch for ch in raw_cnpj if ch.isdigit())
    if len(digits) != 14 or len(set(digits)) == 1:
        return ("INVALID", "", "", 0.0)

    cnpj_root = digits[:8]
    if is_valid_cnpj(digits):
        return ("CNPJ", digits, cnpj_root, 1.0)

    try:
        branch = int(digits[8:12])
        if 1 <= branch <= 200:
            return ("CNPJ_DIGITO_DIVERGENTE", digits, cnpj_root, 0.75)
    except ValueError:
        pass

    return ("INVALID", "", "", 0.0)


def is_valid_cpf(cpf_digits: str) -> bool:
    """Validates 11-digit CPF using standard modulo-11 check digits."""
    digits = "".join(ch for ch in str(cpf_digits) if ch.isdigit())
    if len(digits) != 11 or len(set(digits)) == 1:
        return False

    s1 = sum(int(d) * (10 - i) for i, d in enumerate(digits[:9]))
    r1 = (s1 * 10) % 11
    d1 = 0 if r1 == 10 else r1
    if int(digits[9]) != d1:
        return False

    s2 = sum(int(d) * (11 - i) for i, d in enumerate(digits[:10]))
    r2 = (s2 * 10) % 11
    d2 = 0 if r2 == 10 else r2
    return int(digits[10]) == d2


# ---------------------------------------------------------------------------
# 2. Canonicalization
# ---------------------------------------------------------------------------

CORPORATE_SUFFIXES = [
    r"\bLTDA\.?\b",
    r"\bLIMITADA\b",
    r"\bS/A\b",
    r"\bS\.?\s*A\.?\b",
    r"\bME\b",
    r"\bM\.E\.?\b",
    r"\bEPP\b",
    r"\bE\.P\.P\.?\b",
    r"\bEIRELI\b",
    r"\bE\.I\.R\.E\.L\.I\.?\b",
    r"\bSS\b",
    r"\bS/S\b",
    r"\bSPE\b",
    r"\bHOLDING\b",
    r"\bSOCIEDADE\s+UNIPESSOAL\b",
]
_RE_ALL_CORPORATE_SUFFIXES = re.compile("|".join(CORPORATE_SUFFIXES), re.IGNORECASE)
_RE_CANON_NON_ALNUM = re.compile(r"[^A-Z0-9\s]")
_RE_CANON_WS = re.compile(r"\s+")


def canonicalize_company_name(name: str) -> str:
    """
    Canonicalizes corporate names:
    - Normalizes unicode (removes diacritics/accents)
    - Strips punctuation and symbols
    - Removes corporate type suffixes (LTDA, S/A, ME, EIRELI, etc.)
    - Removes multiple spaces and lowercases
    """
    if not name:
        return ""

    nfkd = unicodedata.normalize("NFKD", name.strip())
    without_accents = "".join(c for c in nfkd if not unicodedata.combining(c)).upper()

    cleaned = _RE_ALL_CORPORATE_SUFFIXES.sub(" ", without_accents)
    cleaned = _RE_CANON_NON_ALNUM.sub(" ", cleaned)
    cleaned = _RE_CANON_WS.sub(" ", cleaned).strip()
    return cleaned.lower()


# ---------------------------------------------------------------------------
# 3. Monetary Values with Multipliers
# ---------------------------------------------------------------------------

RE_MONETARY = re.compile(
    r"""
    R\$\s*
    (?P<number>
        \d{1,3}(?:\.\d{3})*(?:,\d+)? |
        \d+(?:[.,]\d+)?
    )
    (?:\s*
        (?P<unit>milh[oõ]es|milh[aã]o|bilh[oõ]es|bilh[aã]o|mil)
    )?
    """,
    re.IGNORECASE | re.VERBOSE,
)


def parse_monetary_amount(text: str) -> Optional[float]:
    """
    Parses Brazilian currency string to float with multiplier support.
    Examples:
    - 'R$ 30 milhões' -> 30000000.0
    - 'R$ 420,5 mil'   -> 420500.0
    - 'R$ 1.250.000,00' -> 1250000.0
    - 'R$ 500 bilhões' -> 500000000000.0
    """
    if not text:
        return None

    match = RE_MONETARY.search(text)
    if not match:
        return None

    num_str = match.group("number").replace(".", "").replace(",", ".")
    try:
        val = float(num_str)
    except ValueError:
        return None

    unit = (match.group("unit") or "").lower()
    if "bilh" in unit:
        val *= 1_000_000_000.0
    elif "milh" in unit:
        val *= 1_000_000.0
    elif "mil" in unit:
        val *= 1_000.0

    return round(val, 2)


# ---------------------------------------------------------------------------
# 4. Regex Patterns for Forensics
# ---------------------------------------------------------------------------

RE_CNPJ_RAW = re.compile(
    r"\b\d{2}\.?\d{3}\.?\d{3}[./]?\d{4}-?\d{2}\b"
)

RE_CPF_LGPD = re.compile(
    r"\*{3}\.\d{3}\.\d{3}-\*{2}|\*{3}\.\*{3}\.\d{3}-\*{2}"
)

RE_CPF_RAW = re.compile(
    r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b"
)

# SEI with space or dot (e.g. "23147 003319/2024-11", "23147.003319/2024-11")
RE_SEI = re.compile(
    r"\b\d{5}[. ]\d{6}/\d{4}-\d{2}\b"
)

# Pregão with dot or slash (e.g. "90.019/2024", "Pregão 90.019/2024", "PE nº 15/2023")
RE_PREGAO = re.compile(
    r"(?:Preg[aã]o(?:\s+Eletr[oô]nico)?|PE|SRP)\s*(?:n[ºo.]?\s*)?(?P<num>\d{1,5}(?:\.\d{3})?/\d{4})",
    re.IGNORECASE,
)

# Contrato (e.g. "Contrato nº 15/2023", "CRT/AM/N 30.000/2017", "CT 04/2022")
RE_CONTRATO = re.compile(
    r"(?:Contrato|CRT|CT)(?:/[A-Z0-9]+)*\s*(?:n[ºo.]?\s*)?(?P<num>(?:[A-Z0-9.-]+/)?\d{1,5}(?:\.\d{3})?/\d{4})",
    re.IGNORECASE,
)

# Convênio (e.g. "Convênio nº 878679/2018", "Convênio 878679/2018")
RE_CONVENIO = re.compile(
    r"(?:Conv[eê]nio|Termo\s+de\s+Fomento|Termo\s+de\s+Fomente|Termo\s+de\s+Colabora[çc][aã]o)\s*(?:n[ºo.]?\s*)?(?P<num>\d{5,8}/\d{4}|\d{6,8})",
    re.IGNORECASE,
)

# UASG (e.g. "UASG 158123")
RE_UASG = re.compile(
    r"\bUASG\s*(?:n[ºo.]?\s*)?(?P<num>\d{6})\b",
    re.IGNORECASE,
)

# Institutional prefix pattern (Title Case or Uppercase tokens only, stopping before prose clauses)
_CAP_WORD = r"[A-ZÀ-Ÿ][A-Za-zÀ-ÿ0-9.\-']*"
_CONNECTOR = r"(?:de|da|do|das|dos|e|em|&|para)"
_INST_BODY = rf"{_CAP_WORD}(?:[ \t]+(?:{_CONNECTOR}[ \t]+)?{_CAP_WORD}){{0,8}}"

PREFIX_INSTITUTIONAL = (
    rf"\b(?:Irmandade\s+da\s+Santa\s+Casa(?:\s+de\s+{_INST_BODY})?|"
    rf"Instituto\s+{_INST_BODY}|"
    rf"Funda[çc][aã]o\s+{_INST_BODY}|"
    rf"Associa[çc][aã]o\s+{_INST_BODY}|"
    rf"Cooperativa\s+{_INST_BODY}|"
    rf"Cons[oó]rcio\s+{_INST_BODY})"
)

RE_COMPANY_BY_PREFIX = re.compile(PREFIX_INSTITUTIONAL)

# Company name by suffix:
# Matches sequences of Capitalized/Uppercase words (with optional connectors and soft single line wraps)
# ending in an explicit corporate suffix (LTDA, Limitada, S/A, S.A., EIRELI, ME, EPP, S/S, SPE).
_CORP_TOKEN = r"[A-ZÀ-Ÿ0-9][A-Za-zÀ-ÿ0-9&.\-']*"
_CORP_SEP = r"(?:[ \t]+|[ \t]*\r?\n[ \t]*)"
_CORP_CONN = r"(?:de|da|do|das|dos|e|em|&)"

RE_COMPANY_BY_SUFFIX = re.compile(
    rf"\b({_CORP_TOKEN}(?:{_CORP_SEP}(?:{_CORP_CONN}{_CORP_SEP})?{_CORP_TOKEN}){{0,11}})"
    r"(?:[ \t]+|[ \t]*\r?\n[ \t]*)"
    r"(?:LTDA\.?|Ltda\.?|LIMITADA|Limitada|S/A|S\.A\.|EIRELI|Eireli|E\.I\.R\.E\.L\.I\.?|S/S|SPE|EPP|E\.P\.P\.?|"
    r"Sociedade\s+Individual\s+de\s+Advocacia|Sociedade\s+de\s+Advogados|Advogados\s+Associados|"
    r"Auditores\s+Independentes)"
    r"(?:[ \t]+(?:ME|EPP))?(?:\b|(?<=\.))"
)

RE_PRIVATE_CORP_SUFFIX = re.compile(
    r"\b(?:LTDA\.?|LIMITADA|S/A|S\.A\.|EIRELI|E\.I\.R\.E\.L\.I\.?|S/S|SPE|EPP|ME|"
    r"Sociedade\s+Individual\s+de\s+Advocacia|Sociedade\s+de\s+Advogados|Auditores\s+Independentes)\b",
    re.IGNORECASE,
)

RE_PUBLIC_ORGAN = re.compile(
    r"(?:^|\b)(?:"
    r"(?:Instituto|Funda[çc][aã]o)\s+Federal(?:\s|$)|"
    r"Funda[çc][aã]o\s+Universidade(?:\s|$)|"
    r"Funda[çc][aã]o\s+(?:Estadual|Municipal|P[úu]blica)\b|"
    r"Funda[çc][aã]o\s+(?:Nacional\s+(?:de\s+Sa[úu]de|dos\s+Povos|do\s+[ÍI]ndio|de\s+Artes|Biblioteca)|"
    r"Oswaldo\s+Cruz|Casa\s+de\s+Rui\s+Barbosa|Coordena[çc][aã]o\s+de\s+Aperfei[çc]oamento|"
    r"Alexandre\s+de\s+Gusm[ãa]o|Jorge\s+Duprat|Joaquim\s+Nabuco|Escola\s+Nacional|Cultural\s+Palmares)\b|"
    r"Instituto\s+(?:Nacional\s+(?:do\s+Seguro\s+Social|de\s+Estudos\s+e\s+Pesquisas|de\s+Coloniza[çc][aã]o|"
    r"da\s+Propriedade|de\s+Pesquisas|de\s+Metrologia|de\s+Tecnologia|de\s+C[âa]ncer|de\s+Traumatologia|"
    r"de\s+Cardiologia|do\s+Meio\s+Ambiente)|"
    r"Brasileiro\s+(?:de\s+Geografia|do\s+Meio\s+Ambiente|de\s+Inform[áa]tica|de\s+Museus|de\s+Turismo)|"
    r"Chico\s+Mendes|do\s+Patrim[ôo]nio\s+Hist[óo]rico|Evandro\s+Chagas|Oswaldo\s+Cruz|"
    r"de\s+Pesquisa\s+Econ[ôo]mica\s+Aplicada)\b|"
    r"(?:Instituto|Funda[çc][aã]o|Associa[çc][aã]o|Cooperativa|Cons[oó]rcio)\s+(?:Nacional|Estadual|Municipal)\s*$|"
    r"Munic[ií]pio\s+d[eao]\b|"
    r"Prefeitura(?:\s+Municipal)?\b|"
    r"Fundo\s+(?:Municipal|Estadual|Nacional)\s+d[eao]\b|"
    r"Secretaria\s+(?:Municipal|Estadual|de\s+Estado|Especial|Executiva|Nacional)\b|"
    r"Minist[eé]rio\s+(?:d[eao]|P[úu]blico)\b|"
    r"Universidade\s+(?:Federal|Estadual)\b|"
    r"C[âa]mara\s+Municipal\b|"
    r"Assembleia\s+Legislativa\b|"
    r"Governo\s+d[eo]\s+Estado\b|"
    r"Estado\s+d[eo]\s+(?:Acre|Alagoas|Amap[áa]|Amazonas|Bahia|Cear[áa]|Esp[íi]rito\s+Santo|Goi[áa]s|"
    r"Maranh[ãa]o|Mato\s+Grosso|Minas\s+Gerais|Par[áa]|Para[íi]ba|Paran[áa]|Pernambuco|Piau[íi]|"
    r"Rio\s+de\s+Janeiro|Rio\s+Grande|Rond[ôo]nia|Roraima|Santa\s+Catarina|S[ãa]o\s+Paulo|Sergipe|Tocantins)\b|"
    r"Tribunal\s+(?:de\s+Contas|de\s+Justi[çc]a|Regional|Superior|Federal)\b|"
    r"Pol[ií]cia\s+(?:Federal|Militar|Civil|Rodovi[áa]ria)\b|"
    r"Defensoria\s+P[úu]blica\b|"
    r"Procuradoria(?:-Geral|\s+Geral|\s+Federal|\s+da\s+Rep[úu]blica)\b|"
    r"Autarquia\b|"
    r"Autoridade\s+Portu[áa]ria\b|"
    r"Conselho\s+(?:Regional|Federal)\s+d[eao]\b|"
    r"Uni[aã]o\s+Federal\b|"
    r"Empresa\s+Brasileira\s+de\b"
    r")",
    re.IGNORECASE,
)

_RE_NOISY_PROCESS = re.compile(r"^\s*\d+\s*/")
_RE_NOISY_VERBAL_FRAGMENT = re.compile(
    r"^(?:tinha|nem|foi|era|para|pelo|pela|com|sem|que|como|onde|quando|embora|sendo|havendo|consta)\b"
)
_RE_ACRONYM = re.compile(r"\(([A-Za-z][A-Za-z0-9]{2,11})\)")
_VALIDATOR_STOP_TOKENS = {
    "ltda", "eireli", "epp", "sa", "cia", "me", "ss", "slu", "empresa", "brasil", "brasileira",
    "comercio", "servicos", "servico", "solucoes", "transportes", "locacoes", "industria",
    "de", "do", "da", "dos", "das", "e", "em", "no", "na", "para", "com",
}
_VALIDATOR_GENERIC_HEAD_WORDS = {
    "empresa", "associacao", "fundacao", "instituto", "confederacao", "cooperativa",
    "comercio", "servicos", "centro", "sociedade", "conselho", "organizacao",
    "eventos", "construtora", "engenharia", "distribuidora", "empreendimentos",
    "consultoria", "alimentos", "medicamentos", "transportes", "locacoes",
    "locadora", "grafica", "papelaria", "informatica", "comercial", "solucoes",
    "tecnologia", "prestacao", "prestadora", "industria",
}


def _strip_accents_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def is_public_organ_name(name: Optional[str]) -> bool:
    """Returns True if name is a Brazilian public organ, university, or federal autarchy (not a private supplier)."""
    if not name or RE_PRIVATE_CORP_SUFFIX.search(name):
        return False
    norm = re.sub(r"\s+", " ", _strip_accents_lower(name)).strip()
    if norm in ("uniao", "municipio", "prefeitura"):
        return True
    return bool(RE_PUBLIC_ORGAN.search(name.strip()))


def is_noisy_entity_name(name: Optional[str]) -> bool:
    """Returns True when an extracted entity name is empty, a process code, or a lowercase prose fragment."""
    if not name:
        return True
    clean = re.sub(r"\s+", " ", name).strip()
    if len(clean) < 3:
        return True
    if _RE_NOISY_PROCESS.match(clean):
        return True
    if _RE_NOISY_VERBAL_FRAGMENT.match(clean):
        return True
    alpha_cnt = sum(1 for ch in clean if ch.isalpha())
    return alpha_cnt < 3


def _normalize_tokens_text(text: str) -> str:
    if not text:
        return ""
    ascii_str = _strip_accents_lower(text)
    clean = re.sub(r"[^a-z0-9\s]", " ", ascii_str)
    return re.sub(r"\s+", " ", clean).strip()


def validate_name_for_cnpj_context(known_name: Optional[str], before_contexts: List[str]) -> bool:
    """Checks that known_name genuinely precedes at least one occurrence of the CNPJ (prevents neighbor-leakage)."""
    if not known_name or is_noisy_entity_name(known_name):
        return False
    if not before_contexts:
        return False

    norm_contexts = [_normalize_tokens_text(c) for c in before_contexts if c]
    m_acr = _RE_ACRONYM.search(known_name)
    if m_acr:
        acr = _normalize_tokens_text(m_acr.group(1))
        if acr and any(re.search(rf"\b{re.escape(acr)}\b", ctx) for ctx in norm_contexts):
            return True

    no_parens = _RE_ACRONYM.sub("", known_name)
    raw_tokens = [t for t in _normalize_tokens_text(no_parens).split() if len(t) >= 3]
    distinctive = [t for t in raw_tokens if t not in _VALIDATOR_STOP_TOKENS]
    tokens_to_check = distinctive or raw_tokens
    if not tokens_to_check:
        return False

    needed = min(2, len(tokens_to_check))
    for ctx in norm_contexts:
        ctx_tokens = set(ctx.split())
        matches = sum(1 for tok in tokens_to_check if tok in ctx_tokens)
        if matches >= needed:
            return True
    return False


def _accent_tolerant_regex(phrase: str) -> str:
    char_map = {
        "a": "[aáàâã]",
        "e": "[eéêè]",
        "i": "[iíìî]",
        "o": "[oóôõò]",
        "u": "[uúùûü]",
        "c": "[cç]",
    }
    base = _strip_accents_lower(phrase)
    parts: List[str] = []
    in_ws = False
    for ch in base:
        if ch.isspace():
            if not in_ws:
                parts.append(r"\s+")
                in_ws = True
            continue
        in_ws = False
        if ch in char_map:
            parts.append(char_map[ch])
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


def build_alias_patterns(validated_name: Optional[str]) -> List[re.Pattern[str]]:
    """Builds high-precision regexes for acronym/short name expansion on non-public private entities."""
    if not validated_name or is_public_organ_name(validated_name) or is_noisy_entity_name(validated_name):
        return []

    patterns: List[re.Pattern[str]] = []
    m_acr = _RE_ACRONYM.search(validated_name)
    if m_acr:
        acr = m_acr.group(1).strip()
        flags = 0 if (acr.isupper() and len(acr) <= 6) else re.IGNORECASE
        patterns.append(re.compile(rf"\b{re.escape(acr)}\b", flags))

    clean = re.sub(r"\s+", " ", _RE_ACRONYM.sub("", validated_name)).strip(" -,.;:/")
    clean_no_corp = re.sub(
        r"(?:\s*[-–,]?\s*\b(?:ltda|eireli|epp|me|s/?a|s\.a\.|cia|slu)\b\.?)+$",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip(" -,.;:/")

    if len(clean_no_corp) >= 6:
        # Require at least one distinctive non-generic word so phrases like 'Eventos Ltda' never become global aliases
        cn_words = [t for t in _normalize_tokens_text(clean_no_corp).split() if len(t) >= 3]
        has_distinctive = any(t not in _VALIDATOR_STOP_TOKENS and t not in _VALIDATOR_GENERIC_HEAD_WORDS for t in cn_words)
        if has_distinctive:
            patterns.append(re.compile(rf"\b{_accent_tolerant_regex(clean_no_corp)}\b", re.IGNORECASE))

    words = [w for w in clean_no_corp.split() if w]
    if len(words) >= 3:
        first_norm = _strip_accents_lower(words[0])
        if first_norm not in _VALIDATOR_GENERIC_HEAD_WORDS:
            short_phrase = " ".join(words[:2])
            sp_words = [t for t in _normalize_tokens_text(short_phrase).split() if len(t) >= 3]
            if (
                len(short_phrase) >= 8
                and short_phrase.lower() != clean_no_corp.lower()
                and any(t not in _VALIDATOR_STOP_TOKENS and t not in _VALIDATOR_GENERIC_HEAD_WORDS for t in sp_words)
            ):
                patterns.append(re.compile(rf"\b{_accent_tolerant_regex(short_phrase)}\b", re.IGNORECASE))

    return patterns

RE_LEADING_COMPANY_NOISE = re.compile(
    r"^(?:"
    r"(?:RELAT[ÓO]RIO\s+DE\s+(?:AVALIA[ÇC][ÃA]O|AUDITORIA|FISCALIZA[ÇC][ÃA]O)\s+)|"
    r"(?:\d{1,2}\.\d{1,2}(?:\.\d{1,2})?\.?\s+[A-ZÀ-Ÿ][a-zà-ÿ]+(?:\s+(?:de|da|do)\s+[a-zà-ÿ]+)*\s+)|"
    r"(?:\d{1,2}[./]\d{1,2}[./]\d{2,4}\s+)|"
    r"(?:(?:19|20)\d{2}\s+)|"
    r"(?:(?:CT|CRT|Contrato)\s*(?:n[º°o.]?\s*)?\d+/\d{2,4}\s*[-–—]\s*)|"
    r"(?:\d{1,3}(?:\.\d{1,3})*\.?\s+)|"
    r"(?:Contratos?\s+firmados?\s+com\s+a\s+empresa\s+)|"
    r"(?:Valor\s+proposto\s+(?:pela\s+)?(?:empresa\s+)?)|"
    r"(?:Proposta\s+(?:apresentada\s+)?(?:pela\s+)?(?:empresa\s+)?)|"
    r"(?:que\s+(?:se\s+)?identifica\s+(?:como\s+)?(?:empresa\s+)?(?:contratada\s+)?(?:a\s+)?)|"
    r"(?:motoristas?\s+(?:contratados?|admitidos?)\s+pela\s+empresa\s+)|"
    r"(?:quanto\s+[àa]\s+(?:real\s+)?necessidade\s+da\s+(?:contrata[çc][ãa]o\s+)?(?:da\s+empresa\s+)?)|"
    r"(?:(?:pela|da|a|na|com|para|de)\s+)?(?:empresa|sociedade|firma|contratada|concession[áa]ria|fornecedora|licitante)\s+|"
    r"(?:e\s+a|e\s+o|de|da|do|em|na|no|com|pela|pelo|ao|à)\s+"
    r")+",
    re.IGNORECASE,
)

RE_TRAILING_PROSE_NOISE = re.compile(
    r"\s+(?:Trecho\b.*|firmado\s+entre.*|no\s+valor\s+de.*|inscrit[ao]\s+no\s+CNPJ.*|"
    r"(?:apresentou|informou|protocolou|executou|firmou|manifestou|solicitou|recebeu)\b.*)$",
    re.IGNORECASE,
)

FALSE_POSITIVE_CANONICAL = {
    "trabalho de revisao",
    "trabalho de revisao limitada",
    "realizacao",
    "realizacao limitada",
    "possuem capacidade",
    "capacidade",
    "capacidade limitada",
    "resposta a",
    "resposta a sa",
    "por meio da",
    "por meio da sa",
    "da sa",
    "a sa",
    "fundacoes",
    "servicos",
    "engenharia",
    "construcoes",
    "consultoria",
    "assessoria",
    "contabilidade",
    "individual de advocacia",
    "sociedade individual de advocacia",
    "individual de responsabilidade",
    "individual de responsabilidade limitada",
    "empresa individual de responsabilidade",
    "empresa individual de responsabilidade limitada",
    "participacao de duas empresas",
    "duas empresas",
}


def clean_company_raw_name(raw: str) -> str:
    """
    Cleans extracted company raw name:
    - If multi-line and first line starts with a section number/year/item label, drops the header line
    - Collapse internal newlines into single spaces
    - Strips leading noisy clauses ('pela empresa X Ltda' -> 'X Ltda') and trailing prose noise
    """
    if not raw:
        return ""

    lines = [ln.strip() for ln in raw.strip().splitlines() if ln.strip()]
    while len(lines) > 1 and (
        re.match(r"^(?:\d+(?:\.\d+)*\.?|\d{2}/\d{2}/\d{4}|(?:19|20)\d{2})\b", lines[0])
        or re.match(r"^RELAT[ÓO]RIO\s+DE\b", lines[0], re.IGNORECASE)
        or re.search(r"\b(?:empresa|contratada|firmados|executado|emitido|pela)\s*$", lines[0], re.IGNORECASE)
    ):
        # If first line has 'empresa X', keep only what is after 'empresa'
        m_emp = re.search(r"\b(?:empresa|contratada|fornecedora)\s+([A-ZÀ-Ÿ0-9].*)$", lines[0], re.IGNORECASE)
        if m_emp:
            lines[0] = m_emp.group(1).strip()
            break
        lines.pop(0)

    joined = re.sub(r"\s+", " ", " ".join(lines)).strip(" .,-;:")

    # If 'empresa' or 'pela' appears inside the string, keep only what follows the last marker
    m_marker = re.search(
        r"\b(?:empresa|contratada|fornecedora|licitante|pela|como\s+assessor\s+financeiro\s+o)\s+([A-ZÀ-Ÿ0-9].*)$",
        joined,
        re.IGNORECASE,
    )
    if m_marker:
        joined = m_marker.group(1).strip()

    cleaned = RE_LEADING_COMPANY_NOISE.sub("", joined).strip(" .,-;:")
    cleaned = RE_TRAILING_PROSE_NOISE.sub("", cleaned).strip(" .,-;:")

    if is_public_organ_name(cleaned) or is_noisy_entity_name(cleaned):
        return ""

    canon = canonicalize_company_name(cleaned)
    if canon in FALSE_POSITIVE_CANONICAL or len(canon) < 3:
        return ""

    return cleaned if len(cleaned) >= 4 else ""


# ---------------------------------------------------------------------------
# 5. Negation, Benign Quote / Certificate Detection, and Typologies
# ---------------------------------------------------------------------------

NEGATION_PATTERNS = [
    r"\bn[aã]o\s+(?:foi\s+)?constatad[oa]\s+(?:sobrepre[çc]o|superfaturamento|irregularidade|dano|preju[ií]zo|fraude)",
    r"\bn[aã]o\s+restou\s+(?:comprovad[oa]|configurad[oa]|evidenciad[oa])\s+(?:sobrepre[çc]o|superfaturamento|irregularidade|dano|preju[ií]zo|fraude)",
    r"\bn[aã]o\s+se\s+verificou\s+(?:sobrepre[çc]o|superfaturamento|irregularidade|dano|preju[ií]zo)",
    r"\bregularidade\s+constatada\b",
    r"\bafastada\s+a\s+responsabilidade\b",
    r"\bjustificativa\s+acolhida\b",
    r"\bacolhidas?\s+as\s+justificativas\b",
    r"\bafastada\s+a\s+ocorr[eê]ncia\b",
    r"\baus[eê]ncia\s+de\s+(?:dano|preju[ií]zo|sobrepre[çc]o|superfaturamento|dolo|m[aá]-f[eé])\b",
    r"\bn[aã]o\s+h[aá]\s+(?:ind[ií]cios|evid[eê]ncias|elementos)\s+de\s+(?:participa[çc][aã]o|irregularidade|fraude|sobrepre[çc]o|conluio)",
    r"\bmanifesta[çc][aã]o\s+elidiu\b",
    r"\bsem\s+ind[ií]cios\s+de\s+irregularidade\b",
    r"\batendeu\s+[àa]s\s+exig[eê]ncias\b",
    r"\bn[aã]o\s+havendo\s+rela[çc][aã]o\s+contratual\b",
    r"\bsem\s+recebimentos?\s+de\s+recursos?\b",
]

RE_NEGATION = re.compile("|".join(f"(?:{p})" for p in NEGATION_PATTERNS), re.IGNORECASE)


def detect_negation(sentence: str) -> bool:
    """Returns True if the context contains explicit negation of wrongdoing."""
    if not sentence:
        return False
    return bool(RE_NEGATION.search(sentence))


RE_QUOTE_COLLUSION_GUARD = re.compile(
    r"(?:"
    r"simula[çc][aã]o|simulad[ao]s?|fict[ií]ci[ao]s?|montagem\s+d[eao]|conluio|cartel|"
    r"or[çc]amento\s+de\s+cobertura|proposta\s+de\s+cobertura|combina[çc][aã]o\s+de\s+pre[çc]os|"
    r"rod[ií]zio|s[oó]cios?\s+em\s+comum|v[ií]nculos?\s+(?:societ[áa]rio|por\s+meio\s+d[aeo]\s+s[oó]ci[ao])|"
    r"mesmo\s+(?:endere[çc]o|telefone|e-?mail|ip|contador)|"
    r"metadados\s+id[eê]nticos|n[aã]o\s+s[aã]o\s+independentes|"
    r"sem\s+(?:identifica[çc][aã]o\s+do\s+respons[áa]vel\s+e\s+)?assinatura|proposta\s+(?:ap[óo]crifa|sem\s+nome)|"
    r"n[aã]o\s+reconhece|uso\s+indevido|"
    r"\binapta\b|\bbaixada\b|fachada|fantasma|inid[oô]ne[ao]|"
    r"(?:n[aã]o\s+(?:tenha|possui)\s+(?:como\s+)?atividade\s+econ[ôo]mica|atividade\s+econ[ôo]mica\s+incompat[ií]vel)|"
    r"capital\s+social\s+[ií]nfimo|"
    r"altera[çc][aã]o\s+no\s+documento\s+original|"
    r"atestado\s+(?:falso|adulterado|fraudulento|inid[oô]neo)|"
    r"vencedora\s+do\s+certame|foi\s+(?:a\s+)?contratada|veio\s+a\s+ser\s+a\s+contratada|"
    r"contratad[ao]\s+a\s+partir\s+d|pagamentos?\s+antecipado|"
    r"(?:cota[çc][aã]o|pesquisa)\s+de\s+pre[çc]os\s+(?:irregular|direcionad|fraudulent)|"
    r"prioriza[çc][aã]o.*cota[çc][aã]o|diferen[çc]a\s+de\s+\d+%|"
    r"(?:empresa\s+)?beneficiad[ao]\s+pel[ao]"
    r")",
    re.IGNORECASE,
)

RE_CERT_ISSUER = re.compile(
    r"(?:"
    r"atestado(?:s)?\s+(?:de\s+capacidade\s+t[eé]cnica\s+)?"
    r"(?:(?:tenha(?:m)?|haja|foram|foi|havia|ter)\s+(?:sido\s+)?)?"
    r"(?:emitid[ao]s?|fornecid[ao]s?|expedid[ao]s?)\s+pel[ao]|"
    r"emitente\s+do\s+atestado|"
    r"declara[çc][aã]o\s+emitida\s+pel[ao]\s+(?:empresa|entidade)"
    r")",
    re.IGNORECASE,
)

RE_BENIGN_QUOTE = re.compile(
    r"(?:"
    r"(?:um\s+dos\s+)?fornecedor(?:es)?\s+cotad[ao]s?|"
    r"pesquisa\s+de\s+pre[çc]os(?:\s+de\s+mercado)?(?:\s*\([^)]*\))?\s+(?:d[ao]|junto\s+[àa]|com\s+a|realizada\s+com|obtida)|"
    r"(?:coleta|levantamento)\s+de\s+(?:tr[eê]s\s+)?(?:pre[çc]os|or[çc]amentos)\b|"
    r"(?:cotad[ao]|pre[çc]o\s+cotado)\s+(?:junto\s+[àa]|com\s+a|pel[ao])\b|"
    r"or[çc]amento(?:s)?\s+(?:de\s+refer[eê]ncia|referencial|estimativo|pesquisad[ao]s?)|"
    r"signat[áa]rio\s+da\s+ARP\b|"
    r"apresentou\s+impugna[çc][aã]o\s+(?:do|ao)\s+edital|"
    r"\bn[aã]o\s+(?:foi\s+)?contratad[ao]\b|"
    r"fornecedora\s+da\s+empresa\b|"
    r"(?:banco|painel)\s+de\s+pre[çc]os\b|"
    r"fonte\s+de\s+(?:or[çc]amento|cota[çc][aã]o)|"
    r"n[aã]o\s+responderam.*reitera[çc][oõ]es"
    r")",
    re.IGNORECASE,
)


def detect_benign_quote_or_certificate(sentence: str) -> Optional[str]:
    """
    Identifies benign market-research quotes or technical-certificate issuers.
    Explicitly blocked by RE_QUOTE_COLLUSION_GUARD so collusive/simulated quotes are never demoted.
    """
    if not sentence:
        return None
    if RE_QUOTE_COLLUSION_GUARD.search(sentence):
        return None
    if RE_CERT_ISSUER.search(sentence):
        return "EMITENTE_ATESTADO"
    if RE_BENIGN_QUOTE.search(sentence):
        return "FORNECEDOR_COTACAO_REFERENCIA"
    return None


# ---------------------------------------------------------------------------
# 6. Macro-Typologies Mapping to BR-ACC Trilhas
# ---------------------------------------------------------------------------

TYPOLOGY_RULES = [
    (
        r"sobrepre[çc]o|superfatur(?:ado|amento)|pre[çc]o\s+(?:excessivo|inexequ[ií]vel|superior|incompat[ií]vel)|\binexequibilidade\b|bdi\s+excessivo|"
        r"acima\s+do\s+(?:pre[çc]o\s+de\s+mercado|referencial|sinapi|sicro)",
        "SUPERFATURAMENTO_SOBREPRECO",
        "TRILHA_SOBREPRECO_SUPERFATURAMENTO",
    ),
    (
        r"direcionamento|restri[çc][aã]o\s+.*competitividade|cl[aá]usula\s+restritiva|especifica[çc][aã]o\s+dirigida",
        "DIRECIONAMENTO_LICITACAO",
        "TRILHA_DIRECIONAMENTO_RESTRICAO",
    ),
    (
        r"fraude|conluio|cartel|jogo\s+de\s+planilha|combina[çc][aã]o\s+de\s+pre[çc]os|rod[ií]zio|s[oó]cios?\s+em\s+comum|"
        r"simula[çc][aã]o\s+de\s+(?:cota[çc][aã]o|concorr[eê]ncia|competitividade|licita[çc][aã]o|pesquisa)|cota[çc][oõ]es?\s+simulad[ao]s?|"
        r"propostas?\s+(?:simulad[ao]s?|fict[ií]ci[ao]s?|montad[ao]s?|ap[óo]crifas?|sem\s+(?:nome|identifica[çc][aã]o|assinatura)|n[aã]o\s+s[aã]o\s+independentes)|"
        r"sem\s+identifica[çc][aã]o\s+do\s+respons[áa]vel\s+e\s+assinatura|"
        r"or[çc]amento\s+de\s+cobertura|proposta\s+de\s+cobertura|montagem\s+d[eo]\s+processo|"
        r"uso\s+indevido.*(?:pesquisa|cota[çc][aã]o|or[çc]amento|proposta)|n[aã]o\s+reconhece\s+(?:o\s+)?(?:or[çc]amento|documento|proposta)|"
        r"v[ií]nculos?\s+(?:societ[áa]rio|de\s+parentesco|por\s+meio\s+d[aeo]\s+s[oó]ci[ao])|"
        r"metadados\s+id[eê]nticos|mesmo\s+(?:endere[çc]o|telefone|ip|e-?mail|contador)\b",
        "FRAP_FRAUDE_PROPOSTAS",
        "TRILHA_FRAUDE_LICITATORIA",
    ),
    (
        r"inexecu[çc][aã]o|obra\s+(?:paralisada|atrasada|inacabada|n[aã]o\s+conclu[ií]da)|defeito\s+grave|qualidade\s+inferior|material\s+inadequado|"
        r"descumprimento\s+(?:contratual|d[ae]s\s+obriga[çc][oõ]es)|servi[çc]os?\s+(?:inexecutad|n[aã]o\s+executad|parcialmente\s+executad)|"
        r"rescis[aã]o\s+(?:unilateral|do\s+contrato\s+por\s+descumprimento)",
        "INEQUACAO_EXECUCAO_OBRA",
        "TRILHA_EXECUCAO_CONTRATUAL",
    ),
    (
        r"pagamento\s+(?:sem\s+comprova[çc][aã]o|antecipado|indevido)|aus[eê]ncia\s+de\s+(?:liquida[çc][aã]o|comprova[çc][aã]o)|servi[çc]o\s+n[aã]o\s+prestado|falta\s+de\s+nota\s+fiscal|"
        r"(?:dano|preju[ií]zo|restitui[çc][aã]o|ressarcimento)\s+ao\s+er[áa]rio|despesa\s+sem\s+(?:lastro|cobertura\s+contratual)|glosa\s+de\s+despesa|"
        r"pagamentos?\s+(?:em\s+valores?\s+superiores?|a\s+maior|sem\s+cobertura\s+contratual|sem\s+lastro|irregulares?)|"
        r"n[aã]o\s+comprova[çc][aã]o\s+(?:d[eao]s?\s+)?(?:entrega|execu[çc][aã]o|presta[çc][aã]o|servi[çc]os?|v[ií]nculo|despesas?|gastos?|aplica[çc][aã]o|recursos?|pagamento)|"
        r"tomada\s+de\s+contas\s+especial",
        "PAGAMENTO_SEM_COMPROVACAO",
        "TRILHA_LIQUIDACAO_PAGAMENTO",
    ),
    (
        r"empresa\s+(?:de\s+fachada|fantasma|inid[oô]nea|inapta|baixada)|laranja|sem\s+capacidade\s+operacional|inexist[eê]ncia\s+f[ií]sica|"
        r"situa[çc][aã]o\s+(?:cadastral\s+)?(?:inapta|baixada)|capital\s+social\s+[ií]nfimo|sem\s+funcion[áa]rios\s+registrados|"
        r"aus[eê]ncia\s+de\s+estrutura\s+operacional|n[aã]o\s+(?:possui|tenha)\s+(?:como\s+)?atividade\s+econ[ôo]mica(?:\s+compat[ií]vel)?|"
        r"atividade\s+econ[ôo]mica\s+incompat[ií]vel",
        "EMPRESA_FACHADA_FANTASMA",
        "TRILHA_SOCIETARIA_IDONEIDADE",
    ),
    (
        r"dispensa\s+indevida|inexigibilidade\s+indevida|fracionamento\s+de\s+despesa|fuga\s+[aà]\s+licita[çc][aã]o|"
        r"contrata[çc][aã]o\s+(?:direta|emergencial)\s+(?:indevida|irregular|sem\s+justificativa)|"
        r"(?:ades[aã]o|carona)\s+(?:indevida|irregular)",
        "AUSENCIA_LICITACAO_DISPENSA_INDEVIDA",
        "TRILHA_DISPENSA_INEXIGIBILIDADE",
    ),
    (
        r"irregularidade\s+fiscal|trabalhista|cnd\s+vencida|d[eé]bito\s+com\s+fgts|falta\s+de\s+recolhimento|"
        r"composi[çc][aã]o\s+inadequada\s+de\s+capital\s+social|capital\s+social\s+inadequad|habilita[çc][aã]o\s+(?:econ[ôo]mic[ao]\s+irregular|indevida|irregular)|"
        r"patrim[ôo]nio\s+l[ií]quido\s+insuficiente|atestado\s+(?:falso|adulterado|fraudulento|inid[oô]neo)|altera[çc][aã]o\s+no\s+documento\s+original|"
        r"processo\s+administrativo\s+de\s+responsabiliza[çc][aã]o|situa[çc][aã]o\s+irregular\s+(?:perante|fiscal|cadastral)|declarad[ao]\s+inid[oô]ne[ao]",
        "IRREGULARIDADE_FISCAL_TRABALHISTA",
        "TRILHA_HABILITACAO_FISCAL",
    ),
    (
        r"conflito\s+de\s+interesses|nepotismo|ofensa\s+[àa]s?\s+(?:princ[ií]pios?\s+da\s+)?(?:impessoalidade|moralidade)|"
        r"viola[çc][aã]o\s+a(?:o|os)\s+princ[ií]pios?\s+da\s+(?:impessoalidade|moralidade)|"
        r"(?:de\s+propriedade|s[oó]ci[ao]|administrador|pertencente)\s+(?:de\s+seu|ao?|da|d[eo]s?)\s+(?:c[oô]njuge|espos[ao]|companheir[ao]|irm[aã]o|filh[ao]|pai|m[aã]e|parente|familiar)|"
        r"s[oó]cio\s+.*(?:servidor\s+p[úu]blico|agente\s+p[úu]blico|presidente\s+do\s+conselho|prefeito|secret[áa]rio\s+municipal)",
        "CONFLITO_INTERESSES_NEPOTISMO",
        "TRILHA_CONFLITO_INTERESSES_NEPOTISMO",
    ),
    (
        r"falta\s+de\s+fiscaliza[çc][aã]o|atesto\s+gracioso|recebimento\s+sem\s+vistoria|aus[eê]ncia\s+de\s+fiscal",
        "FALTA_FISCALIZACAO_RECEBIMENTO",
        "TRILHA_FISCALIZACAO",
    ),
    (
        r"aditivo\s+(?:ilegal|acima\s+do\s+limite|indevido)|altera[çc][aã]o\s+contratual\s+irregular|acrescimo\s+excessivo",
        "ALTERACAO_CONTRATUAL_ACRESCIMO",
        "TRILHA_ADITIVOS_CONTRATUAIS",
    ),
    (
        r"quarteiriza[çc][aã]o|subcontrata[çc][aã]o\s+n[aã]o\s+autorizada|terceiriza[çc][aã]o\s+ilegal",
        "SUBMERCADO_TERCEIRIZACAO_ILEGAL",
        "TRILHA_SUBCONTRATACAO",
    ),
    (
        r"desvio\s+de\s+finalidade|recurso\s+n[aã]o\s+aplicado|presta[çc][aã]o\s+de\s+contas\s+rejeitada",
        "DESVIO_FINALIDADE_CONVENIOS",
        "TRILHA_CONVENIOS_TERMOS",
    ),
    (
        r"(?:alerta|apontamento|achado)\s+(?:do\s+)?(?:sistema\s+)?alice|rob[oô]\s+alice.*?(?:risco|irregular|sobrepre|ind[ií]cio)|auditoria\s+automatizada\s+comprasnet",
        "ALICE_IRREGULARIDADE",
        "TRILHA_ALICE_COMPRASNET",
    ),
]


_COMPILED_TYPOLOGY_RULES = [
    (re.compile(pattern, re.IGNORECASE), cat, trail)
    for pattern, cat, trail in TYPOLOGY_RULES
]


def classify_context_forensic(
    context_snippet: str,
    section_type: str = "PAGE_TEXT",
) -> Tuple[str, str, str, bool]:
    """
    Classifies a context snippet into:
    (entity_role, infraction_category, bracc_trail_group, is_negated)
    """
    is_negated = detect_negation(context_snippet)
    matched_cat = "OUTRAS_IRREGULARIDADES"
    matched_trail = "TRILHA_GERAL_IRREGULARIDADES"
    finding_match = False

    for compiled_re, cat, trail in _COMPILED_TYPOLOGY_RULES:
        if compiled_re.search(context_snippet):
            finding_match = True
            matched_cat = cat
            matched_trail = trail
            break

    if section_type.upper() == "MANIFESTACAO":
        entity_role = "CITADO_EM_DEFESA"
    elif is_negated:
        entity_role = "AFASTADO_NEGACAO"
    else:
        benign_role = detect_benign_quote_or_certificate(context_snippet)
        if benign_role is not None:
            entity_role = benign_role
        else:
            entity_role = "ALVO_ACHADO" if finding_match else "CONTEXTO_GERAL"

    return (entity_role, matched_cat, matched_trail, is_negated)
