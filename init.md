# Blueprint Definitivo (v4 — Padrão Big Tech / Palantir): Plataforma Forense `cgu-audit-lakehouse`

> [!IMPORTANT]
> **INSTRUÇÕES INEGOCIÁVEIS PARA A IA EXECUTORA:**
>
> 1. **Zero Placeholders / Zero `TODO`:** Implemente todos os arquivos listados na Seção 3 de forma completa, funcional e com tratamento de erros.
> 2. **Não invente URLs ou parâmetros:** Use estritamente os contratos HTTP da Seção 2.
> 3. **Decomposição Obrigatória em 6 Níveis no SQLite:** `reports` (capa + score de qualidade), `report_pages` (1 linha = 1 página), `report_sections` (capítulos contínuos), `report_tables` (tabelas com grade, zebra e recuperadas por visão), `report_entities` (CNPJ 14 dígitos, **Raiz CNPJ 8 dígitos**, CPF, CPF LGPD, Razão Social, Contratos, Convênios, Pregões) e `report_embeddings` + `fts_search` (busca híbrida BM25 + Semântica).
> 4. **Regra Visual (Purple Ban):** Na interface web (`index.html`), é **estritamente proibido** usar cores roxas/violetas (`purple`, `violet`, `indigo`, `#8b5cf6`). Use apenas **Slate (`#0f172a`, `#1e293b`), Blue (`#0284c7`, `#2563eb`), Emerald (`#10b981`) e Amber/Red (`#f59e0b`, `#ef4444`)**.
> 5. **Validação Obrigatória:** Ao terminar cada fase, rode `pytest -v`. Todos os testes devem passar com 0 falhas.

---

## 1. Arquitetura em 4 Camadas de Segurança (Cobertura de 100% Sem Perda Silenciosa)

Para cobrir **100% das possibilidades** em 17.659 relatórios reais da CGU, o sistema opera com uma **Rede de Segurança em 4 Camadas (Padrão Palantir / Google Cloud)**:

```mermaid
flowchart TD
    subgraph L1 ["Camada 1: Extração Determinística Rápida (~94% dos casos)"]
        API["API e-Aud CGU (Particionamento Recursivo 1990-2026)"]
        FITZ["PyMuPDF + pdfplumber (Páginas, TOC Nativo, Tabelas Grade/Zebra)"]
        REG["Extrator: CNPJ/CPF (Módulo 11) + Multiplicadores (R$ mil/milhões) + Prefixos/Sufixos"]
        API --> FITZ --> REG
    end

    subgraph L2 ["Camada 2: Tolerância Forense (Matriz/Filial + Erro do Auditor)"]
        ROOT["Raiz de CNPJ (8 dígitos): Captura Filiais (0002) e CNPJ com Dígito Errado no PDF"]
        LGPD["Capturador de CPF Mascarado LGPD (***.123.456-**) e Processos com Espaço"]
        REG --> ROOT & LGPD
    end

    subgraph L3 ["Camada 3: Auditor de Invariantes & Auto-Cura (Self-Healing ~5% difíceis)"]
        INV{"Auditor de Invariantes\n(sanity_auditor.py)"}
        OCR["OCR Híbrido (Tesseract + Gemini 2.5 Flash Vision) para Scans e Tabelas em Foto"]
        LLM["Extrator Semântico Gemini Flash quando Relatório de Apuração vier sem Entidades"]
        ROOT & LGPD --> INV
        INV -->|"Citou 'Tabela' mas extraiu 0 / Página Escaneada"| OCR
        INV -->|"Apuração com R$ mas 0 Empresas"| LLM
    end

    subgraph L4 ["Camada 4: Busca Reversa BR-ACC & Quarentena Auditável (100% Fechado)"]
        REV["Reverse Entity Linker: Varre o FTS5 procurando os nomes de empresas do BR-ACC"]
        DLQ["Fallback Metadados + Quality Score (0-100) se o PDF da CGU estiver corrompido na origem"]
        OCR & LLM & INV --> REV & DLQ
        REV & DLQ --> DB[("SQLite WAL: 8 Tabelas + FTS5 + Vetores Float32")]
    end
```

### As 13 Blindagens Forenses Obrigatórias

* **B1 (Furo do Limite de 10.000 itens):** Particionamento recursivo de datas (divide automaticamente qualquer janela com $\ge 9.500$ itens ao meio) + varredura de relatórios sem data.
* **B2 (Multi-Formato & OCR Real):** Suporta PDF (`%PDF`), arquivos ZIP/DOCX (`PK\x03\x04`) e relatórios sem anexo. Em páginas escaneadas (`< 45` caracteres e presença de imagem), executa OCR via **Tesseract** ou **Gemini 2.5 Flash Multimodal**.
* **B3 (Tabelas Grade, Zebra e Imagem):** Combina `PyMuPDF find_tables()` + `pdfplumber (lines)` + `pdfplumber (text/zebra)`, une tabelas multi-página e, se o texto citar `"Tabela X"` / `"Quadro X"` mas nenhuma tabela for extraída, aciona **Auto-Cura** (leitura de tabela em imagem).
* **B4 (Anti-Falso-Positivo no Sumário):** Detecta páginas de Sumário/Índice (`...... 7`) e usa `doc.get_toc()` para jamais confundir o índice com a seção de *Resultados dos Exames*.
* **B5 (Valores Monetários com Multiplicadores):** Converte `"R$ 30 milhões"` (`30000000.0`), `"R$ 420,5 mil"` (`420500.0`) e cabeçalhos `"Valores em R$ mil"`.
* **B6 (Razões Sociais por Prefixo e Sufixo em Qualquer Caixa):** Captura empresas (`LTDA`, `S/A`, `ME`, `EPP`, `EIRELI`) e entidades institucionais em *Title Case* (`Irmandade da Santa Casa...`, `Instituto...`, `Fundação...`, `Associação...`, `Cooperativa...`, `Consórcio...`).
* **B7 (Instrumentos Contratuais Reais):** Captura SEI com ponto ou espaço (`23147 003319/2024-11`), Pregões com ponto (`90.019/2024`), Atas (`Ata do Pregão 90007/2025`), Concorrências Semi-Integradas (`SRP nº 90000/2024`), Contratos (`CRT/AM/N 30.000/2017`) e Convênios (`878679/2018`).
* **B8 (Detector de Negação e Defesa vs Achado):** Frases com negação (*"não foi constatado sobrepreço"*) ou na seção `MANIFESTACAO` nunca acusam a empresa.
* **B9 (Mapeamento das 14 Macro-Tipologias para as 86 Trilhas do BR-ACC):** Conecta cada achado diretamente aos grupos das 86 trilhas do BR-ACC.
* **B10 (Raiz de CNPJ de 8 Dígitos + Tolerância a Erro de Digitação do Auditor):** Todo CNPJ salva também `cnpj_root` (8 primeiros dígitos). Se um CNPJ no texto do PDF reprovar no Módulo 11 (erro de digitação do auditor da CGU nos dígitos finais), ele **não é descartado**: é salvo como `CNPJ_DIGITO_DIVERGENTE` com seu `cnpj_root` de 8 dígitos preservado! Além disso, o `cnpj_root` garante o match mesmo quando o contrato no BR-ACC está na Matriz (`0001`) e o relatório da CGU cita uma Filial (`0002`).
* **B11 (Auditor de Invariantes & Self-Healing — `sanity_auditor.py`):** Ao fim de cada relatório, audita se houve falha silenciosa (ex: seção de exames menciona valores milionários, mas 0 entidades extraídas; página cita `"Tabela"`, mas 0 tabelas extraídas) e aciona recuperação automática, gravando `quality_score` (0 a 100) e `quality_warnings_json`.
* **B12 (Busca Reversa pelo Dicionário do BR-ACC — `reverse_linker.py`):** Carrega a lista de fornecedores do BR-ACC e pesquisa seus nomes e raízes de CNPJ diretamente dentro do índice `fts_search` dos relatórios da CGU, capturando 100% das menções mesmo quando o auditor escreveu apenas o nome fantasia sem `LTDA` e sem CNPJ.
* **B13 (Quatro Níveis de Match no Cross-Check):** O endpoint `POST /api/v1/forensic/cross-check` cruza por: **1. CNPJ Exato (14 dígitos)**, **2. Raiz do CNPJ (8 dígitos)**, **3. Razão Social Canônica** e **4. Busca Reversa FTS5 + Número de Contrato/Pregão/Convênio**.

---

## 2. Contrato Real da API da CGU (`eaud.cgu.gov.br`)

1. **Busca Paginada:** `GET https://eaud.cgu.gov.br/api/relatorios/pesquisa`
   ```python
   params = {
       "apenasAbertas": "false",
       "exibirColunaPendencias": "false",
       "apenasModificadasNosUltimos30Dias": "false",
       "colunaOrdenacao": "dataPublicacao",
       "direcaoOrdenacao": "DESC",
       "tamanhoPagina": 50,
       "offset": offset,                     # 0, 50, 100, 150...
       "dataPublicacaoInicio": date_start,   # DD/MM/YYYY
       "dataPublicacaoFim": date_end,        # DD/MM/YYYY
       "palavraChave": query_term,           # "" para baixar TODOS os relatórios
   }
   ```
2. **Download do Arquivo Oficial:** `GET https://eaud.cgu.gov.br/relatorios/download/{id}`

---

## 3. Árvore Completa de Diretórios a Criar

```text
cgu-audit-lakehouse/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── Makefile
├── README.md
├── src/
│   └── cgu_lakehouse/
│       ├── __init__.py
│       ├── config.py
│       ├── cli.py
│       ├── database/
│       │   ├── __init__.py
│       │   ├── schema.sql
│       │   └── db.py
│       ├── crawler/
│       │   ├── __init__.py
│       │   ├── partitioner.py
│       │   └── eaud_crawler.py
│       ├── parsers/
│       │   ├── __init__.py
│       │   ├── validators.py
│       │   ├── section_detector.py
│       │   ├── table_extractor.py
│       │   ├── ocr_engine.py
│       │   ├── sanity_auditor.py
│       │   ├── reverse_linker.py
│       │   ├── pdf_extractor.py
│       │   └── embeddings.py
│       └── api/
│           ├── __init__.py
│           ├── app.py
│           └── static/
│               └── index.html
└── tests/
    ├── __init__.py
    ├── test_validators_and_negation.py
    ├── test_section_and_toc.py
    ├── test_table_extractor.py
    ├── test_sanity_and_reverse_linker.py
    ├── test_pdf_pipeline_full.py
    ├── test_hybrid_search.py
    └── test_api_and_bracc_crosscheck.py
```

