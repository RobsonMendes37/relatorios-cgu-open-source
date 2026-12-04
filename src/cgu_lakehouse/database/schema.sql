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

-- 2. Nível 1: Relatório Mestre (1 linha = 1 Relatório Inteiro + Auditoria de Qualidade + Markdown Integral)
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
    full_markdown TEXT,                   -- Relatório integral transcrito em Markdown Forense pronto para leitura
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
    mentions_table_in_text INTEGER DEFAULT 0, -- 1 se o texto possui legenda 'Tabela X - ...' ou 'Quadro X - ...'
    is_scanned INTEGER DEFAULT 0,
    ocr_source TEXT DEFAULT 'NATIVE',     -- 'NATIVE', 'TESSERACT', 'GEMINI_VISION'
    page_text TEXT NOT NULL,
    UNIQUE(report_id, page_number)
);

CREATE INDEX IF NOT EXISTS idx_pages_report ON report_pages(report_id, page_number);

-- 4. Nível 3: Capítulos / Seções Contínuas (Sem quebra de página + Markdown Limpo)
CREATE TABLE IF NOT EXISTS report_sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    section_order INTEGER NOT NULL,
    section_type TEXT NOT NULL,
    section_title TEXT,
    page_start INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    content_text TEXT NOT NULL,
    clean_markdown TEXT,                  -- Seção formatada em Markdown Forense com tabelas GFM in-place
    token_estimate INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sections_report ON report_sections(report_id, section_type);

-- 5. Nível 4: Tabelas Extraídas (Grade Espacial clip=bbox, Zebra, Multi-Página e Recuperadas de Imagem)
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
    markdown_table TEXT,                  -- Tabela renderizada em GitHub-Flavored Markdown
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
CREATE INDEX IF NOT EXISTS idx_entities_normalized ON report_entities(normalized_value);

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

