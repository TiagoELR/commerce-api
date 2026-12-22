# Entrega, admissão e rollback

## Branch protection (`main`)

Configurada no GitHub (Settings → Branches → `main`) para o repositório
público `TiagoELR/commerce-api`:

- Required checks (branch atualizada): `quality`, `supply-chain`, `manifests`,
  `container`, `sast`, `openapi`, `dast` (ver `.github/workflows/ci.yml`). O
  job `quality` valida também `scripts/validate_manifest_config.py` contra os
  guardrails do `Settings`, e os checkouts dos workflows usam
  `persist-credentials: false` (exceto o de deploy, que precisa empurrar o
  commit de promoção).
- Force-push e deleção bloqueados; histórico linear exigido (squash/rebase).
- Fluxo recomendado: toda mudança por PR com revisão de `CODEOWNERS`. O
  required pull request review não está habilitado enquanto o repositório tem
  um único mantenedor (evita travar merges); habilite ≥ 1 aprovação e
  `enforce_admins` ao adicionar colaboradores.
- Assinatura de commits recomendada e Dependabot alerts/security updates
  habilitados.
- Environments `staging` e `production` restringem deploys à branch `main` via
  deployment branch policy e exigem aprovação manual de `TiagoELR`
  (`required_reviewers`).
- O scan Trivy de filesystem (`.github/workflows/ci.yml`) bloqueia achados
  `HIGH`/`CRITICAL`; exceções aceitas ficam versionadas e justificadas por
  arquivo/check em `.trivyignore.yaml` (RBAC de backup/observabilidade,
  manifests upstream do ingress-nginx, patches parciais do kustomize e
  componentes locais de desenvolvimento).

## Promoção de imagem

1. O CI constrói, escaneia (Trivy), gera o SBOM CycloneDX e publica a imagem
   com `provenance` e `sbom` attestations do BuildKit; em `main` e tags `v*`,
   assina o **digest** (`ghcr.io/...@sha256:...`) com cosign keyless e anexa
   uma atestação cosign do SBOM ao mesmo digest.
2. Tags `v*` que correspondam a `project.version` no `pyproject.toml` e tenham
   seção no `CHANGELOG.md` criam automaticamente um GitHub Release com as notas
   da versão e o `sbom.cdx.json` anexado (job `release` do CI).
3. `workflow_dispatch` em `.github/workflows/deploy.yml` recebe `environment`
   (`staging`/`production`) e `image_tag` imutável (`sha-...` ou `vX.Y.Z`),
   resolve a tag para o digest no registry, verifica assinatura **e** atestação
   SBOM cosign contra a identidade do workflow de CI, fixa
   `newName` + `digest` no overlay Kustomize (nunca só a tag), commita na
   branch default do repositório (`github.event.repository.default_branch`) e
   aguarda o Argo CD sincronizar (`commerce-staging`/`commerce-production`) com
   `--server`, `--auth-token` e `--grpc-web`.
4. Em falha de sync/saúde, o workflow faz `git revert` do commit de promoção e
   empurra o revert para a branch default.
5. Os Environments `staging` e `production` restringem deploys à branch `main`
   e exigem aprovação manual de `TiagoELR` (`required_reviewers`). Para
   deploys automáticos em `staging`, remova o revisor apenas desse environment.
6. Todas as GitHub Actions são fixadas por commit SHA (com comentário da tag) e
   o Dependabot atualiza SHA, `uv.lock`, imagens Docker e hooks de
   `pre-commit`.

Sem `ARGOCD_SERVER`/`ARGOCD_AUTH_TOKEN` configurados, o workflow emite um aviso
(`::warning::`) e apenas atualiza o GitOps; o Argo CD reconcilia no próximo
ciclo. Os segredos do Argo são expostos via `env` do job (o contexto `secrets`
não é permitido em expressões `if` do GitHub Actions).

## Admissão no cluster

- `deploy/k8s/examples/kyverno-verify-images.yaml`: políticas Kyverno para
  exigir assinatura cosign keyless e restringir registries no namespace
  `commerce` (já configuradas para `TiagoELR/commerce-api` e
  `ghcr.io/tiagoelr`). Aplique após instalar Kyverno.
- `deploy/k8s/examples/external-secret.yaml`: External Secrets Operator ou
  Sealed Secrets para eliminar Secrets estáticos do Git.
- `deploy/k8s/examples/cert-manager-certificate.yaml`: TLS automatizado via
  ACME em vez de Secret manual.
- `deploy/k8s/examples/cloudnativepg-cluster.yaml`: PostgreSQL HA gerenciado
  pelo operador CloudNativePG com backup para object storage.

## Rollback

- Aplicação: `kubectl -n commerce rollout undo deployment/commerce-api` ou
  novo dispatch com a tag anterior (preferível, mantém GitOps como verdade).
- Migrations: siga o padrão expand/contract; nunca remova colunas/tabelas no
  mesmo release que deixa de usá-las. O `migration-job` roda como Job antes do
  rollout; falha dispara `CommerceApiMigrationFailed`.
- Configuração: reverta o commit no overlay correspondente; Argo CD aplica o
  estado anterior automaticamente.