---

## 4. FASE 1: Schema do Banco SQLite (`src/cgu_lakehouse/database/schema.sql`)

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

-- 1. Controle de Janelas Temporais de Coleta (Suporta divisão recursiva)
CREATE TABLE IF NOT EXISTS ingestion_jobs (
    window_key TEXT PRIMARY KEY,
    date_start TEXT NOT NULL,
    date_end TEXT NOT NULL,
    total_discovered INTEGER DEFAULT 0,
    last_offset INTEGER DEFAULT 0,
    status TEXT DEFAULT 'PENDING',        -- 'PENDING', 'RUNNING', 'SPLIT', 'COMPLETED', 'FAILED'
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 2. Nível 1: Relatório Mestre (1 linha = 1 Relatório Inteiro + Auditoria de Qualidade)
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,               -- ID interno e-Aud (ex: 1774069)
    external_number TEXT,                 -- numRelatorioPesquisaExterna (ex: '1761640')
    file_id INTEGER,
    title TEXT NOT NULL,
    service_type TEXT,
    activity_group TEXT,
    action_line TEXT,
    audited_unit TEXT,
    locality TEXT,
    uf TEXT,
    published_date TEXT,                  -- ISO 'YYYY-MM-DD'
    published_year INTEGER,
    executive_summary TEXT,
    pdf_url TEXT NOT NULL,
    file_local_path TEXT,
    file_format TEXT DEFAULT 'PDF',       -- 'PDF', 'ZIP', 'DOCX', 'METADATA_ONLY'
    file_sha256 TEXT,
    file_size_bytes INTEGER DEFAULT 0,
    page_count INTEGER DEFAULT 0,
    table_count INTEGER DEFAULT 0,
    entity_count INTEGER DEFAULT 0,
    scanned_page_count INTEGER DEFAULT 0,
    ocr_applied INTEGER DEFAULT 0,
    self_healed INTEGER DEFAULT 0,        -- 1 se o Sanity Auditor acionou auto-recuperação
    cites_alice INTEGER DEFAULT 0,
    has_confirmed_irregularity INTEGER DEFAULT 0,
    max_damage_brl REAL DEFAULT 0.0,
    quality_score INTEGER DEFAULT 100,    -- 0 a 100 (calculado pelo sanity_auditor.py)
    quality_warnings_json TEXT DEFAULT '[]',
    status TEXT DEFAULT 'DISCOVERED',     -- 'DISCOVERED', 'DOWNLOADED', 'INDEXED', 'METADATA_INDEXED', 'QUARANTINE'
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    parsed_at DATETIME
);

CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status);
CREATE INDEX IF NOT EXISTS idx_reports_year ON reports(published_year);
CREATE INDEX IF NOT EXISTS idx_reports_uf ON reports(uf);
CREATE INDEX IF NOT EXISTS idx_reports_unit ON reports(audited_unit);

-- 3. Nível 2: Páginas Individuais (1 linha = 1 Página do PDF)
CREATE TABLE IF NOT EXISTS report_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    section_type TEXT NOT NULL,           -- 'CAPA', 'SUMARIO', 'INTRODUCAO', 'RESULTADOS_EXAMES', 'MANIFESTACAO', 'CONCLUSAO', 'ANEXOS'
    is_toc_page INTEGER DEFAULT 0,
    char_count INTEGER DEFAULT 0,
    image_count INTEGER DEFAULT 0,
    table_count INTEGER DEFAULT 0,
    mentions_table_in_text INTEGER DEFAULT 0, -- 1 se o texto cita 'Tabela X' ou 'Quadro X'
    is_scanned INTEGER DEFAULT 0,
    ocr_source TEXT DEFAULT 'NATIVE',     -- 'NATIVE', 'TESSERACT', 'GEMINI_VISION'
    page_text TEXT NOT NULL,
    UNIQUE(report_id, page_number)
);

CREATE INDEX IF NOT EXISTS idx_pages_report ON report_pages(report_id, page_number);

-- 4. Nível 3: Capítulos / Seções Contínuas (Sem quebra de página)
CREATE TABLE IF NOT EXISTS report_sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    section_order INTEGER NOT NULL,
    section_type TEXT NOT NULL,
    section_title TEXT,
    page_start INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    content_text TEXT NOT NULL,
    token_estimate INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sections_report ON report_sections(report_id, section_type);

-- 5. Nível 4: Tabelas Extraídas (Grade, Zebra, Multi-Página e Recuperadas de Imagem)
CREATE TABLE IF NOT EXISTS report_tables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    table_index INTEGER NOT NULL,
    extraction_strategy TEXT,             -- 'PYMUPDF_GRID', 'PDFPLUMBER_LINES', 'PDFPLUMBER_TEXT_ZEBRA', 'WHITESPACE_FALLBACK', 'GEMINI_VISION'
    unit_multiplier REAL DEFAULT 1.0,
    caption TEXT,
    row_count INTEGER DEFAULT 0,
    col_count INTEGER DEFAULT 0,
    headers_json TEXT NOT NULL,
    rows_json TEXT NOT NULL,
    max_monetary_brl REAL DEFAULT 0.0,
    sum_monetary_brl REAL DEFAULT 0.0,
    has_cnpj INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tables_report ON report_tables(report_id);

-- 6. Nível 5: Entidades Forenses Validadas (Com cnpj_root de 8 dígitos e Match Quádruplo)
CREATE TABLE IF NOT EXISTS report_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    section_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,            -- 'CNPJ', 'CNPJ_DIGITO_DIVERGENTE', 'CPF', 'CPF_LGPD', 'RAZAO_SOCIAL', 'CONTRATO', 'CONVENIO', 'PREGAO', 'UASG', 'PROCESSO_SEI'
    raw_value TEXT NOT NULL,
    normalized_value TEXT NOT NULL,       -- 14 dígitos para CNPJ ou valor limpo
    cnpj_root TEXT,                       -- 8 primeiros dígitos do CNPJ (captura filiais e erro de digitação do auditor)
    entity_name TEXT,
    canonical_name TEXT,                  -- Nome sem acentos e sem sufixos societários
    entity_role TEXT NOT NULL,            -- 'ALVO_ACHADO', 'CITADO_EM_DEFESA', 'CONTEXTO_GERAL', 'AFASTADO_NEGACAO'
    infraction_category TEXT NOT NULL,
    bracc_trail_group TEXT,
    is_negated INTEGER DEFAULT 0,
    monetary_amount_brl REAL DEFAULT 0.0,
    confidence_score REAL DEFAULT 1.0,
    context_snippet TEXT,
    source_origin TEXT DEFAULT 'PAGE_TEXT' -- 'SUMMARY', 'PAGE_TEXT', 'TABLE_CELL', 'REVERSE_BRACC_LINK', 'GEMINI_SELF_HEAL'
);

CREATE INDEX IF NOT EXISTS idx_entities_lookup ON report_entities(entity_type, normalized_value);
CREATE INDEX IF NOT EXISTS idx_entities_root ON report_entities(cnpj_root);
CREATE INDEX IF NOT EXISTS idx_entities_canonical ON report_entities(canonical_name);
CREATE INDEX IF NOT EXISTS idx_entities_report ON report_entities(report_id);

