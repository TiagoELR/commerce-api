# ADR 0005 — GitOps com Argo CD e promoção assinada

## Contexto

Deploys manuais com `kubectl apply` dificultam auditoria, rollback e
rastreabilidade entre imagem e commit. O CI já constrói e assina imagens, mas
faltava um fluxo de promoção controlado entre ambientes.

## Decisão

- O repositório é a fonte de verdade; overlays Kustomize `local`, `staging` e
  `production` em `deploy/k8s/overlays/`.
- Argo CD Applications (`deploy/gitops/application-staging.yaml` e
  `application-production.yaml`) sincronizam os overlays no namespace
  `commerce`, com `automated` + `selfHeal`/`prune`, hooks `PreSync` (migração)
  e `PostSync` (stanza pgBackRest), e `ignoreDifferences` de réplicas (HPA).
- `.github/workflows/deploy.yml` promove por `workflow_dispatch`:
  verifica assinatura cosign keyless, fixa a tag imutável no overlay (via
  `kustomize edit set image`), commita em `main`, aguarda o Argo CD e faz
  `git revert` automático se o sync falhar.
- Environments do GitHub exigem aprovação manual em produção.
- Admissão no cluster (opcional, exemplos em `deploy/k8s/examples/`): Kyverno
  verifica assinatura cosign e restringe registries; External Secrets/Sealed
  Secrets para segredos; cert-manager para TLS; CloudNativePG para PostgreSQL HA.
- Produção inclui PgBouncer (`deploy/k8s/overlays/production/pgbouncer.yaml`)
  para multiplexar conexões.

## Consequências

- Toda mudança de produção tem commit, assinatura de imagem e trilha de
  aprovação; rollback é um revert ou tag anterior.
- Sync ao vivo exige repositório Git remoto e credenciais do Argo CD
  (`ARGOCD_SERVER`, `ARGOCD_AUTH_TOKEN`); sem eles o workflow atualiza o Git e
  o Argo reconcilia no próximo ciclo.
- Políticas Kyverno/External Secrets/CNPG são exemplos não aplicados pelo
  Kustomize; devem ser instaladas e ajustadas por ambiente.
