# CGU Audit Lakehouse Forense (v5.0 — Padrão Big Tech / Palantir & Open-Source Flagship)

Plataforma forense open-source de alta performance para ingestão contínua, transcrição em **Markdown Forense Estruturado pronto para leitura**, decomposição analítica em **6 níveis no SQLite WAL + FTS5 BM25 (`< 3ms`)** e resolução de entidades (`CNPJ` ↔ `Razão Social` + 14 Macro-Tipologias de Fraude) sobre o acervo histórico de **17.659+ relatórios oficiais da Controladoria-Geral da União (CGU)**, integrada à malha investigativa do **BR-ACC Audit**.

---

## 1. Arquitetura em 4 Camadas de Segurança (v5.0)

1. **Camada 1 — Extração Espacial Determinística & Transcrição Markdown (~94% dos casos):**
   * Coleta particionada via API oficial do e-Aud (`eaud.cgu.gov.br`), contornando o limite de 10.000 itens com particionamento recursivo de janelas temporais (`1990–2026`).
   * **Extração Espacial de Tabelas (`clip=cell_bbox`):** Combina `page.find_tables(strategy="lines_strict")` com recorte espacial `page.get_text("text", clip=c)`, preservando 100% da pontuação de CNPJs, datas e valores monetários e renderizando cada tabela em **GitHub-Flavored Markdown (GFM)**.
   * **Transcrição Markdown Forense (`markdown_transcriber.py`):** Remove cabeçalhos/rodapés repetitivos, desifeniza quebras de linha, reconstrói parágrafos e incorpora tabelas GFM *in-place* em `report_sections.clean_markdown` e `reports.full_markdown`.
   * **Entity Resolution Palantir-Style (`entity_resolver.py`):** Vincula `CNPJ` ↔ `Razão Social` por coocorrência na mesma linha de tabela (`TABLE_CELL`) ou janela de prosa ($\pm 180$ chars) e propaga o dicionário canônico por todo o relatório.
2. **Camada 2 — Tolerância Forense (Matriz/Filial + Erro do Auditor):**
   * Extração de **Raiz CNPJ (8 dígitos)**: vincula matrizes (`0001`) a filiais (`0002`).
   * Tolerância a erros de digitação nos dígitos verificadores (`CNPJ_DIGITO_DIVERGENTE`).
   * Captura de CPF mascarado sob a LGPD (`***.123.456-**`) e instrumentos contratuais (SEI, Pregões, Contratos, Convênios).
3. **Camada 3 — Auditor de Invariantes & Auto-Cura (Self-Healing ~5% difíceis):**
   * `sanity_auditor.py`: monitora falhas silenciosas (`PHANTOM_TABLE`, `SILENT_EXAM_SECTION`) diferenciando legendas reais de tabela de referências cruzadas em prosa.
   * Recuperação de tabelas zebra/alinhadas a espaço (`WHITESPACE_FALLBACK`) e OCR multimodal (`Tesseract` + `Gemini 2.5 Flash Vision`).
   * Atribuição de `quality_score` (0 a 100) e alertas detalhados (`quality_warnings_json`).
4. **Camada 4 — Busca Reversa BR-ACC Audit & Quarentena Auditável (100% Fechado):**
   * `reverse_linker.py`: varre o índice BM25 `fts_search` buscando nomes de fornecedores do BR-ACC Audit citados no texto sem CNPJ.
   * Quádruplo match no cruzamento: **1. CNPJ Exato (14D)**, **2. Raiz do CNPJ (8D)**, **3. Razão Social Canônica**, **4. Busca Reversa FTS5 + Contratos**.

---

## 2. Decomposição em 6 Níveis + Views Analíticas no SQLite (`cgu_lakehouse.db`)

O banco SQLite configurado em modo WAL (`journal_mode = WAL`) armazena os dados em 8 tabelas e 3 Views Analíticas prontas para consumo imediato:

* `reports`: Metadados do relatório mestre, `quality_score`, indicadores de autocura e `full_markdown` (relatório integral formatado para leitura).
* `report_pages`: 1 linha por página do PDF com contagem de caracteres, tabelas, imagens e detecção imune a falsos positivos de sumário.
* `report_sections`: Capítulos contínuos (`CAPA`, `SUMARIO`, `INTRODUCAO`, `RESULTADOS_EXAMES`, `MANIFESTACAO`, `CONCLUSAO`, `ANEXOS`) com `clean_markdown`.
* `report_tables`: Tabelas extraídas via recorte espacial (`clip=cell_bbox`), multiplicadores monetários e `markdown_table` (GFM).
* `report_entities`: Entidades forenses resolvidas (`CNPJ` vinculado a `entity_name`/`canonical_name`, `cnpj_root` 8D, papel processual e mapeamento das 14 Macro-Tipologias para as 90 Trilhas de Auditoria do BR-ACC Audit).
* `report_embeddings`: Embeddings vetoriais dense `float32` para busca semântica.
* `fts_search`: Tabela virtual FTS5 (`unicode61 remove_diacritics 2`) indexando páginas e tabelas em `< 3ms`.
* `v_company_findings` | `v_fraud_typologies_summary` | `v_reports_catalog`: Views SQL analíticas prontas para consulta direta.

---

## 3. Instalação, Execução e Testes (51 Testes)

```bash
# 1. Criar ambiente virtual e instalar dependências
make install

# 2. Rodar a bateria de 51 testes automatizados (Lakehouse + LLM Grounding)
PYTHONPATH="src" .venv/bin/pytest tests/ -v

# 3. Processar PDFs locais e auditar Grounding (0% Alucinação)
.venv/bin/python3 -m cgu_lakehouse.cli process-all
.venv/bin/python3 scripts/verify_grounding_benchmark.py

# 4. Exportar corpus de relatórios em Markdown (.md) e tabelas analíticas (.jsonl)
.venv/bin/python3 -m cgu_lakehouse.cli export

# 5. Iniciar o servidor FastAPI & Portal Web Forense
make run
```

---

## 3.1. Protocolo Científico de Machine Learning & Cofre Cego 2026 (TCC-2)

Scripts de treinamento estritamente temporal (*out-of-time, entity-disjoint, No-CEIS*):

```bash
# Treino 2022-2024 e Validação 2025 (gera br-acc/api/data/hybrid_ml_model_2022_2024.json):
PYTHONPATH="src:../br-acc/api/src" .venv/bin/python scripts/train_bracc_hybrid_ml_tcc.py

# Abertura e Avaliação Inviolável do Cofre Cego 2026 (verifica hash SHA-256):
PYTHONPATH="src:../br-acc/api/src" .venv/bin/python scripts/evaluate_blind_vault_2026_tcc.py
```

---

## 4. Endpoints da API REST

* `GET /`: Portal Forense Web (Interface Slate & Blue, 100% Purple-Ban).
* `GET /api/v1/stats`: Métricas e contadores globais do Lakehouse.
* `GET /api/v1/reports`: Listagem paginada com filtros por UF, ano, busca textual e status.
* `GET /api/v1/reports/{id}`: Detalhamento completo com páginas, seções, tabelas e entidades resolvidas.
* `GET /api/v1/reports/{id}/markdown`: Transcrição integral do relatório em Markdown Forense estruturado com tabelas GFM.
* `GET /api/v1/companies`: Ranking consolidado de empresas investigadas, CNPJs, raízes societárias e tipologias de fraude (`v_company_findings`).
* `POST /api/v1/search/hybrid`: Busca híbrida BM25 + Vetorial via Reciprocal Rank Fusion (RRF).
* `POST /api/v1/forensic/cross-check`: Cruzamento quádruplo simultâneo contra o acervo BR-ACC Audit.

---

## 5. Execução em Contêiner Docker & Worker Contínuo

O projeto conta com imagem Docker otimizada com suporte nativo a OCR em português (`tesseract-ocr`, `tesseract-ocr-por`) e orquestração via Docker Compose:

```bash
# Construir a imagem Docker
make docker-build

# Subir a API REST e o Worker de Ingestão em background
make docker-up

# Visualizar logs em tempo real
make docker-logs

# Parar os serviços
make docker-down
```

### Executando o Worker de Ingestão em Segundo Plano (CLI)

Para processar a fila histórica da CGU localmente em lotes controlados:

```bash
# Executar worker para processar lote contínuo
make worker

# Ou com parâmetros personalizados via CLI
.venv/bin/python3 -m cgu_lakehouse.cli worker --batch-size 20 --max-reports 100
```