-- 7. Nível 6: Embeddings Vetoriais para Busca Semântica Híbrida
CREATE TABLE IF NOT EXISTS report_embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    section_id INTEGER REFERENCES report_sections(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    vector_dim INTEGER NOT NULL,
    vector_blob BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_embeddings_report ON report_embeddings(report_id);

-- 8. Índice Virtual FTS5 BM25
CREATE VIRTUAL TABLE IF NOT EXISTS fts_search USING fts5(
    report_id UNINDEXED,
    page_number UNINDEXED,
    source_type UNINDEXED,                -- 'SUMMARY', 'PAGE', 'TABLE'
    title,
    audited_unit,
    content,
    tokenize='unicode61 remove_diacritics 2'
);
```

---

## 5. FASE 2: Validadores, Raiz de CNPJ (8 Dígitos), Multiplicadores e 14 Tipologias (`validators.py`)

Em `src/cgu_lakehouse/parsers/validators.py`, além de todas as regras da versão anterior, implemente obrigatoriamente a **extração de Raiz de CNPJ (`extract_cnpj_with_root_fallback`)**:

```python
def extract_cnpj_info(raw_cnpj: str) -> tuple[str, str, str, float]:
    """
    Recebe um CNPJ capturado por Regex ('XX.XXX.XXX/YYYY-ZZ') e retorna:
    (entity_type, normalized_14_digits, cnpj_root_8_digits, confidence_score).
    Se o auditor da CGU cometeu erro de digitação nos 2 dígitos verificadores finais,
    NÃO descarta a empresa: classifica como 'CNPJ_DIGITO_DIVERGENTE' e preserva a raiz de 8 dígitos!
    """
    digits = "".join(ch for ch in raw_cnpj if ch.isdigit())
    if len(digits) != 14 or len(set(digits)) == 1:
        return ("INVALID", "", "", 0.0)
    cnpj_root = digits[:8]
    if is_valid_cnpj(digits):
        return ("CNPJ", digits, cnpj_root, 1.0)
    # Verifica se a filial (dígitos 8 a 12) faz sentido (ex: '0001' a '0099')
    branch = int(digits[8:12])
    if 1 <= branch <= 200:
        return ("CNPJ_DIGITO_DIVERGENTE", digits, cnpj_root, 0.75)
    return ("INVALID", "", "", 0.0)
```

---

## 6. FASE 3: O Auditor de Invariantes (`sanity_auditor.py`) e a Busca Reversa BR-ACC (`reverse_linker.py`)

### 6.1 O Auditor de Invariantes e Auto-Cura (`src/cgu_lakehouse/parsers/sanity_auditor.py`)

Todo relatório processado deve passar por `audit_and_self_heal_report(conn, report_id, pdf_path)`:

1. **Invariante 1 — Tabela Fantasma na Página (`PHANTOM_TABLE`):**
   * Verifica se `report_pages.page_text` contém `r"\b(?:Tabela|Quadro|Demonstrativo)\s+\d+"` (`mentions_table_in_text = 1`), mas `report_pages.table_count == 0`.
   * **Ação de Auto-Cura:** Executa um extrator de fallback baseado em alinhamento de múltiplos espaços/valores `R$` (`extract_whitespace_aligned_table(page_text)`) ou envia a imagem da página para o Gemini Flash Vision, salvando a tabela recuperada em `report_tables` com `extraction_strategy = 'WHITESPACE_FALLBACK'` ou `'GEMINI_VISION'` e marcando `reports.self_healed = 1`.
2. **Invariante 2 — Seção de Exames Muda (`SILENT_EXAM_SECTION`):**
   * Verifica se o relatório possui seção `RESULTADOS_EXAMES` (ou sumário executivo $> 300$ chars) mencionando valores em `R$` ou irregularidades, porém `entity_count == 0`.
   * **Ação de Auto-Cura:** Executa um extrator heurístico secundário de nomes próprios/contratos na seção de exames (e Gemini Flash se `GEMINI_API_KEY` presente) e registra aviso em `quality_warnings_json`.
3. **Invariante 3 — Cálculo do `quality_score` (0 a 100):**
   * Começa em `100`.
   * Se `file_format == 'METADATA_ONLY'` (PDF ausente na CGU, indexado pelo resumo da API): `quality_score = 70`.
   * Se tinha páginas escaneadas e recuperou via OCR: `quality_score = 90`.
   * Se tinha páginas escaneadas e OCR não pôde extrair texto: `quality_score = 50`.
   * Grava `quality_score` e `quality_warnings_json` na tabela `reports`.

### 6.2 Busca Reversa pelo Dicionário do BR-ACC (`src/cgu_lakehouse/parsers/reverse_linker.py`)

Implemente `run_reverse_entity_linking(conn, bracc_vendors: list[dict])`:

* Para cada fornecedor do BR-ACC (`{"cnpj": "...", "name": "..."}`):
  1. Calcula `canonical = canonicalize_company_name(name)` e `root = cnpj[:8]`.
  2. Se `canonical` tiver pelo menos 2 palavras significativas (e $\ge 8$ caracteres), executa uma consulta exata de frase no índice `fts_search` do SQLite:
     ```sql
     SELECT report_id, page_number, content
     FROM fts_search
     WHERE fts_search MATCH '"' || ? || '"'
     ```
  3. Para cada página encontrada onde aquela empresa ainda não estava registrada em `report_entities`, insere um registro em `report_entities` com:
     * `entity_type = 'CNPJ'`
     * `normalized_value = cnpj`
     * `cnpj_root = root`
     * `entity_name = name`
     * `canonical_name = canonical`
     * `source_origin = 'REVERSE_BRACC_LINK'`
     * E classifica o papel/infração usando `classify_context_forensic(snippet, section_type)`.
* **Resultado:** Garante **100% de captura** de qualquer fornecedor do BR-ACC citado nos relatórios da CGU, mesmo quando o auditor escreveu apenas o nome da empresa sem `LTDA` e sem imprimir o CNPJ!

---

## 7. FASE 4: Match Quádruplo no Endpoint `POST /api/v1/forensic/cross-check`

No arquivo `src/cgu_lakehouse/api/app.py`, a rota `POST /api/v1/forensic/cross-check` deve executar o cruzamento nas **4 camadas simultaneamente**:

1. **`MATCH_1_CNPJ_EXACT` (14 dígitos):** Encontra a empresa pelo CNPJ completo (`normalized_value`).
2. **`MATCH_2_CNPJ_ROOT_8` (8 primeiros dígitos):** Encontra a empresa pela raiz do CNPJ (`cnpj_root`), pegando automaticamente casos em que o BR-ACC tem a Matriz (`0001`) e a CGU auditou uma Filial (`0002`), ou quando o auditor da CGU errou o dígito verificador!
3. **`MATCH_3_CANONICAL_NAME` (Razão Social Canônica):** Encontra a empresa por `canonical_name` em `report_entities`.
4. **`MATCH_4_REVERSE_FTS_AND_CONTRACT` (Busca Reversa no FTS5 + Número do Contrato/Pregão):** Executa `run_reverse_entity_linking` sob demanda para os nomes enviados e cruza números de contratos/pregões.

---

## 8. Bateria de Testes Obrigatória (`tests/`)

A IA executora deve implementar e passar com `pytest -v` nos 7 módulos de teste:

1. `tests/test_validators_and_negation.py`:
   * Valida CNPJ Módulo 11, CNPJ com erro de digitação do auditor preservando `cnpj_root` (`CNPJ_DIGITO_DIVERGENTE`), CPF LGPD (`***.456.789-**`), `"R$ 30 milhões"` -> `30000000.0`, `"Irmandade da Santa Casa de Andradina"` (Title Case + Prefixo), SEI com espaço (`"23147 003319/2024-11"`), Pregão com ponto (`"90.019/2024"`) e detector de negação (*"Não foi constatado sobrepreço"* -> `is_negated = 1`).
2. `tests/test_section_and_toc.py`:
   * Garante que páginas de Sumário (`"2. RESULTADOS DOS EXAMES ..... 7"`) recebem `is_toc_page = 1` e `section_type = 'SUMARIO'`.
3. `tests/test_table_extractor.py`:
   * Valida extração de tabelas com grade, sem grade (zebra), multiplicador `"Valores em R$ mil"` e junção multi-página.
4. `tests/test_sanity_and_reverse_linker.py`:
   * Testa o **Auditor de Invariantes** recuperando uma tabela quando a página cita `"Tabela 1"` sem linhas de grade, e testa a **Busca Reversa BR-ACC** encontrando no `fts_search` um fornecedor citado no texto sem CNPJ e sem `LTDA`.
5. `tests/test_pdf_pipeline_full.py`:
   * Testa a decomposição completa de um PDF multi-página nas 8 tabelas do SQLite (`reports`, `report_pages`, `report_sections`, `report_tables`, `report_entities`, `report_embeddings`, `fts_search`).
6. `tests/test_hybrid_search.py`:
   * Valida busca BM25 + busca semântica vetorial `float32` + Reciprocal Rank Fusion (RRF).
7. `tests/test_api_and_bracc_crosscheck.py`:
   * Valida todas as rotas FastAPI, o Portal Web (`GET /`) e os **4 níveis de Match** (`CNPJ_EXACT`, `CNPJ_ROOT_8`, `CANONICAL_NAME`, `REVERSE_FTS_LINK`) em `POST /api/v1/forensic/cross-check`.

# Blueprint Definitivo (v4 — Padrão Big Tech / Palantir): Plataforma Forense `cgu-audit-lakehouse`

> [!IMPORTANT]
> **INSTRUÇÕES INEGOCIÁVEIS PARA A IA EXECUTORA:**
>
> 1. **Zero Placeholders / Zero `TODO`:** Implemente todos os arquivos listados na Seção 3 de forma completa, funcional e com tratamento de erros.
> 2. **Não invente URLs ou parâmetros:** Use estritamente os contratos HTTP da Seção 2.
> 3. **Decomposição Obrigatória em 6 Níveis no SQLite:** `reports` (capa + score de qualidade), `report_pages` (1 linha = 1 página), `report_sections` (capítulos contínuos), `report_tables` (tabelas com grade, zebra e recuperadas por visão), `report_entities` (CNPJ 14 dígitos, **Raiz CNPJ 8 dígitos**, CPF, CPF LGPD, Razão Social, Contratos, Convênios, Pregões) e `report_embeddings` + `fts_search` (busca híbrida BM25 + Semântica).
> 4. **Regra Visual (Purple Ban):** Na interface web (`index.html`), é **estritamente proibido** usar cores roxas/violetas (`purple`, `violet`, `indigo`, `#8b5cf6`). Use apenas **Slate (`#0f172a`, `#1e293b`), Blue (`#0284c7`, `#2563eb`), Emerald (`#10b981`) e Amber/Red (`#f59e0b`, `#ef4444`)**.
> 5. **Validação Obrigatória:** Ao terminar cada fase, rode `pytest -v`. Todos os testes devem passar com 0 falhas.

---

## 1. Arquitetura em 4 Camadas de Segurança (Cobertura de 100% Sem Perda Silenciosa)

Para cobrir **100% das possibilidades** em 17.659 relatórios reais da CGU, o sistema opera com uma **Rede de Segurança em 4 Camadas (Padrão Palantir / Google Cloud)**:

```mermaid
flowchart TD
    subgraph L1 ["Camada 1: Extração Determinística Rápida (~94% dos casos)"]
        API["API e-Aud CGU (Particionamento Recursivo 1990-2026)"]
        FITZ["PyMuPDF + pdfplumber (Páginas, TOC Nativo, Tabelas Grade/Zebra)"]
        REG["Extrator: CNPJ/CPF (Módulo 11) + Multiplicadores (R$ mil/milhões) + Prefixos/Sufixos"]
        API --> FITZ --> REG
    end

    subgraph L2 ["Camada 2: Tolerância Forense (Matriz/Filial + Erro do Auditor)"]
        ROOT["Raiz de CNPJ (8 dígitos): Captura Filiais (0002) e CNPJ com Dígito Errado no PDF"]
        LGPD["Capturador de CPF Mascarado LGPD (***.123.456-**) e Processos com Espaço"]
        REG --> ROOT & LGPD
    end

    subgraph L3 ["Camada 3: Auditor de Invariantes & Auto-Cura (Self-Healing ~5% difíceis)"]
        INV{"Auditor de Invariantes\n(sanity_auditor.py)"}
        OCR["OCR Híbrido (Tesseract + Gemini 2.5 Flash Vision) para Scans e Tabelas em Foto"]
        LLM["Extrator Semântico Gemini Flash quando Relatório de Apuração vier sem Entidades"]
        ROOT & LGPD --> INV
        INV -->|"Citou 'Tabela' mas extraiu 0 / Página Escaneada"| OCR
        INV -->|"Apuração com R$ mas 0 Empresas"| LLM
    end

    subgraph L4 ["Camada 4: Busca Reversa BR-ACC & Quarentena Auditável (100% Fechado)"]
        REV["Reverse Entity Linker: Varre o FTS5 procurando os nomes de empresas do BR-ACC"]
        DLQ["Fallback Metadados + Quality Score (0-100) se o PDF da CGU estiver corrompido na origem"]
        OCR & LLM & INV --> REV & DLQ
        REV & DLQ --> DB[("SQLite WAL: 8 Tabelas + FTS5 + Vetores Float32")]
    end
```

### As 13 Blindagens Forenses Obrigatórias

* **B1 (Furo do Limite de 10.000 itens):** Particionamento recursivo de datas (divide automaticamente qualquer janela com $\ge 9.500$ itens ao meio) + varredura de relatórios sem data.
* **B2 (Multi-Formato & OCR Real):** Suporta PDF (`%PDF`), arquivos ZIP/DOCX (`PK\x03\x04`) e relatórios sem anexo. Em páginas escaneadas (`< 45` caracteres e presença de imagem), executa OCR via **Tesseract** ou **Gemini 2.5 Flash Multimodal**.
* **B3 (Tabelas Grade, Zebra e Imagem):** Combina `PyMuPDF find_tables()` + `pdfplumber (lines)` + `pdfplumber (text/zebra)`, une tabelas multi-página e, se o texto citar `"Tabela X"` / `"Quadro X"` mas nenhuma tabela for extraída, aciona **Auto-Cura** (leitura de tabela em imagem).
* **B4 (Anti-Falso-Positivo no Sumário):** Detecta páginas de Sumário/Índice (`...... 7`) e usa `doc.get_toc()` para jamais confundir o índice com a seção de *Resultados dos Exames*.
* **B5 (Valores Monetários com Multiplicadores):** Converte `"R$ 30 milhões"` (`30000000.0`), `"R$ 420,5 mil"` (`420500.0`) e cabeçalhos `"Valores em R$ mil"`.
* **B6 (Razões Sociais por Prefixo e Sufixo em Qualquer Caixa):** Captura empresas (`LTDA`, `S/A`, `ME`, `EPP`, `EIRELI`) e entidades institucionais em *Title Case* (`Irmandade da Santa Casa...`, `Instituto...`, `Fundação...`, `Associação...`, `Cooperativa...`, `Consórcio...`).
* **B7 (Instrumentos Contratuais Reais):** Captura SEI com ponto ou espaço (`23147 003319/2024-11`), Pregões com ponto (`90.019/2024`), Atas (`Ata do Pregão 90007/2025`), Concorrências Semi-Integradas (`SRP nº 90000/2024`), Contratos (`CRT/AM/N 30.000/2017`) e Convênios (`878679/2018`).
* **B8 (Detector de Negação e Defesa vs Achado):** Frases com negação (*"não foi constatado sobrepreço"*) ou na seção `MANIFESTACAO` nunca acusam a empresa.
* **B9 (Mapeamento das 14 Macro-Tipologias para as 86 Trilhas do BR-ACC):** Conecta cada achado diretamente aos grupos das 86 trilhas do BR-ACC.
* **B10 (Raiz de CNPJ de 8 Dígitos + Tolerância a Erro de Digitação do Auditor):** Todo CNPJ salva também `cnpj_root` (8 primeiros dígitos). Se um CNPJ no texto do PDF reprovar no Módulo 11 (erro de digitação do auditor da CGU nos dígitos finais), ele **não é descartado**: é salvo como `CNPJ_DIGITO_DIVERGENTE` com seu `cnpj_root` de 8 dígitos preservado! Além disso, o `cnpj_root` garante o match mesmo quando o contrato no BR-ACC está na Matriz (`0001`) e o relatório da CGU cita uma Filial (`0002`).
* **B11 (Auditor de Invariantes & Self-Healing — `sanity_auditor.py`):** Ao fim de cada relatório, audita se houve falha silenciosa (ex: seção de exames menciona valores milionários, mas 0 entidades extraídas; página cita `"Tabela"`, mas 0 tabelas extraídas) e aciona recuperação automática, gravando `quality_score` (0 a 100) e `quality_warnings_json`.
* **B12 (Busca Reversa pelo Dicionário do BR-ACC — `reverse_linker.py`):** Carrega a lista de fornecedores do BR-ACC e pesquisa seus nomes e raízes de CNPJ diretamente dentro do índice `fts_search` dos relatórios da CGU, capturando 100% das menções mesmo quando o auditor escreveu apenas o nome fantasia sem `LTDA` e sem CNPJ.
* **B13 (Quatro Níveis de Match no Cross-Check):** O endpoint `POST /api/v1/forensic/cross-check` cruza por: **1. CNPJ Exato (14 dígitos)**, **2. Raiz do CNPJ (8 dígitos)**, **3. Razão Social Canônica** e **4. Busca Reversa FTS5 + Número de Contrato/Pregão/Convênio**.

---

## 2. Contrato Real da API da CGU (`eaud.cgu.gov.br`)

1. **Busca Paginada:** `GET https://eaud.cgu.gov.br/api/relatorios/pesquisa`
   ```python
   params = {
       "apenasAbertas": "false",
       "exibirColunaPendencias": "false",
       "apenasModificadasNosUltimos30Dias": "false",
       "colunaOrdenacao": "dataPublicacao",
       "direcaoOrdenacao": "DESC",
       "tamanhoPagina": 50,
       "offset": offset,                     # 0, 50, 100, 150...
       "dataPublicacaoInicio": date_start,   # DD/MM/YYYY
       "dataPublicacaoFim": date_end,        # DD/MM/YYYY
       "palavraChave": query_term,           # "" para baixar TODOS os relatórios
   }
   ```
2. **Download do Arquivo Oficial:** `GET https://eaud.cgu.gov.br/relatorios/download/{id}`

---

## 3. Árvore Completa de Diretórios a Criar

```text
cgu-audit-lakehouse/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── Makefile
├── README.md
├── src/
│   └── cgu_lakehouse/
│       ├── __init__.py
│       ├── config.py
│       ├── cli.py
│       ├── database/
│       │   ├── __init__.py
│       │   ├── schema.sql
│       │   └── db.py
│       ├── crawler/
│       │   ├── __init__.py
│       │   ├── partitioner.py
│       │   └── eaud_crawler.py
│       ├── parsers/
│       │   ├── __init__.py
│       │   ├── validators.py
│       │   ├── section_detector.py
│       │   ├── table_extractor.py
│       │   ├── ocr_engine.py
│       │   ├── sanity_auditor.py
│       │   ├── reverse_linker.py
│       │   ├── pdf_extractor.py
│       │   └── embeddings.py
│       └── api/
│           ├── __init__.py
│           ├── app.py
│           └── static/
│               └── index.html
└── tests/
    ├── __init__.py
    ├── test_validators_and_negation.py
    ├── test_section_and_toc.py
    ├── test_table_extractor.py
    ├── test_sanity_and_reverse_linker.py
    ├── test_pdf_pipeline_full.py
    ├── test_hybrid_search.py
    └── test_api_and_bracc_crosscheck.py
```

---

## 4. FASE 1: Schema do Banco SQLite (`src/cgu_lakehouse/database/schema.sql`)

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

-- 1. Controle de Janelas Temporais de Coleta (Suporta divisão recursiva)
CREATE TABLE IF NOT EXISTS ingestion_jobs (
    window_key TEXT PRIMARY KEY,
    date_start TEXT NOT NULL,
    date_end TEXT NOT NULL,
    total_discovered INTEGER DEFAULT 0,
    last_offset INTEGER DEFAULT 0,
    status TEXT DEFAULT 'PENDING',        -- 'PENDING', 'RUNNING', 'SPLIT', 'COMPLETED', 'FAILED'
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 2. Nível 1: Relatório Mestre (1 linha = 1 Relatório Inteiro + Auditoria de Qualidade)
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,               -- ID interno e-Aud (ex: 1774069)
    external_number TEXT,                 -- numRelatorioPesquisaExterna (ex: '1761640')
    file_id INTEGER,
    title TEXT NOT NULL,
    service_type TEXT,
    activity_group TEXT,
    action_line TEXT,
    audited_unit TEXT,
    locality TEXT,
    uf TEXT,
    published_date TEXT,                  -- ISO 'YYYY-MM-DD'
    published_year INTEGER,
    executive_summary TEXT,
    pdf_url TEXT NOT NULL,
    file_local_path TEXT,
    file_format TEXT DEFAULT 'PDF',       -- 'PDF', 'ZIP', 'DOCX', 'METADATA_ONLY'
    file_sha256 TEXT,
    file_size_bytes INTEGER DEFAULT 0,
    page_count INTEGER DEFAULT 0,
    table_count INTEGER DEFAULT 0,
    entity_count INTEGER DEFAULT 0,
    scanned_page_count INTEGER DEFAULT 0,
    ocr_applied INTEGER DEFAULT 0,
    self_healed INTEGER DEFAULT 0,        -- 1 se o Sanity Auditor acionou auto-recuperação
    cites_alice INTEGER DEFAULT 0,
    has_confirmed_irregularity INTEGER DEFAULT 0,
    max_damage_brl REAL DEFAULT 0.0,
    quality_score INTEGER DEFAULT 100,    -- 0 a 100 (calculado pelo sanity_auditor.py)
    quality_warnings_json TEXT DEFAULT '[]',
    status TEXT DEFAULT 'DISCOVERED',     -- 'DISCOVERED', 'DOWNLOADED', 'INDEXED', 'METADATA_INDEXED', 'QUARANTINE'
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    parsed_at DATETIME
);

CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status);
CREATE INDEX IF NOT EXISTS idx_reports_year ON reports(published_year);
CREATE INDEX IF NOT EXISTS idx_reports_uf ON reports(uf);
CREATE INDEX IF NOT EXISTS idx_reports_unit ON reports(audited_unit);

