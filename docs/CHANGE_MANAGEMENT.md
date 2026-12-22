# Gestão de mudanças e releases

## Fluxo de mudança

1. **Issue/PR** descreve motivação, risco, plano de rollback e impacto de
   contrato/migração. `CODEOWNERS` solicita revisão de plataforma para
   `.github/workflows/`, `deploy/` e código sensível de auth/config.
2. **Branch protection em `main`** (ativa no repositório público):
   - required checks: `quality`, `supply-chain`, `sast`, `openapi` (PRs),
     `dast`, `manifests`, `container`;
   - force-push e deleção bloqueados e histórico linear exigido;
   - PR com ≥ 1 aprovação/CODEOWNERS recomendado (obrigatório quando houver
     mais de um mantenedor); commits assinados recomendados;
   - Dependabot alerts/security updates habilitados.
3. **CI** (`.github/workflows/ci.yml`) valida:
   - `pre-commit` (higiene de arquivos, lint, formatação e tipos);
   - lint (`ruff`), formatação, tipos (`mypy app scripts tests`), migrações
     (`alembic upgrade head` + `alembic check`), testes com cobertura ≥ 90%
     (matriz Python 3.12 e 3.13), snapshot OpenAPI atualizado e diff de quebra
     (`oasdiff`) em PRs;
   - regras Prometheus renderizadas atualizadas e validação dos manifests;
   - `pip-audit`, Trivy (fs/secret/misconfig), Bandit, Semgrep, actionlint e
     zizmor (workflows);
   - manifestos (`kustomize` + `kubeconform`), guardrails dos ConfigMaps
     renderizados (`scripts/validate_manifest_config.py`) e DAST (OWASP ZAP
     baseline com regras de warnings revisadas em `.zap/rules.tsv`);
   - E2E em container real (`scripts/e2e_smoke.py`): health/catálogo, cadastro
     admin, carrinho/checkout idempotente, webhook assinado do provider fake,
     reembolso total, rotação/reuso de refresh, `/metrics` e logout;
   - build da imagem, scan Trivy, provenance/SBOM attestations do BuildKit,
     SBOM CycloneDX, assinatura cosign keyless **por digest** e atestação do
     SBOM; em tags `v*`, job `release` valida tag x `pyproject.toml` x
     `CHANGELOG.md`, cria o GitHub Release e anexa o SBOM.
   - todas as Actions fixadas por commit SHA e atualizadas pelo Dependabot.
4. **Merge** em `main` (recomendado squash) gera imagem imutável com tag
   `sha-<short>` e atualiza `CHANGELOG.md` quando entregue.

## Promoção e deploy

- Use `.github/workflows/deploy.yml` (`workflow_dispatch` com `environment` e
  `image_tag` imutável):
  1. verifica assinatura cosign contra a identidade do workflow de CI;
  2. fixa a tag no overlay (`deploy/k8s/overlays/staging|production`);
  3. commita a promoção em `main`;
  4. aguarda Argo CD sincronizar/saudável (`commerce-staging`/`commerce-production`);
  5. em falha, faz `git revert` do commit de promoção.
- Environments do GitHub: `staging` e `production` restringem deploys à branch
  `main` e exigem aprovação manual (`TiagoELR`) via protected environment.
- Sem `ARGOCD_SERVER`/`ARGOCD_AUTH_TOKEN`, o workflow atualiza apenas o GitOps e
  o Argo CD reconcilia no próximo ciclo/watch.
- Argo CD aplica `PreSync` (Job de migração) antes do rollout e `PostSync`
  (stanza pgBackRest) quando aplicável; `syncWindows` do `AppProject` restringe
  deploys à janela diária e evita o horário de backup full.

## Migrações de banco

- Padrão **expand/contract**:
  1. release N: adiciona colunas/tabelas/índices compatíveis (nullable/default),
     código novo escreve/lê ambos se necessário;
  2. release N+1: remove uso do campo antigo;
  3. release N+2: remove schema antigo após backup validado.
- Nunca remova coluna/tabela no mesmo release que deixa de usá-la.
- Toda migração é autogerada/revisada em `migrations/versions/` e testada com
  `alembic upgrade head && alembic check` em banco limpo (CI).
- Rollout de deploy só acontece após Job de migração completo; falha dispara
  `CommerceApiMigrationFailed` (ver [`RUNBOOKS.md`](RUNBOOKS.md)).
- `downgrade` é último recurso: exige janela, backup verificado e restauração
  PITR se houver perda de dados.

## Rollback

1. **Aplicação**: `kubectl -n commerce rollout undo deployment/commerce-api`
   (rollback rápido) ou novo dispatch com a tag anterior (preferível, mantém
   GitOps como fonte de verdade).
2. **GitOps**: reverta o commit de promoção no overlay; o Argo CD reconcilia.
   O workflow de deploy também faz revert automático se o sync falhar.
3. **Configuração/Feature flag**: desative `FEATURE_FLAGS` ou reverta o
   ConfigMap; evite editar recursos manualmente no cluster.
4. **Banco**: restaure PITR em instância nova e aponte `DATABASE_URL`; nunca
   sobrescreva o banco atual ([`BACKUP.md`](BACKUP.md)).
5. Após rollback, registre em `CHANGELOG.md`/incidente e valide:
   `/health/ready`, smoke k6 (`make load-smoke`), checkout e webhooks.

## Feature flags

- `FEATURE_FLAGS` aceita JSON `{"nome": true|false}` lido por
  `app/core/features.py:is_feature_enabled`. Flags são por ambiente (ConfigMap
  do overlay) e permitem lançar código desligado, ativar gradualmente e
  desligar em incidente sem novo build.
- Toda flag temporária deve ter dono e prazo de remoção; remova código morto
  após a adoção completa.

## Calendário e verificação

| Atividade | Frequência | Onde |
|---|---|---|
| Restore drill físico pgBackRest automatizado | Semanal (domingo 04:00 UTC) | `.github/workflows/restore-drill.yml` (`scripts/ci_pgbackrest_drill.sh`) |
| Load smoke com thresholds SLO | Semanal (segunda 05:00 UTC) | `.github/workflows/load-smoke.yml` |
| Backup/restore local completo | Sob demanda/trimestral | `make restore-drill` |
| Revisão de SLO e alertas | Trimestral | [`SLO.md`](SLO.md) |
| Dependabot | Semanal | GitHub |
