# Entrega, admissão e rollback

## Branch protection (`main`)

Configure no GitHub (Settings → Branches) e mantenha como código/decisão de
plataforma:

- Pull request obrigatório com pelo menos 1 aprovação e revisão de `CODEOWNERS`.
- Required checks: `quality`, `supply-chain`, `manifests`, `container`, `sast`,
  `openapi`, `dast` (ver `.github/workflows/ci.yml`). O job `quality` valida
  também `scripts/validate_manifest_config.py` contra os guardrails do
  `Settings`, e os checkouts dos workflows usam `persist-credentials: false`
  (exceto o de deploy, que precisa empurrar o commit de promoção).
- Bloquear force-push e deleção da branch; exigir histórico linear (squash).
- Assinatura de commits e Dependabot alerts/security updates habilitados.
- Em conta GitHub Free com repositório privado, a API de branch protection
  retorna HTTP 403 (`Upgrade to GitHub Pro or make this repository public`).
  Nesse cenário, os Environments `staging` e `production` restringem deploys
  à branch `main` via deployment branch policy, e os checks do CI continuam
  validando cada push/PR; reative a proteção completa após upgrade ou
  publicação do repositório.
- O scan Trivy de filesystem (`.github/workflows/ci.yml`) bloqueia achados
  `HIGH`/`CRITICAL`; exceções aceitas ficam versionadas e justificadas por
  arquivo/check em `.trivyignore.yaml` (RBAC de backup/observabilidade,
  manifests upstream do ingress-nginx, patches parciais do kustomize e
  componentes locais de desenvolvimento).

## Promoção de imagem

1. O CI constrói, escaneia (Trivy), gera SBOM e assina a imagem com cosign
   keyless em `main` e tags `v*`.
2. `workflow_dispatch` em `.github/workflows/deploy.yml` recebe `environment`
   (`staging`/`production`) e `image_tag` imutável (`sha-...`).
3. O workflow verifica a assinatura cosign contra a identidade do workflow de
   CI, fixa a tag no overlay Kustomize, commita na branch default do
   repositório (`github.event.repository.default_branch`) e aguarda o Argo CD
   sincronizar (`commerce-staging`/`commerce-production`) com
   `--server`, `--auth-token` e `--grpc-web`.
4. Em falha de sync/saúde, o workflow faz `git revert` do commit de promoção e
   empurra o revert para a branch default.
5. O Environment `production` deve exigir revisores manuais; `staging` pode ser
   automático. Nesta conta Free privada, os Environments já restringem a
   branch `main`, mas required reviewers ainda dependem de upgrade (HTTP 422
   ao criar a regra); configure-os assim que o plano permitir.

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