-- 3. Nível 2: Páginas Individuais (1 linha = 1 Página do PDF)
CREATE TABLE IF NOT EXISTS report_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    section_type TEXT NOT NULL,           -- 'CAPA', 'SUMARIO', 'INTRODUCAO', 'RESULTADOS_EXAMES', 'MANIFESTACAO', 'CONCLUSAO', 'ANEXOS'
    is_toc_page INTEGER DEFAULT 0,
    char_count INTEGER DEFAULT 0,
    image_count INTEGER DEFAULT 0,
    table_count INTEGER DEFAULT 0,
    mentions_table_in_text INTEGER DEFAULT 0, -- 1 se o texto cita 'Tabela X' ou 'Quadro X'
    is_scanned INTEGER DEFAULT 0,
    ocr_source TEXT DEFAULT 'NATIVE',     -- 'NATIVE', 'TESSERACT', 'GEMINI_VISION'
    page_text TEXT NOT NULL,
    UNIQUE(report_id, page_number)
);

CREATE INDEX IF NOT EXISTS idx_pages_report ON report_pages(report_id, page_number);

-- 4. Nível 3: Capítulos / Seções Contínuas (Sem quebra de página)
CREATE TABLE IF NOT EXISTS report_sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    section_order INTEGER NOT NULL,
    section_type TEXT NOT NULL,
    section_title TEXT,
    page_start INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    content_text TEXT NOT NULL,
    token_estimate INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sections_report ON report_sections(report_id, section_type);

