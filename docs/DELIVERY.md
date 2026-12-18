# Entrega, admissão e rollback

## Branch protection (`main`)

Configure no GitHub (Settings → Branches) e mantenha como código/decisão de
plataforma:

- Pull request obrigatório com pelo menos 1 aprovação e revisão de `CODEOWNERS`.
- Required checks: `quality`, `supply-chain`, `manifests`, `container`, `sast`,
  `openapi`, `dast` (ver `.github/workflows/ci.yml`).
- Bloquear force-push e deleção da branch; exigir histórico linear (squash).
- Assinatura de commits e Dependabot alerts/security updates habilitados.

## Promoção de imagem

1. O CI constrói, escaneia (Trivy), gera SBOM e assina a imagem com cosign
   keyless em `main` e tags `v*`.
2. `workflow_dispatch` em `.github/workflows/deploy.yml` recebe `environment`
   (`staging`/`production`) e `image_tag` imutável (`sha-...`).
3. O workflow verifica a assinatura cosign contra a identidade do workflow de
   CI, fixa a tag no overlay Kustomize, commita em `main` e aguarda o Argo CD
   sincronizar (`commerce-staging`/`commerce-production`).
4. Em falha de sync/saúde, o workflow faz `git revert` do commit de promoção.
5. O Environment `production` deve exigir revisores manuais; `staging` pode ser
   automático.

Sem `ARGOCD_SERVER`/`ARGOCD_AUTH_TOKEN` configurados, o workflow apenas atualiza
o GitOps e o Argo CD reconcilia no próximo ciclo.

## Admissão no cluster

- `deploy/k8s/examples/kyverno-verify-images.yaml`: políticas Kyverno para
  exigir assinatura cosign keyless e restringir registries no namespace
  `commerce`. Aplique após instalar Kyverno e ajustar `your-org`.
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
