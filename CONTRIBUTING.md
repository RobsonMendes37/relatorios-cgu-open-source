# Guia de Contribuição - CGU Audit Lakehouse

Agradecemos o interesse em contribuir com o projeto **CGU Audit Lakehouse**!

## 1. Ambiente de Desenvolvimento

Para configurar o ambiente de desenvolvimento local:

```bash
# 1. Clone o repositório
git clone <url-do-repositorio>
cd relatorios-cgu-open-source

# 2. Crie o ambiente virtual e instale as dependências
make install

# 3. Inicialize o banco de dados de desenvolvimento
make init-db
```

## 2. Executando os Testes

O projeto utiliza `pytest` para testes unitários e de integração:

```bash
make test
```

Certifique-se de que todos os testes passem com 100% de sucesso antes de enviar seu Pull Request.

## 3. Padrões de Código

- Código formatado e limpo (PEP 8).
- Tipagem estática em assinaturas de funções públicas (`typing`).
- Proibição estrita de alucinações em extrações de dados forenses: todo CNPJ e valor monetário deve ter validação matemática (Módulo 11) e ancoragem textual.
- Proibição de tons roxos/violetas na interface web (`index.html`), mantendo as cores forenses Slate, Blue, Emerald e Amber.

## 4. Execução via Docker

Para testar o ambiente em contêineres:

```bash
# Construir a imagem
make docker-build

# Subir a API e o Worker
make docker-up

# Visualizar logs
make docker-logs

# Parar serviços
make docker-down
```