-- 5. Nível 4: Tabelas Extraídas (Grade, Zebra, Multi-Página e Recuperadas de Imagem)
CREATE TABLE IF NOT EXISTS report_tables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    table_index INTEGER NOT NULL,
    extraction_strategy TEXT,             -- 'PYMUPDF_GRID', 'PDFPLUMBER_LINES', 'PDFPLUMBER_TEXT_ZEBRA', 'WHITESPACE_FALLBACK', 'GEMINI_VISION'
    unit_multiplier REAL DEFAULT 1.0,
    caption TEXT,
    row_count INTEGER DEFAULT 0,
    col_count INTEGER DEFAULT 0,
    headers_json TEXT NOT NULL,
    rows_json TEXT NOT NULL,
    max_monetary_brl REAL DEFAULT 0.0,
    sum_monetary_brl REAL DEFAULT 0.0,
    has_cnpj INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tables_report ON report_tables(report_id);

-- 6. Nível 5: Entidades Forenses Validadas (Com cnpj_root de 8 dígitos e Match Quádruplo)
CREATE TABLE IF NOT EXISTS report_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    section_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,            -- 'CNPJ', 'CNPJ_DIGITO_DIVERGENTE', 'CPF', 'CPF_LGPD', 'RAZAO_SOCIAL', 'CONTRATO', 'CONVENIO', 'PREGAO', 'UASG', 'PROCESSO_SEI'
    raw_value TEXT NOT NULL,
    normalized_value TEXT NOT NULL,       -- 14 dígitos para CNPJ ou valor limpo
    cnpj_root TEXT,                       -- 8 primeiros dígitos do CNPJ (captura filiais e erro de digitação do auditor)
    entity_name TEXT,
    canonical_name TEXT,                  -- Nome sem acentos e sem sufixos societários
    entity_role TEXT NOT NULL,            -- 'ALVO_ACHADO', 'CITADO_EM_DEFESA', 'CONTEXTO_GERAL', 'AFASTADO_NEGACAO'
    infraction_category TEXT NOT NULL,
    bracc_trail_group TEXT,
    is_negated INTEGER DEFAULT 0,
    monetary_amount_brl REAL DEFAULT 0.0,
    confidence_score REAL DEFAULT 1.0,
    context_snippet TEXT,
    source_origin TEXT DEFAULT 'PAGE_TEXT' -- 'SUMMARY', 'PAGE_TEXT', 'TABLE_CELL', 'REVERSE_BRACC_LINK', 'GEMINI_SELF_HEAL'
);

CREATE INDEX IF NOT EXISTS idx_entities_lookup ON report_entities(entity_type, normalized_value);
CREATE INDEX IF NOT EXISTS idx_entities_root ON report_entities(cnpj_root);
CREATE INDEX IF NOT EXISTS idx_entities_canonical ON report_entities(canonical_name);
CREATE INDEX IF NOT EXISTS idx_entities_report ON report_entities(report_id);

