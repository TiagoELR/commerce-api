## Resumo

<!-- O que muda e por quê? -->

## Tipo de mudança

- [ ] `feat` nova funcionalidade
- [ ] `fix` correção de bug
- [ ] `docs` documentação
- [ ] `refactor` / `test` / `chore` / `ci` / `build`
- [ ] mudança de contrato em `/api/v1` (aditiva) ou `/api/v2` (quebra)
- [ ] migração de banco de dados

## Risco e rollback

<!-- Impacto, feature flag, compatibilidade, como reverter. -->

## Checklist

- [ ] Testes adicionados/atualizados e `make ci` passou localmente
- [ ] `make pre-commit` passou (lint, formatação, tipos e hooks gerais)
- [ ] Snapshot OpenAPI atualizado (`make openapi`), se o contrato mudou
- [ ] `CHANGELOG.md` atualizado em `[Unreleased]`, se visível ao usuário
- [ ] Documentação/ADR atualizados, se necessário
- [ ] Migração revisada com `alembic upgrade head && alembic check`, se aplicável
- [ ] Nenhum segredo, credencial ou dado real incluído
- [ ] Plano de rollback descrito acima

## Evidências

<!-- Logs, screenshots ou saída de testes relevantes (sem segredos). -->
