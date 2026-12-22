# GitOps com Argo CD

Entregamos os manifests para **Argo CD** (licença Apache-2.0) em `deploy/gitops`.
O repositório é a única fonte de verdade: o Argo CD sincroniza o overlay de
produção (ou o local, se desejado) a partir do Git.

## Estrutura

```
deploy/gitops/
  kustomization.yaml          # aplica Project + Applications com kubectl apply -k
  project.yaml                # AppProject `commerce` (repositórios, destinos, janelas)
  application-staging.yaml    # Application `commerce-staging` -> overlays/staging
  application-production.yaml # Application `commerce-production` -> overlays/production
```

Recursos gerados pelo kustomize que o Argo CD entrega:

- `deploy/k8s/overlays/staging` (2 réplicas, `ENVIRONMENT=staging`,
  `ADMIN_MFA_REQUIRED=true`, PDB com `minAvailable: 1`) e
  `deploy/k8s/overlays/production` (base + patches de produção, incluindo
  PgBouncer; `ALLOWED_HOSTS`/`CORS_ORIGINS`/`FRONTEND_URL` alinhados ao
  ingress do `patch-ingress.yaml` e `PAYMENT_PROVIDER=hyperswitch`);
- a base inclui o `PriorityClass commerce-api-critical`, HPA/PDB do worker,
  `ResourceQuota` + `LimitRange`, NetworkPolicies, ingress endurecido (HSTS e
  rate limit) e o Namespace `commerce` com Pod Security Admission `restricted`;
- Job de migração com hook `PreSync` (`deploy/k8s/base/migration-job.yaml`), ou
  seja, roda antes do rollout e é recriado a cada sync;
- Job `pgbackrest-stanza-create` com hook `PostSync` quando o overlay de backup
  auto-gerenciado está incluído.

## Application de produção

- `syncPolicy.automated` com `prune` e `selfHeal`, retry com backoff e
  `CreateNamespace=true`.
- `ignoreDifferences` em `/spec/replicas` dos Deployments: o HPA é o dono da
  escala e o Argo não deve reverter réplicas.
- O `AppProject` limita a origem ao repositório da aplicação, o destino ao
  namespace `commerce` no cluster local e permite apenas `Namespace` e
  `PriorityClass` como recursos cluster-scoped (sem blacklist de
  `ResourceQuota`, que agora é entregue pela base).
- `syncWindows`: janela de deploy diária às 06:00 UTC por 4 h e bloqueio aos
  domingos das 00:00 às 02:00 UTC (coincide com o backup full); sync manual é
  permitido na janela de deploy.

## Bootstrap

Pré-requisitos: Argo CD instalado no cluster (`argocd` namespace) e o código
publicado em `https://github.com/TiagoELR/commerce-api.git` (já referenciado
em `deploy/gitops/*.yaml`).

```bash
# 1. Instale o Argo CD (referência; fixe a versão em produção)
kubectl create namespace argocd
kubectl apply -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml

# 2. Crie os segredos fora do Git (nunca versione credenciais)
kubectl create namespace commerce
kubectl -n commerce create secret generic commerce-api-secrets \
  --from-literal=SECRET_KEY="$(openssl rand -base64 48)" \
  --from-literal=DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/commerce" \
  --from-literal=REDIS_URL="rediss://:pass@host:6379/0" \
  --from-literal=PAYMENT_WEBHOOK_SECRET="$(openssl rand -hex 32)"

# 3. Registre o projeto e a Application
kubectl apply -k deploy/gitops

# 4. Acompanhe o sync
kubectl -n argocd get applications
kubectl -n argocd get app commerce-production -o jsonpath='{.status.sync.status}{"\n"}'
```

> Antes de aplicar em produção, substitua o domínio placeholder
> `your-domain.com` em `deploy/k8s/overlays/production/patch-ingress.yaml`,
> `patch-configmap.yaml` e `deploy/k8s/examples/cert-manager-certificate.yaml`
> pelo domínio real.

Em produção real use **External Secrets Operator**, **Sealed Secrets** ou Vault
para os segredos; o repositório Git contém apenas exemplos sem credenciais.

## Sync local (opcional)

O overlay local usa imagens locais (`commerce-api:local`,
`commerce-postgres:16-local`) e storage `hostpath`. Para sincronizá-lo com o
Argo CD local, construa as imagens no Docker do cluster e registre uma
Application apontando para `deploy/k8s/overlays/local`:

```bash
docker build -t commerce-api:local .
docker build -t commerce-postgres:16-local deploy/postgres
argocd app create commerce-local \
  --project commerce \
  --repo https://github.com/TiagoELR/commerce-api.git \
  --path deploy/k8s/overlays/local \
  --dest-server https://kubernetes.default.svc \
  --dest-namespace commerce \
  --sync-policy automated
```

## Validação no CI

O job `manifests` do CI instala versões fixas de `kustomize` (v5.8.3) e
`kubeconform` (v0.8.0) e executa `make k8s-validate`:

- `kustomize build` de `overlays/local`, `overlays/staging`,
  `overlays/production`, overlays de backup, `platform` e
  `platform/overlays/observability-production`;
- `kubeconform -strict` contra schemas Kubernetes 1.34;
- `deploy/gitops` validado com `-ignore-missing-schemas` (CRDs do Argo CD);
- no job `quality`, `scripts/validate_manifest_config.py` valida os ConfigMaps
  renderizados de `local`, `staging` e `production` contra `Settings`
  (`make k8s-config-check` localmente).

A promoção de imagens é feita por `.github/workflows/deploy.yml` (resolução
tag → digest, verificação cosign de assinatura e atestação SBOM, pin do digest
no overlay, commit em `main`, espera do Argo CD e revert automático em falha) —
detalhes em [`DELIVERY.md`](DELIVERY.md) e
[`CHANGE_MANAGEMENT.md`](CHANGE_MANAGEMENT.md).

Localmente, com os binários no `PATH`:

```bash
make k8s-validate
```

> O repositório local deste ambiente ainda não possui `remote` Git configurado,
> então o sync ao vivo com Argo CD não é demonstrável aqui. Os manifests são
> entregues e validados estaticamente; o bootstrap acima funciona assim que um
> repositório remoto estiver disponível.