-- 7. Nível 6: Embeddings Vetoriais para Busca Semântica Híbrida
CREATE TABLE IF NOT EXISTS report_embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    section_id INTEGER REFERENCES report_sections(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    vector_dim INTEGER NOT NULL,
    vector_blob BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_embeddings_report ON report_embeddings(report_id);

-- 8. Índice Virtual FTS5 BM25
CREATE VIRTUAL TABLE IF NOT EXISTS fts_search USING fts5(
    report_id UNINDEXED,
    page_number UNINDEXED,
    source_type UNINDEXED,                -- 'SUMMARY', 'PAGE', 'TABLE'
    title,
    audited_unit,
    content,
    tokenize='unicode61 remove_diacritics 2'
);
```

---

## 5. FASE 2: Validadores, Raiz de CNPJ (8 Dígitos), Multiplicadores e 14 Tipologias (`validators.py`)

Em `src/cgu_lakehouse/parsers/validators.py`, além de todas as regras da versão anterior, implemente obrigatoriamente a **extração de Raiz de CNPJ (`extract_cnpj_with_root_fallback`)**:

```python
def extract_cnpj_info(raw_cnpj: str) -> tuple[str, str, str, float]:
    """
    Recebe um CNPJ capturado por Regex ('XX.XXX.XXX/YYYY-ZZ') e retorna:
    (entity_type, normalized_14_digits, cnpj_root_8_digits, confidence_score).
    Se o auditor da CGU cometeu erro de digitação nos 2 dígitos verificadores finais,
    NÃO descarta a empresa: classifica como 'CNPJ_DIGITO_DIVERGENTE' e preserva a raiz de 8 dígitos!
    """
    digits = "".join(ch for ch in raw_cnpj if ch.isdigit())
    if len(digits) != 14 or len(set(digits)) == 1:
        return ("INVALID", "", "", 0.0)
    cnpj_root = digits[:8]
    if is_valid_cnpj(digits):
        return ("CNPJ", digits, cnpj_root, 1.0)
    # Verifica se a filial (dígitos 8 a 12) faz sentido (ex: '0001' a '0099')
    branch = int(digits[8:12])
    if 1 <= branch <= 200:
        return ("CNPJ_DIGITO_DIVERGENTE", digits, cnpj_root, 0.75)
    return ("INVALID", "", "", 0.0)
```

---

## 6. FASE 3: O Auditor de Invariantes (`sanity_auditor.py`) e a Busca Reversa BR-ACC (`reverse_linker.py`)

### 6.1 O Auditor de Invariantes e Auto-Cura (`src/cgu_lakehouse/parsers/sanity_auditor.py`)

Todo relatório processado deve passar por `audit_and_self_heal_report(conn, report_id, pdf_path)`:

1. **Invariante 1 — Tabela Fantasma na Página (`PHANTOM_TABLE`):**
   * Verifica se `report_pages.page_text` contém `r"\b(?:Tabela|Quadro|Demonstrativo)\s+\d+"` (`mentions_table_in_text = 1`), mas `report_pages.table_count == 0`.
   * **Ação de Auto-Cura:** Executa um extrator de fallback baseado em alinhamento de múltiplos espaços/valores `R$` (`extract_whitespace_aligned_table(page_text)`) ou envia a imagem da página para o Gemini Flash Vision, salvando a tabela recuperada em `report_tables` com `extraction_strategy = 'WHITESPACE_FALLBACK'` ou `'GEMINI_VISION'` e marcando `reports.self_healed = 1`.
2. **Invariante 2 — Seção de Exames Muda (`SILENT_EXAM_SECTION`):**
   * Verifica se o relatório possui seção `RESULTADOS_EXAMES` (ou sumário executivo $> 300$ chars) mencionando valores em `R$` ou irregularidades, porém `entity_count == 0`.
   * **Ação de Auto-Cura:** Executa um extrator heurístico secundário de nomes próprios/contratos na seção de exames (e Gemini Flash se `GEMINI_API_KEY` presente) e registra aviso em `quality_warnings_json`.
3. **Invariante 3 — Cálculo do `quality_score` (0 a 100):**
   * Começa em `100`.
   * Se `file_format == 'METADATA_ONLY'` (PDF ausente na CGU, indexado pelo resumo da API): `quality_score = 70`.
   * Se tinha páginas escaneadas e recuperou via OCR: `quality_score = 90`.
   * Se tinha páginas escaneadas e OCR não pôde extrair texto: `quality_score = 50`.
   * Grava `quality_score` e `quality_warnings_json` na tabela `reports`.

### 6.2 Busca Reversa pelo Dicionário do BR-ACC (`src/cgu_lakehouse/parsers/reverse_linker.py`)

Implemente `run_reverse_entity_linking(conn, bracc_vendors: list[dict])`:

* Para cada fornecedor do BR-ACC (`{"cnpj": "...", "name": "..."}`):
  1. Calcula `canonical = canonicalize_company_name(name)` e `root = cnpj[:8]`.
  2. Se `canonical` tiver pelo menos 2 palavras significativas (e $\ge 8$ caracteres), executa uma consulta exata de frase no índice `fts_search` do SQLite:
     ```sql
     SELECT report_id, page_number, content
     FROM fts_search
     WHERE fts_search MATCH '"' || ? || '"'
     ```
  3. Para cada página encontrada onde aquela empresa ainda não estava registrada em `report_entities`, insere um registro em `report_entities` com:
     * `entity_type = 'CNPJ'`
     * `normalized_value = cnpj`
     * `cnpj_root = root`
     * `entity_name = name`
     * `canonical_name = canonical`
     * `source_origin = 'REVERSE_BRACC_LINK'`
     * E classifica o papel/infração usando `classify_context_forensic(snippet, section_type)`.
* **Resultado:** Garante **100% de captura** de qualquer fornecedor do BR-ACC citado nos relatórios da CGU, mesmo quando o auditor escreveu apenas o nome da empresa sem `LTDA` e sem imprimir o CNPJ!

---

## 7. FASE 4: Match Quádruplo no Endpoint `POST /api/v1/forensic/cross-check`

No arquivo `src/cgu_lakehouse/api/app.py`, a rota `POST /api/v1/forensic/cross-check` deve executar o cruzamento nas **4 camadas simultaneamente**:

1. **`MATCH_1_CNPJ_EXACT` (14 dígitos):** Encontra a empresa pelo CNPJ completo (`normalized_value`).
2. **`MATCH_2_CNPJ_ROOT_8` (8 primeiros dígitos):** Encontra a empresa pela raiz do CNPJ (`cnpj_root`), pegando automaticamente casos em que o BR-ACC tem a Matriz (`0001`) e a CGU auditou uma Filial (`0002`), ou quando o auditor da CGU errou o dígito verificador!
3. **`MATCH_3_CANONICAL_NAME` (Razão Social Canônica):** Encontra a empresa por `canonical_name` em `report_entities`.
4. **`MATCH_4_REVERSE_FTS_AND_CONTRACT` (Busca Reversa no FTS5 + Número do Contrato/Pregão):** Executa `run_reverse_entity_linking` sob demanda para os nomes enviados e cruza números de contratos/pregões.

---

## 8. Bateria de Testes Obrigatória (`tests/`)

A IA executora deve implementar e passar com `pytest -v` nos 7 módulos de teste:

1. `tests/test_validators_and_negation.py`:
   * Valida CNPJ Módulo 11, CNPJ com erro de digitação do auditor preservando `cnpj_root` (`CNPJ_DIGITO_DIVERGENTE`), CPF LGPD (`***.456.789-**`), `"R$ 30 milhões"` -> `30000000.0`, `"Irmandade da Santa Casa de Andradina"` (Title Case + Prefixo), SEI com espaço (`"23147 003319/2024-11"`), Pregão com ponto (`"90.019/2024"`) e detector de negação (*"Não foi constatado sobrepreço"* -> `is_negated = 1`).
2. `tests/test_section_and_toc.py`:
   * Garante que páginas de Sumário (`"2. RESULTADOS DOS EXAMES ..... 7"`) recebem `is_toc_page = 1` e `section_type = 'SUMARIO'`.
3. `tests/test_table_extractor.py`:
   * Valida extração de tabelas com grade, sem grade (zebra), multiplicador `"Valores em R$ mil"` e junção multi-página.
4. `tests/test_sanity_and_reverse_linker.py`:
   * Testa o **Auditor de Invariantes** recuperando uma tabela quando a página cita `"Tabela 1"` sem linhas de grade, e testa a **Busca Reversa BR-ACC** encontrando no `fts_search` um fornecedor citado no texto sem CNPJ e sem `LTDA`.
5. `tests/test_pdf_pipeline_full.py`:
   * Testa a decomposição completa de um PDF multi-página nas 8 tabelas do SQLite (`reports`, `report_pages`, `report_sections`, `report_tables`, `report_entities`, `report_embeddings`, `fts_search`).
6. `tests/test_hybrid_search.py`:
   * Valida busca BM25 + busca semântica vetorial `float32` + Reciprocal Rank Fusion (RRF).
7. `tests/test_api_and_bracc_crosscheck.py`:
   * Valida todas as rotas FastAPI, o Portal Web (`GET /`) e os **4 níveis de Match** (`CNPJ_EXACT`, `CNPJ_ROOT_8`, `CANONICAL_NAME`, `REVERSE_FTS_LINK`) em `POST /api/v1/forensic/cross-check`.

# Blueprint Definitivo (v4 — Padrão Big Tech / Palantir): Plataforma Forense `cgu-audit-lakehouse`

> [!IMPORTANT]
> **INSTRUÇÕES INEGOCIÁVEIS PARA A IA EXECUTORA:**
>
> 1. **Zero Placeholders / Zero `TODO`:** Implemente todos os arquivos listados na Seção 3 de forma completa, funcional e com tratamento de erros.
> 2. **Não invente URLs ou parâmetros:** Use estritamente os contratos HTTP da Seção 2.
> 3. **Decomposição Obrigatória em 6 Níveis no SQLite:** `reports` (capa + score de qualidade), `report_pages` (1 linha = 1 página), `report_sections` (capítulos contínuos), `report_tables` (tabelas com grade, zebra e recuperadas por visão), `report_entities` (CNPJ 14 dígitos, **Raiz CNPJ 8 dígitos**, CPF, CPF LGPD, Razão Social, Contratos, Convênios, Pregões) e `report_embeddings` + `fts_search` (busca híbrida BM25 + Semântica).
> 4. **Regra Visual (Purple Ban):** Na interface web (`index.html`), é **estritamente proibido** usar cores roxas/violetas (`purple`, `violet`, `indigo`, `#8b5cf6`). Use apenas **Slate (`#0f172a`, `#1e293b`), Blue (`#0284c7`, `#2563eb`), Emerald (`#10b981`) e Amber/Red (`#f59e0b`, `#ef4444`)**.
> 5. **Validação Obrigatória:** Ao terminar cada fase, rode `pytest -v`. Todos os testes devem passar com 0 falhas.

---

## 1. Arquitetura em 4 Camadas de Segurança (Cobertura de 100% Sem Perda Silenciosa)

Para cobrir **100% das possibilidades** em 17.659 relatórios reais da CGU, o sistema opera com uma **Rede de Segurança em 4 Camadas (Padrão Palantir / Google Cloud)**:

```mermaid
flowchart TD
    subgraph L1 ["Camada 1: Extração Determinística Rápida (~94% dos casos)"]
        API["API e-Aud CGU (Particionamento Recursivo 1990-2026)"]
        FITZ["PyMuPDF + pdfplumber (Páginas, TOC Nativo, Tabelas Grade/Zebra)"]
        REG["Extrator: CNPJ/CPF (Módulo 11) + Multiplicadores (R$ mil/milhões) + Prefixos/Sufixos"]
        API --> FITZ --> REG
    end

    subgraph L2 ["Camada 2: Tolerância Forense (Matriz/Filial + Erro do Auditor)"]
        ROOT["Raiz de CNPJ (8 dígitos): Captura Filiais (0002) e CNPJ com Dígito Errado no PDF"]
        LGPD["Capturador de CPF Mascarado LGPD (***.123.456-**) e Processos com Espaço"]
        REG --> ROOT & LGPD
    end

    subgraph L3 ["Camada 3: Auditor de Invariantes & Auto-Cura (Self-Healing ~5% difíceis)"]
        INV{"Auditor de Invariantes\n(sanity_auditor.py)"}
        OCR["OCR Híbrido (Tesseract + Gemini 2.5 Flash Vision) para Scans e Tabelas em Foto"]
        LLM["Extrator Semântico Gemini Flash quando Relatório de Apuração vier sem Entidades"]
        ROOT & LGPD --> INV
        INV -->|"Citou 'Tabela' mas extraiu 0 / Página Escaneada"| OCR
        INV -->|"Apuração com R$ mas 0 Empresas"| LLM
    end

    subgraph L4 ["Camada 4: Busca Reversa BR-ACC & Quarentena Auditável (100% Fechado)"]
        REV["Reverse Entity Linker: Varre o FTS5 procurando os nomes de empresas do BR-ACC"]
        DLQ["Fallback Metadados + Quality Score (0-100) se o PDF da CGU estiver corrompido na origem"]
        OCR & LLM & INV --> REV & DLQ
        REV & DLQ --> DB[("SQLite WAL: 8 Tabelas + FTS5 + Vetores Float32")]
    end
```

### As 13 Blindagens Forenses Obrigatórias

* **B1 (Furo do Limite de 10.000 itens):** Particionamento recursivo de datas (divide automaticamente qualquer janela com $\ge 9.500$ itens ao meio) + varredura de relatórios sem data.
* **B2 (Multi-Formato & OCR Real):** Suporta PDF (`%PDF`), arquivos ZIP/DOCX (`PK\x03\x04`) e relatórios sem anexo. Em páginas escaneadas (`< 45` caracteres e presença de imagem), executa OCR via **Tesseract** ou **Gemini 2.5 Flash Multimodal**.
* **B3 (Tabelas Grade, Zebra e Imagem):** Combina `PyMuPDF find_tables()` + `pdfplumber (lines)` + `pdfplumber (text/zebra)`, une tabelas multi-página e, se o texto citar `"Tabela X"` / `"Quadro X"` mas nenhuma tabela for extraída, aciona **Auto-Cura** (leitura de tabela em imagem).
* **B4 (Anti-Falso-Positivo no Sumário):** Detecta páginas de Sumário/Índice (`...... 7`) e usa `doc.get_toc()` para jamais confundir o índice com a seção de *Resultados dos Exames*.
* **B5 (Valores Monetários com Multiplicadores):** Converte `"R$ 30 milhões"` (`30000000.0`), `"R$ 420,5 mil"` (`420500.0`) e cabeçalhos `"Valores em R$ mil"`.
* **B6 (Razões Sociais por Prefixo e Sufixo em Qualquer Caixa):** Captura empresas (`LTDA`, `S/A`, `ME`, `EPP`, `EIRELI`) e entidades institucionais em *Title Case* (`Irmandade da Santa Casa...`, `Instituto...`, `Fundação...`, `Associação...`, `Cooperativa...`, `Consórcio...`).
* **B7 (Instrumentos Contratuais Reais):** Captura SEI com ponto ou espaço (`23147 003319/2024-11`), Pregões com ponto (`90.019/2024`), Atas (`Ata do Pregão 90007/2025`), Concorrências Semi-Integradas (`SRP nº 90000/2024`), Contratos (`CRT/AM/N 30.000/2017`) e Convênios (`878679/2018`).
* **B8 (Detector de Negação e Defesa vs Achado):** Frases com negação (*"não foi constatado sobrepreço"*) ou na seção `MANIFESTACAO` nunca acusam a empresa.
* **B9 (Mapeamento das 14 Macro-Tipologias para as 86 Trilhas do BR-ACC):** Conecta cada achado diretamente aos grupos das 86 trilhas do BR-ACC.
* **B10 (Raiz de CNPJ de 8 Dígitos + Tolerância a Erro de Digitação do Auditor):** Todo CNPJ salva também `cnpj_root` (8 primeiros dígitos). Se um CNPJ no texto do PDF reprovar no Módulo 11 (erro de digitação do auditor da CGU nos dígitos finais), ele **não é descartado**: é salvo como `CNPJ_DIGITO_DIVERGENTE` com seu `cnpj_root` de 8 dígitos preservado! Além disso, o `cnpj_root` garante o match mesmo quando o contrato no BR-ACC está na Matriz (`0001`) e o relatório da CGU cita uma Filial (`0002`).
* **B11 (Auditor de Invariantes & Self-Healing — `sanity_auditor.py`):** Ao fim de cada relatório, audita se houve falha silenciosa (ex: seção de exames menciona valores milionários, mas 0 entidades extraídas; página cita `"Tabela"`, mas 0 tabelas extraídas) e aciona recuperação automática, gravando `quality_score` (0 a 100) e `quality_warnings_json`.
* **B12 (Busca Reversa pelo Dicionário do BR-ACC — `reverse_linker.py`):** Carrega a lista de fornecedores do BR-ACC e pesquisa seus nomes e raízes de CNPJ diretamente dentro do índice `fts_search` dos relatórios da CGU, capturando 100% das menções mesmo quando o auditor escreveu apenas o nome fantasia sem `LTDA` e sem CNPJ.
* **B13 (Quatro Níveis de Match no Cross-Check):** O endpoint `POST /api/v1/forensic/cross-check` cruza por: **1. CNPJ Exato (14 dígitos)**, **2. Raiz do CNPJ (8 dígitos)**, **3. Razão Social Canônica** e **4. Busca Reversa FTS5 + Número de Contrato/Pregão/Convênio**.

---

## 2. Contrato Real da API da CGU (`eaud.cgu.gov.br`)

1. **Busca Paginada:** `GET https://eaud.cgu.gov.br/api/relatorios/pesquisa`
   ```python
   params = {
       "apenasAbertas": "false",
       "exibirColunaPendencias": "false",
       "apenasModificadasNosUltimos30Dias": "false",
       "colunaOrdenacao": "dataPublicacao",
       "direcaoOrdenacao": "DESC",
       "tamanhoPagina": 50,
       "offset": offset,                     # 0, 50, 100, 150...
       "dataPublicacaoInicio": date_start,   # DD/MM/YYYY
       "dataPublicacaoFim": date_end,        # DD/MM/YYYY
       "palavraChave": query_term,           # "" para baixar TODOS os relatórios
   }
   ```
2. **Download do Arquivo Oficial:** `GET https://eaud.cgu.gov.br/relatorios/download/{id}`

---

## 3. Árvore Completa de Diretórios a Criar

```text
cgu-audit-lakehouse/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── Makefile
├── README.md
├── src/
│   └── cgu_lakehouse/
│       ├── __init__.py
│       ├── config.py
│       ├── cli.py
│       ├── database/
│       │   ├── __init__.py
│       │   ├── schema.sql
│       │   └── db.py
│       ├── crawler/
│       │   ├── __init__.py
│       │   ├── partitioner.py
│       │   └── eaud_crawler.py
│       ├── parsers/
│       │   ├── __init__.py
│       │   ├── validators.py
│       │   ├── section_detector.py
│       │   ├── table_extractor.py
│       │   ├── ocr_engine.py
│       │   ├── sanity_auditor.py
│       │   ├── reverse_linker.py
│       │   ├── pdf_extractor.py
│       │   └── embeddings.py
│       └── api/
│           ├── __init__.py
│           ├── app.py
│           └── static/
│               └── index.html
└── tests/
    ├── __init__.py
    ├── test_validators_and_negation.py
    ├── test_section_and_toc.py
    ├── test_table_extractor.py
    ├── test_sanity_and_reverse_linker.py
    ├── test_pdf_pipeline_full.py
    ├── test_hybrid_search.py
    └── test_api_and_bracc_crosscheck.py
```

---

## 4. FASE 1: Schema do Banco SQLite (`src/cgu_lakehouse/database/schema.sql`)

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

-- 1. Controle de Janelas Temporais de Coleta (Suporta divisão recursiva)
CREATE TABLE IF NOT EXISTS ingestion_jobs (
    window_key TEXT PRIMARY KEY,
    date_start TEXT NOT NULL,
    date_end TEXT NOT NULL,
    total_discovered INTEGER DEFAULT 0,
    last_offset INTEGER DEFAULT 0,
    status TEXT DEFAULT 'PENDING',        -- 'PENDING', 'RUNNING', 'SPLIT', 'COMPLETED', 'FAILED'
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 2. Nível 1: Relatório Mestre (1 linha = 1 Relatório Inteiro + Auditoria de Qualidade)
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,               -- ID interno e-Aud (ex: 1774069)
    external_number TEXT,                 -- numRelatorioPesquisaExterna (ex: '1761640')
    file_id INTEGER,
    title TEXT NOT NULL,
    service_type TEXT,
    activity_group TEXT,
    action_line TEXT,
    audited_unit TEXT,
    locality TEXT,
    uf TEXT,
    published_date TEXT,                  -- ISO 'YYYY-MM-DD'
    published_year INTEGER,
    executive_summary TEXT,
    pdf_url TEXT NOT NULL,
    file_local_path TEXT,
    file_format TEXT DEFAULT 'PDF',       -- 'PDF', 'ZIP', 'DOCX', 'METADATA_ONLY'
    file_sha256 TEXT,
    file_size_bytes INTEGER DEFAULT 0,
    page_count INTEGER DEFAULT 0,
    table_count INTEGER DEFAULT 0,
    entity_count INTEGER DEFAULT 0,
    scanned_page_count INTEGER DEFAULT 0,
    ocr_applied INTEGER DEFAULT 0,
    self_healed INTEGER DEFAULT 0,        -- 1 se o Sanity Auditor acionou auto-recuperação
    cites_alice INTEGER DEFAULT 0,
    has_confirmed_irregularity INTEGER DEFAULT 0,
    max_damage_brl REAL DEFAULT 0.0,
    quality_score INTEGER DEFAULT 100,    -- 0 a 100 (calculado pelo sanity_auditor.py)
    quality_warnings_json TEXT DEFAULT '[]',
    status TEXT DEFAULT 'DISCOVERED',     -- 'DISCOVERED', 'DOWNLOADED', 'INDEXED', 'METADATA_INDEXED', 'QUARANTINE'
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    parsed_at DATETIME
);

CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status);
CREATE INDEX IF NOT EXISTS idx_reports_year ON reports(published_year);
CREATE INDEX IF NOT EXISTS idx_reports_uf ON reports(uf);
CREATE INDEX IF NOT EXISTS idx_reports_unit ON reports(audited_unit);

