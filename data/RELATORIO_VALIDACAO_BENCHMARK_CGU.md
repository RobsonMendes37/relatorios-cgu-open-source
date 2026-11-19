# 🛡️ Relatório de Validação Forense & Grounding — CGU Audit Lakehouse (v5.0)

> **Protocolo:** Validação Cruzada Documento Original (PDF) vs. Scraper/Parser Espacial & Transcritor Markdown
> **Acervo Catalogado:** `17,659` relatórios oficiais do e-Aud CGU | **Lote Auditado:** `55` relatórios reais completos (`1,562` páginas)

---

## 1. Comparativo de Evolução do Scraper (v4.0 Antes vs. v5.0 Depois)

| Métrica de Qualidade & Fidedignidade | v4.0 (Antes da Calibração) | v5.0 (Padrão Big Tech Atual) | Status |
| :--- | :--- | :--- | :--- |
| **Grounding Factual de CNPJs (Zero Alucinação)** | 100.0% (`101/101`) | **100.0% (`101/101`)** | ✅ **0% Alucinação** |
| **Tabelas Extraídas com CNPJs Íntegros (`has_cnpj=1`)** | `0` tabelas (corrompidos pelo `tab.extract()`) | **`7` tabelas** (via recorte espacial `clip=cell_bbox`) | ✅ **100% Corrigido** |
| **CNPJs Vinculados à Razão Social (`entity_name`)** | `0 / 106` (0.0%) | **`93 / 101` (92.1%)** (`34` via células de tabela) | ✅ **Entity Resolution Ativo** |
| **Razões Sociais Vinculadas a `cnpj_root` (8 dígitos)** | `0 / 378` (0.0%) | **`116 / 309` (37.5%)** | ✅ **Propagação Intra-Relatório** |
| **Relatórios Transcritos em Markdown Limpo (`full_markdown`)** | `0 / 55` (0.0%) | **`55 / 55` (100.0%)** (`702/702` seções com tabelas GFM) | ✅ **Pronto para Leitura/RAG** |
| **Quality Score Médio / Mínimo do Lote** | `94.3%` (Mín: `47%` no `#1977515`) | **`97.4%` (Mín: `50%`)** | ✅ **Alta Fidelidade** |

---

## 2. Empresas Resolvidas (`CNPJ` ↔ `Razão Social`) e Tipologias de Fraude Identificadas

| CNPJ (14D) | Raiz (8D) | Razão Social / Fornecedor Resolvido | Relatórios | Achados (`ALVO`) | Tipologias de Fraude Detectadas | Trilha BR-ACC | Maior Valor (R$) |
| :--- | :--- | :--- | :---: | :---: | :--- | :--- | ---: |
| `35477448000185` | `35477448` | **Vaz Contabilidade Ltda** | 1 | 1 | `OUTRAS_IRREGULARIDADES,IRREGULARIDADE_FISCAL_TRABALHISTA` | `TRILHA_GERAL_IRREGULARIDADES,TRILHA_HABILITACAO_FISCAL` | R$ 962,000.00 |
| `32374111000154` | `32374111` | **Lima & Perim Confecções Ltda** | 1 | 1 | `OUTRAS_IRREGULARIDADES,IRREGULARIDADE_FISCAL_TRABALHISTA` | `TRILHA_GERAL_IRREGULARIDADES,TRILHA_HABILITACAO_FISCAL` | - |
| `54559711000120` | `54559711` | **Confecções Ki Mimo Ltda ME** | 1 | 1 | `OUTRAS_IRREGULARIDADES,IRREGULARIDADE_FISCAL_TRABALHISTA` | `TRILHA_GERAL_IRREGULARIDADES,TRILHA_HABILITACAO_FISCAL` | - |
| `37243599000102` | `37243599` | **Construtora Porto SA** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 48,207,837.19 |
| `41686691000106` | `41686691` | **HMC Assessoria e Consultoria Ltda** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 25,188,933.60 |
| `37993488000105` | `37993488` | **Inovar Construções e Serviços Ltda** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 8,356,957.52 |
| `38245956000126` | `38245956` | **Premofort Galpões Pré-Moldados** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 5,774,022.80 |
| `30575864000283` | `30575864` | **Premobras – Pré-Moldados** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 5,600,000.00 |
| `31772684000335` | `31772684` | **Nascimento Pré-moldados Ltda** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 5,453,033.97 |
| `13671776000185` | `13671776` | **Vênus Transportes e Locações Eireli ME** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 4,794,556.80 |
| `20939276000147` | `20939276` | **Vênus Transportes e Locações Eireli ME** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 4,794,556.80 |
| `13889089000130` | `13889089` | **Cassol Pré-fabricados Ltda** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 2,350,000.00 |
| `33641663000144` | `33641663` | **Fundação Getúlio Vargas** | 2 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 1,568,084.17 |
| `60990751000124` | `60990751` | **Fundação São Paulo** | 2 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 1,282,356.00 |
| `76659820000313` | `76659820` | **Instituto Nordeste** | 2 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 1,000,000.00 |
| `12682502000129` | `12682502` | **Vaz Cont. Contabilidade Ltda** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 410,000.00 |
| `39227837000103` | `39227837` | **Vaz Cont. Contabilidade** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 360,000.00 |
| `51957286000139` | `51957286` | **G.L.F.S** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 36,300.00 |
| `09863853000121` | `09863853` | **Soservi** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 32,298.24 |
| `07272825000457` | `07272825` | **Tecno Industria (Ibyte)** | 1 | 0 | `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | R$ 23,994.00 |

---

## 3. Distribuição das 14 Macro-Tipologias de Fraude → 86 Trilhas BR-ACC

| Macro-Tipologia Forense (CGU) | Grupo de Trilha Equivalente (BR-ACC) | Ocorrências | Alvos Confirmados | Soma Monetária Associada (R$) |
| :--- | :--- | :---: | :---: | ---: |
| `OUTRAS_IRREGULARIDADES` | `TRILHA_GERAL_IRREGULARIDADES` | 917 | 0 | R$ 1,076,323,337.50 |
| `IRREGULARIDADE_FISCAL_TRABALHISTA` | `TRILHA_HABILITACAO_FISCAL` | 9 | 8 | R$ 10,274,543.41 |
| `SUPERFATURAMENTO_SOBREPRECO` | `TRILHA_SOBREPRECO_SUPERFATURAMENTO` | 8 | 7 | - |
| `ALICE_IRREGULARIDADE` | `TRILHA_ALICE_COMPRASNET` | 6 | 6 | - |
| `FRAP_FRAUDE_PROPOSTAS` | `TRILHA_FRAUDE_LICITATORIA` | 2 | 2 | - |
| `DIRECIONAMENTO_LICITACAO` | `TRILHA_DIRECIONAMENTO_RESTRICAO` | 1 | 1 | - |