-- 9. Views Analíticas Open-Source Flagship
CREATE VIEW IF NOT EXISTS v_company_findings AS
SELECT
    COALESCE(e.cnpj_root, e.canonical_name) AS company_key,
    MAX(CASE WHEN e.entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE') THEN e.normalized_value END) AS cnpj,
    e.cnpj_root,
    MAX(e.entity_name) AS entity_name,
    MAX(e.canonical_name) AS canonical_name,
    COUNT(DISTINCT e.report_id) AS reports_count,
    SUM(CASE WHEN e.entity_role = 'ALVO_ACHADO' AND e.is_negated = 0 THEN 1 ELSE 0 END) AS findings_count,
    GROUP_CONCAT(DISTINCT e.infraction_category) AS fraud_typologies,
    GROUP_CONCAT(DISTINCT e.bracc_trail_group) AS bracc_trails,
    GROUP_CONCAT(DISTINCT r.audited_unit) AS audited_units,
    GROUP_CONCAT(DISTINCT r.uf) AS ufs,
    ROUND(MAX(e.monetary_amount_brl), 2) AS max_monetary_brl
FROM report_entities e
JOIN reports r ON r.id = e.report_id
WHERE e.entity_type IN ('CNPJ', 'CNPJ_DIGITO_DIVERGENTE', 'RAZAO_SOCIAL')
GROUP BY COALESCE(e.cnpj_root, e.canonical_name);

CREATE VIEW IF NOT EXISTS v_fraud_typologies_summary AS
SELECT
    e.infraction_category,
    e.bracc_trail_group,
    r.published_year,
    r.uf,
    COUNT(DISTINCT e.report_id) AS reports_count,
    COUNT(*) AS occurrences_count,
    SUM(CASE WHEN e.entity_role = 'ALVO_ACHADO' AND e.is_negated = 0 THEN 1 ELSE 0 END) AS confirmed_targets_count,
    ROUND(SUM(e.monetary_amount_brl), 2) AS sum_monetary_brl
FROM report_entities e
JOIN reports r ON r.id = e.report_id
GROUP BY e.infraction_category, e.bracc_trail_group, r.published_year, r.uf;

CREATE VIEW IF NOT EXISTS v_reports_catalog AS
SELECT
    id,
    external_number,
    title,
    service_type,
    activity_group,
    audited_unit,
    locality,
    uf,
    published_date,
    published_year,
    page_count,
    table_count,
    entity_count,
    cites_alice,
    has_confirmed_irregularity,
    max_damage_brl,
    quality_score,
    self_healed,
    status
FROM reports;

-- 10. Tabelas Imutaveis LLM v2 (Extracao Integral + Julgamento Forense com Quote Grounding)
CREATE TABLE IF NOT EXISTS report_llm_extractions (
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    prompt_version TEXT NOT NULL,
    model_id TEXT,
    key_alias TEXT,
    has_confirmed_irregularity INTEGER DEFAULT 0,
    report_severity TEXT DEFAULT 'NENHUMA',
    executive_summary_forensic TEXT,
    findings_json TEXT DEFAULT '[]',
    entities_json TEXT DEFAULT '[]',
    recommendations_json TEXT DEFAULT '[]',
    raw_json TEXT,
    latency_ms INTEGER DEFAULT 0,
    status TEXT DEFAULT 'OK',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (report_id, prompt_version)
);

CREATE TABLE IF NOT EXISTS entity_llm_judgments (
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    cnpj TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    entity_name TEXT,
    triage_model_id TEXT,
    judge_model_id TEXT,
    entity_role_llm TEXT NOT NULL,
    typologies_json TEXT DEFAULT '[]',
    cgu_status TEXT DEFAULT 'INCONCLUSIVA',
    damage_brl REAL DEFAULT 0.0,
    literal_quote TEXT,
    quote_verified INTEGER DEFAULT 0,
    confidence REAL DEFAULT 0.0,
    judge_reviewed INTEGER DEFAULT 0,
    judge_overrode INTEGER DEFAULT 0,
    judge_rationale TEXT,
    bracc_aligned_trails_json TEXT DEFAULT '[]',
    raw_json TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (report_id, cnpj, prompt_version)
);

CREATE INDEX IF NOT EXISTS idx_llm_judg_cnpj ON entity_llm_judgments(cnpj);
CREATE INDEX IF NOT EXISTS idx_llm_judg_role ON entity_llm_judgments(entity_role_llm, cgu_status);
CREATE INDEX IF NOT EXISTS idx_llm_judg_cnpj_root ON entity_llm_judgments(substr(cnpj, 1, 8));

CREATE VIEW IF NOT EXISTS v_llm_confirmed_targets AS
SELECT
    j.report_id,
    j.cnpj,
    j.entity_name,
    j.prompt_version,
    j.entity_role_llm,
    j.typologies_json,
    j.bracc_aligned_trails_json,
    j.cgu_status,
    j.damage_brl,
    j.literal_quote,
    j.quote_verified,
    j.confidence,
    j.judge_reviewed,
    j.judge_overrode,
    r.title,
    r.service_type,
    r.audited_unit,
    r.uf,
    r.published_date,
    r.published_year
FROM entity_llm_judgments j
JOIN reports r ON r.id = j.report_id
WHERE j.entity_role_llm IN ('ALVO_IRREGULARIDADE_CONFIRMADA', 'PARTICIPANTE_CONLUIO_COTACAO')
  AND j.cgu_status = 'CONFIRMADA';

-- 11. Classificacao Deterministica v5.3 (Sem IA, imutavel ao lado de report_entities v5.2 para ablacao)
CREATE TABLE IF NOT EXISTS entity_deterministic_v53 (
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    cnpj TEXT NOT NULL,
    cnpj_root TEXT,
    v52_entity_name TEXT,
    v53_entity_name TEXT,
    v52_role TEXT NOT NULL,
    v53_role TEXT NOT NULL,
    v53_infraction_category TEXT NOT NULL DEFAULT 'OUTRAS_IRREGULARIDADES',
    v53_bracc_trail_group TEXT DEFAULT 'TRILHA_GERAL_IRREGULARIDADES',
    v53_damage_brl REAL DEFAULT 0.0,
    v53_evidence_page INTEGER,
    v53_evidence_snippet TEXT,
    v53_coref_promoted INTEGER DEFAULT 0,
    v53_name_repaired INTEGER DEFAULT 0,
    v53_rule_trace_json TEXT DEFAULT '[]',
    classifier_version TEXT NOT NULL DEFAULT 'v5.3',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (report_id, cnpj)
);

CREATE INDEX IF NOT EXISTS idx_det_v53_cnpj ON entity_deterministic_v53(cnpj);
CREATE INDEX IF NOT EXISTS idx_det_v53_role ON entity_deterministic_v53(v53_role);
CREATE INDEX IF NOT EXISTS idx_det_v53_cnpj_root ON entity_deterministic_v53(cnpj_root);

CREATE VIEW IF NOT EXISTS v_deterministic_v53_targets AS
SELECT
    v.report_id,
    v.cnpj,
    v.cnpj_root,
    v.v53_entity_name,
    v.v52_role,
    v.v53_role,
    v.v53_infraction_category,
    v.v53_bracc_trail_group,
    v.v53_damage_brl,
    v.v53_evidence_page,
    v.v53_evidence_snippet,
    v.v53_coref_promoted,
    v.v53_name_repaired,
    r.title,
    r.service_type,
    r.audited_unit,
    r.uf,
    r.published_date,
    r.published_year
FROM entity_deterministic_v53 v
JOIN reports r ON r.id = v.report_id
WHERE v.v53_role = 'ALVO_ACHADO';