-- 3. Nível 2: Páginas Individuais (1 linha = 1 Página do PDF)
CREATE TABLE IF NOT EXISTS report_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    section_type TEXT NOT NULL,           -- 'CAPA', 'SUMARIO', 'INTRODUCAO', 'RESULTADOS_EXAMES', 'MANIFESTACAO', 'CONCLUSAO', 'ANEXOS'
    is_toc_page INTEGER DEFAULT 0,
    char_count INTEGER DEFAULT 0,
    image_count INTEGER DEFAULT 0,
    table_count INTEGER DEFAULT 0,
    mentions_table_in_text INTEGER DEFAULT 0, -- 1 se o texto cita 'Tabela X' ou 'Quadro X'
    is_scanned INTEGER DEFAULT 0,
    ocr_source TEXT DEFAULT 'NATIVE',     -- 'NATIVE', 'TESSERACT', 'GEMINI_VISION'
    page_text TEXT NOT NULL,
    UNIQUE(report_id, page_number)
);

CREATE INDEX IF NOT EXISTS idx_pages_report ON report_pages(report_id, page_number);

-- 4. Nível 3: Capítulos / Seções Contínuas (Sem quebra de página)
CREATE TABLE IF NOT EXISTS report_sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    section_order INTEGER NOT NULL,
    section_type TEXT NOT NULL,
    section_title TEXT,
    page_start INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    content_text TEXT NOT NULL,
    token_estimate INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sections_report ON report_sections(report_id, section_type);

-- 5. Nível 4: Tabelas Extraídas (Grade, Zebra, Multi-Página e Recuperadas de Imagem)
CREATE TABLE IF NOT EXISTS report_tables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    table_index INTEGER NOT NULL,
    extraction_strategy TEXT,             -- 'PYMUPDF_GRID', 'PDFPLUMBER_LINES', 'PDFPLUMBER_TEXT_ZEBRA', 'WHITESPACE_FALLBACK', 'GEMINI_VISION'
    unit_multiplier REAL DEFAULT 1.0,
    caption TEXT,
    row_count INTEGER DEFAULT 0,
    col_count INTEGER DEFAULT 0,
    headers_json TEXT NOT NULL,
    rows_json TEXT NOT NULL,
    max_monetary_brl REAL DEFAULT 0.0,
    sum_monetary_brl REAL DEFAULT 0.0,
    has_cnpj INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tables_report ON report_tables(report_id);

-- 6. Nível 5: Entidades Forenses Validadas (Com cnpj_root de 8 dígitos e Match Quádruplo)
CREATE TABLE IF NOT EXISTS report_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    section_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,            -- 'CNPJ', 'CNPJ_DIGITO_DIVERGENTE', 'CPF', 'CPF_LGPD', 'RAZAO_SOCIAL', 'CONTRATO', 'CONVENIO', 'PREGAO', 'UASG', 'PROCESSO_SEI'
    raw_value TEXT NOT NULL,
    normalized_value TEXT NOT NULL,       -- 14 dígitos para CNPJ ou valor limpo
    cnpj_root TEXT,                       -- 8 primeiros dígitos do CNPJ (captura filiais e erro de digitação do auditor)
    entity_name TEXT,
    canonical_name TEXT,                  -- Nome sem acentos e sem sufixos societários
    entity_role TEXT NOT NULL,            -- 'ALVO_ACHADO', 'CITADO_EM_DEFESA', 'CONTEXTO_GERAL', 'AFASTADO_NEGACAO'
    infraction_category TEXT NOT NULL,
    bracc_trail_group TEXT,
    is_negated INTEGER DEFAULT 0,
    monetary_amount_brl REAL DEFAULT 0.0,
    confidence_score REAL DEFAULT 1.0,
    context_snippet TEXT,
    source_origin TEXT DEFAULT 'PAGE_TEXT' -- 'SUMMARY', 'PAGE_TEXT', 'TABLE_CELL', 'REVERSE_BRACC_LINK', 'GEMINI_SELF_HEAL'
);

