# Contribuindo

Obrigado pelo interesse em contribuir com a **Commerce API**. Este documento
descreve o fluxo local, os padrões do projeto e o que o CI espera de um PR.

Ao participar, você concorda com o
[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md). Para vulnerabilidades, siga a
[`SECURITY.md`](SECURITY.md) — não abra issue pública.

## Pré-requisitos

- Python 3.12+ (o CI roda a suíte completa em 3.12 e 3.13)
- [uv](https://docs.astral.sh/uv/) 0.14+
- Docker + Docker Compose (PostgreSQL/Redis locais)
- `kustomize` e `kubeconform` para validar manifestos (`make k8s-validate`)

## Setup local

```bash
git clone https://github.com/TiagoELR/commerce-api.git
cd commerce-api
cp .env.example .env
# gere um SECRET_KEY real para o ambiente local
python3 -c "import secrets; print(secrets.token_urlsafe(48))"

uv sync --frozen --extra dev
docker compose up -d postgres redis
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

Crie um administrador quando precisar dos endpoints admin:

```bash
uv run python -m app.cli create-admin --email admin@example.com
```

## Antes de abrir um PR

Instale os hooks e rode a paridade local do CI:

```bash
make pre-commit   # instala/executa pre-commit em todos os arquivos
make ci           # lint + tipos + testes/cobertura + OpenAPI + regras + manifests
```

`make ci` exige PostgreSQL de teste (`commerce_test` em `localhost:5432`, criado
pelo `docker/postgres/init.sql`), `kustomize` no `PATH` e `SECRET_KEY` definido.
Se algum pré-requisito não estiver disponível, rode os alvos individualmente:

| Alvo | Verificação |
|---|---|
| `make lint` | `ruff check` + `ruff format --check` |
| `make type` | `mypy app scripts tests` |
| `make cov` | testes com cobertura (gate de 90%) |
| `make openapi-check` | snapshot `docs/openapi.json` atualizado |
| `make rules-check` | regras Prometheus renderizadas atualizadas |
| `make k8s-config-check` | ConfigMaps dos overlays válidos para o startup |
| `make k8s-validate` | kustomize + kubeconform |

## Padrões de código

- Siga o estilo existente; `ruff` cuida de lint e formatação (linha de 100
  caracteres, aspas duplas).
- Tipagem estática em `app/`, `scripts/` e `tests/` com `mypy`; evite `Any` e
  `# type: ignore` sem justificativa.
- Assincronia de ponta a ponta: SQLAlchemy async, `httpx.AsyncClient` e sem
  chamadas bloqueantes no event loop.
- Erros da API usam `application/problem+json` e códigos estáveis do
  [`docs/ERRORS.md`](docs/ERRORS.md). Mudanças de contrato exigem atualização do
  snapshot OpenAPI e, se forem quebra, `/api/v2`.
- Regras de negócio ficam em `app/services/`, acesso a dados em
  `app/repositories/` e contratos em `app/schemas/`.
- Toda operação que altera estado e dispara efeito assíncrono usa o outbox
  transacional; não publique eventos fora da transação.
- Segredos e dados pessoais nunca aparecem em logs; use os helpers de redação.

## Testes

```bash
make test   # suíte completa
make cov    # com cobertura e gate
```

- Adicione teste de regressão para cada correção e teste de contrato para cada
  endpoint/evento novo.
- Use `tests/test_properties.py` (Hypothesis) para invariantes numéricas e de
  validação (arredondamento de estoque/cupons, reembolsos, bounds de schemas).
- Testes de integração usam PostgreSQL real; não substitua por SQLite.
- Para concorrência/idempotência, cubra corrida com transações concorrentes
  quando o comportamento depender de lock/constraint.
- Testes de carga ficam em `load/` e não substituem testes automatizados.

## Migrações

- Gere com `make revision m="descrição"` e revise o SQL gerado.
- Siga expand/contract: adicione schema compatível antes de remover o antigo.
- Rode `uv run alembic upgrade head && uv run alembic check` em banco limpo.
- Nunca edite uma migração já aplicada em `main`; crie uma nova.

## Commits e PRs

- Use [Conventional Commits](https://www.conventionalcommits.org/):
  `feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`, `ci:`, `build:`.
- Mantenha o histórico linear (rebase/squash); um PR = uma mudança coerente.
- Descreva motivação, risco, impacto de contrato/migração e plano de rollback.
- Atualize `CHANGELOG.md` em `[Unreleased]` para mudanças visíveis.
- Atualize a documentação afetada (`README`, `docs/`, ADR quando for decisão
  arquitetural) e o snapshot OpenAPI.
- Não inclua segredos, credenciais, `.env`, kubeconfigs ou dados reais.
- O PR precisa passar em todos os checks obrigatórios e na revisão do
  `CODEOWNERS`.

## Licença

Ao contribuir, você concorda que sua contribuição é licenciada sob a
[Apache License 2.0](LICENSE), sem termos adicionais.