CREATE INDEX IF NOT EXISTS idx_entities_lookup ON report_entities(entity_type, normalized_value);
CREATE INDEX IF NOT EXISTS idx_entities_root ON report_entities(cnpj_root);
CREATE INDEX IF NOT EXISTS idx_entities_canonical ON report_entities(canonical_name);
CREATE INDEX IF NOT EXISTS idx_entities_report ON report_entities(report_id);

-- 7. Nível 6: Embeddings Vetoriais para Busca Semântica Híbrida
CREATE TABLE IF NOT EXISTS report_embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    section_id INTEGER REFERENCES report_sections(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    vector_dim INTEGER NOT NULL,
    vector_blob BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_embeddings_report ON report_embeddings(report_id);

-- 8. Índice Virtual FTS5 BM25
CREATE VIRTUAL TABLE IF NOT EXISTS fts_search USING fts5(
    report_id UNINDEXED,
    page_number UNINDEXED,
    source_type UNINDEXED,                -- 'SUMMARY', 'PAGE', 'TABLE'
    title,
    audited_unit,
    content,
    tokenize='unicode61 remove_diacritics 2'
);
```

---

## 5. FASE 2: Validadores, Raiz de CNPJ (8 Dígitos), Multiplicadores e 14 Tipologias (`validators.py`)

Em `src/cgu_lakehouse/parsers/validators.py`, além de todas as regras da versão anterior, implemente obrigatoriamente a **extração de Raiz de CNPJ (`extract_cnpj_with_root_fallback`)**:

```python
def extract_cnpj_info(raw_cnpj: str) -> tuple[str, str, str, float]:
    """
    Recebe um CNPJ capturado por Regex ('XX.XXX.XXX/YYYY-ZZ') e retorna:
    (entity_type, normalized_14_digits, cnpj_root_8_digits, confidence_score).
    Se o auditor da CGU cometeu erro de digitação nos 2 dígitos verificadores finais,
    NÃO descarta a empresa: classifica como 'CNPJ_DIGITO_DIVERGENTE' e preserva a raiz de 8 dígitos!
    """
    digits = "".join(ch for ch in raw_cnpj if ch.isdigit())
    if len(digits) != 14 or len(set(digits)) == 1:
        return ("INVALID", "", "", 0.0)
    cnpj_root = digits[:8]
    if is_valid_cnpj(digits):
        return ("CNPJ", digits, cnpj_root, 1.0)
    # Verifica se a filial (dígitos 8 a 12) faz sentido (ex: '0001' a '0099')
    branch = int(digits[8:12])
    if 1 <= branch <= 200:
        return ("CNPJ_DIGITO_DIVERGENTE", digits, cnpj_root, 0.75)
    return ("INVALID", "", "", 0.0)
```

---

## 6. FASE 3: O Auditor de Invariantes (`sanity_auditor.py`) e a Busca Reversa BR-ACC (`reverse_linker.py`)

### 6.1 O Auditor de Invariantes e Auto-Cura (`src/cgu_lakehouse/parsers/sanity_auditor.py`)

Todo relatório processado deve passar por `audit_and_self_heal_report(conn, report_id, pdf_path)`:

1. **Invariante 1 — Tabela Fantasma na Página (`PHANTOM_TABLE`):**
   * Verifica se `report_pages.page_text` contém `r"\b(?:Tabela|Quadro|Demonstrativo)\s+\d+"` (`mentions_table_in_text = 1`), mas `report_pages.table_count == 0`.
   * **Ação de Auto-Cura:** Executa um extrator de fallback baseado em alinhamento de múltiplos espaços/valores `R$` (`extract_whitespace_aligned_table(page_text)`) ou envia a imagem da página para o Gemini Flash Vision, salvando a tabela recuperada em `report_tables` com `extraction_strategy = 'WHITESPACE_FALLBACK'` ou `'GEMINI_VISION'` e marcando `reports.self_healed = 1`.
2. **Invariante 2 — Seção de Exames Muda (`SILENT_EXAM_SECTION`):**
   * Verifica se o relatório possui seção `RESULTADOS_EXAMES` (ou sumário executivo $> 300$ chars) mencionando valores em `R$` ou irregularidades, porém `entity_count == 0`.
   * **Ação de Auto-Cura:** Executa um extrator heurístico secundário de nomes próprios/contratos na seção de exames (e Gemini Flash se `GEMINI_API_KEY` presente) e registra aviso em `quality_warnings_json`.
3. **Invariante 3 — Cálculo do `quality_score` (0 a 100):**
   * Começa em `100`.
   * Se `file_format == 'METADATA_ONLY'` (PDF ausente na CGU, indexado pelo resumo da API): `quality_score = 70`.
   * Se tinha páginas escaneadas e recuperou via OCR: `quality_score = 90`.
   * Se tinha páginas escaneadas e OCR não pôde extrair texto: `quality_score = 50`.
   * Grava `quality_score` e `quality_warnings_json` na tabela `reports`.

### 6.2 Busca Reversa pelo Dicionário do BR-ACC (`src/cgu_lakehouse/parsers/reverse_linker.py`)

Implemente `run_reverse_entity_linking(conn, bracc_vendors: list[dict])`:

* Para cada fornecedor do BR-ACC (`{"cnpj": "...", "name": "..."}`):
  1. Calcula `canonical = canonicalize_company_name(name)` e `root = cnpj[:8]`.
  2. Se `canonical` tiver pelo menos 2 palavras significativas (e $\ge 8$ caracteres), executa uma consulta exata de frase no índice `fts_search` do SQLite:
     ```sql
     SELECT report_id, page_number, content
     FROM fts_search
     WHERE fts_search MATCH '"' || ? || '"'
     ```
  3. Para cada página encontrada onde aquela empresa ainda não estava registrada em `report_entities`, insere um registro em `report_entities` com:
     * `entity_type = 'CNPJ'`
     * `normalized_value = cnpj`
     * `cnpj_root = root`
     * `entity_name = name`
     * `canonical_name = canonical`
     * `source_origin = 'REVERSE_BRACC_LINK'`
     * E classifica o papel/infração usando `classify_context_forensic(snippet, section_type)`.
* **Resultado:** Garante **100% de captura** de qualquer fornecedor do BR-ACC citado nos relatórios da CGU, mesmo quando o auditor escreveu apenas o nome da empresa sem `LTDA` e sem imprimir o CNPJ!

---

## 7. FASE 4: Match Quádruplo no Endpoint `POST /api/v1/forensic/cross-check`

No arquivo `src/cgu_lakehouse/api/app.py`, a rota `POST /api/v1/forensic/cross-check` deve executar o cruzamento nas **4 camadas simultaneamente**:

1. **`MATCH_1_CNPJ_EXACT` (14 dígitos):** Encontra a empresa pelo CNPJ completo (`normalized_value`).
2. **`MATCH_2_CNPJ_ROOT_8` (8 primeiros dígitos):** Encontra a empresa pela raiz do CNPJ (`cnpj_root`), pegando automaticamente casos em que o BR-ACC tem a Matriz (`0001`) e a CGU auditou uma Filial (`0002`), ou quando o auditor da CGU errou o dígito verificador!
3. **`MATCH_3_CANONICAL_NAME` (Razão Social Canônica):** Encontra a empresa por `canonical_name` em `report_entities`.
4. **`MATCH_4_REVERSE_FTS_AND_CONTRACT` (Busca Reversa no FTS5 + Número do Contrato/Pregão):** Executa `run_reverse_entity_linking` sob demanda para os nomes enviados e cruza números de contratos/pregões.

---

## 8. Bateria de Testes Obrigatória (`tests/`)

A IA executora deve implementar e passar com `pytest -v` nos 7 módulos de teste:

1. `tests/test_validators_and_negation.py`:
   * Valida CNPJ Módulo 11, CNPJ com erro de digitação do auditor preservando `cnpj_root` (`CNPJ_DIGITO_DIVERGENTE`), CPF LGPD (`***.456.789-**`), `"R$ 30 milhões"` -> `30000000.0`, `"Irmandade da Santa Casa de Andradina"` (Title Case + Prefixo), SEI com espaço (`"23147 003319/2024-11"`), Pregão com ponto (`"90.019/2024"`) e detector de negação (*"Não foi constatado sobrepreço"* -> `is_negated = 1`).
2. `tests/test_section_and_toc.py`:
   * Garante que páginas de Sumário (`"2. RESULTADOS DOS EXAMES ..... 7"`) recebem `is_toc_page = 1` e `section_type = 'SUMARIO'`.
3. `tests/test_table_extractor.py`:
   * Valida extração de tabelas com grade, sem grade (zebra), multiplicador `"Valores em R$ mil"` e junção multi-página.
4. `tests/test_sanity_and_reverse_linker.py`:
   * Testa o **Auditor de Invariantes** recuperando uma tabela quando a página cita `"Tabela 1"` sem linhas de grade, e testa a **Busca Reversa BR-ACC** encontrando no `fts_search` um fornecedor citado no texto sem CNPJ e sem `LTDA`.
5. `tests/test_pdf_pipeline_full.py`:
   * Testa a decomposição completa de um PDF multi-página nas 8 tabelas do SQLite (`reports`, `report_pages`, `report_sections`, `report_tables`, `report_entities`, `report_embeddings`, `fts_search`).
6. `tests/test_hybrid_search.py`:
   * Valida busca BM25 + busca semântica vetorial `float32` + Reciprocal Rank Fusion (RRF).
7. `tests/test_api_and_bracc_crosscheck.py`:
   * Valida todas as rotas FastAPI, o Portal Web (`GET /`) e os **4 níveis de Match** (`CNPJ_EXACT`, `CNPJ_ROOT_8`, `CANONICAL_NAME`, `REVERSE_FTS_LINK`) em `POST /api/v1/forensic/cross-check`.
