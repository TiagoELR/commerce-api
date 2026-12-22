# Backup e recuperação

Usamos **pgBackRest 2.60.1** (licença MIT) para backup físico, arquivamento
contínuo de WAL e PITR (Point-in-Time Recovery). O repositório pode ser POSIX
(local) ou S3-compatível (produção). Não há dependência de ferramentas com
restrição comercial.

## Componentes

| Recurso | Onde | Função |
|---|---|---|
| `commerce-postgres:16-local` | `deploy/postgres/Dockerfile` | `postgres:16-bookworm` + `pgbackrest` (arquivamento de WAL no próprio pod) |
| `pgbackrest-config` | `deploy/k8s/backup/base/configmap.yaml` | Configuração da stanza `commerce`, retenção e repositório |
| `pgbackrest-full/diff/check` | `deploy/k8s/backup/base/cronjob-*.yaml` | CronJobs de backup e verificação |
| `pgbackrest-stanza-create` | `deploy/k8s/backup/base/stanza-create-job.yaml` | Job idempotente (PostSync no Argo CD) |
| `pgbackrest` ServiceAccount + Role | `deploy/k8s/backup/base/rbac.yaml` | Permissão apenas de `exec` no pod `postgres-0` |
| `pgbackrest-repo` PVC | `deploy/k8s/backup/overlays/local/repo-pvc.yaml` | Repositório POSIX local (5 Gi) |
| Overlay S3 | `deploy/k8s/backup/overlays/production/` | Patch de ConfigMap + exemplo de Secret para produção |

No local, o `Postgres` é um **StatefulSet** (`postgres-0`) com PVC de dados e
`archive_command` apontando para `pgbackrest archive-push`. O nome estável do pod
permite restringir o RBAC a `pods/exec` de um único pod.

### Por que os CronJobs usam `kubectl exec`

O pgBackRest precisa ler o `PGDATA` e escrever no repositório. Em um cluster de
nó único, os CronJobs executam `pgbackrest` **dentro do pod `postgres-0`** usando
a imagem oficial `registry.k8s.io/kubectl` e uma ServiceAccount com permissão
somente em `pods/exec` do pod `postgres-0`. Não há SSH nem segredo de banco nos
Jobs.

Para produção com PostgreSQL auto-gerenciado em cluster multi-nó, prefira o
`pgbackrest server` (TLS nativo, sem SSH) ou rodar o pgBackRest no host do banco.
Se o PostgreSQL for gerenciado (RDS/Cloud SQL/CloudNativePG), use o PITR do
provedor e não aplique este overlay.

## Política de backup

| Job | Agenda (UTC) | Comando | Retenção |
|---|---|---|---|
| `pgbackrest-full` | Domingo 02:00 | `backup --type=full` | `repo1-retention-full=2` |
| `pgbackrest-diff` | Seg–Sáb 02:30 | `backup --type=diff` | `repo1-retention-diff=7` |
| `pgbackrest-check` | Diário 04:00 | `check` (config + arquivo WAL) | — |

- WAL é arquivado continuamente com `archive_timeout=60`: **RPO ≤ 1 minuto**.
- A retenção de WAL é limitada à mesma geração dos backups:
  `repo1-retention-archive=2` + `repo1-retention-archive-type=full` no local
  (e `4` em produção), evitando crescimento ilimitado do repositório.
- Todos os CronJobs usam `concurrencyPolicy: Forbid` e retêm histórico limitado.
- Em produção (S3) a retenção sobe para 4 full + 14 diff, com arquivamento de
  WAL para 4 gerações full.
- O restore completo é exercitado pelo `scripts/restore-drill.sh`; a meta de
  **RTO** é de até 30 minutos para o banco de tamanho atual.
- Um drill físico automatizado usando a mesma imagem (`commerce-postgres:16-local`),
  configuração e fluxo pgBackRest (`stanza-create`, `check`, `backup --type=full`,
  parada da origem e `restore` em volume/container novos) roda semanalmente no
  workflow `.github/workflows/restore-drill.yml` (domingos 04:00 UTC) via
  `scripts/ci_pgbackrest_drill.sh`. O drill executa as migrações, valida
  `alembic_version` e as contagens de todas as tabelas de aplicação na instância
  restaurada; em produção valide também o PITR do provedor/CNPG.

## Operação local (Kubernetes)

```bash
# Estado dos backups (stanza, WAL, backups)
make backup-info

# Verificação sob demanda (também é um CronJob diário)
make backup-check

# Backup completo e diferencial manuais
make backup-full
make backup-diff

# Drills de restore (cria PVC/pod temporários e remove ao final)
make restore-drill
```

O `restore-drill` restaura o backup mais recente em um PVC novo, sobe um
PostgreSQL temporário com `archive_mode=off`, valida `alembic_version` e a
contagem de `users/products/orders/outbox_messages`, e remove tudo com `trap`
mesmo em caso de falha.

Os CronJobs também podem ser disparados manualmente pelo caminho real (RBAC,
ServiceAccount e security context):

```bash
kubectl -n commerce create job --from=cronjob/pgbackrest-check pgbackrest-check-manual
kubectl -n commerce logs job/pgbackrest-check-manual --tail=20
kubectl -n commerce delete job pgbackrest-check-manual
```

## PITR (recuperação point-in-time)

Nunca sobrescreva o banco atual. Restaure para uma instância/PVC novo e aponte
`DATABASE_URL` para ele:

```bash
pgbackrest --stanza=commerce --config=/etc/pgbackrest/pgbackrest.conf \
  --pg1-path=/var/lib/postgresql/data/pgdata \
  --type=time --target="2026-12-16 22:30:00+00" --target-action=promote \
  --delta restore
```

- `--type=time --target=... --target-action=promote` recupera até o instante
  desejado e promove o banco.
- Para o último WAL disponível, use `--type=immediate --target-action=promote`
  ou o restore padrão (sem `--type`).
- Depois inicie o PostgreSQL (na instância nova) e valide com
  `pgbackrest info` e as consultas de aplicação.

## Produção com S3-compatível

Adequado para AWS S3, Ceph RADOS Gateway (Rook) ou SeaweedFS. O overlay
`deploy/k8s/backup/overlays/production` troca o repositório POSIX por S3:

```bash
# 1. Ajuste bucket/região/endpoint em patch-configmap-s3.yaml
# 2. Crie o secret fora do Git (exemplo em secret.example.yaml)
kubectl -n commerce create secret generic pgbackrest-secrets \
  --from-literal=PGBACKREST_REPO1_S3_KEY="..." \
  --from-literal=PGBACKREST_REPO1_S3_KEY_SECRET="..." \
  --from-literal=PGBACKREST_REPO1_CIPHER_PASS="$(openssl rand -base64 48)"
```

O pod do PostgreSQL (e qualquer pod que execute pgBackRest) precisa montar
`pgbackrest-config` em `/etc/pgbackrest` e receber `envFrom` do secret. O
pgBackRest lê opções de variáveis `PGBACKREST_*` (opção em maiúsculas com `-`
trocado por `_`).

Opções específicas do overlay de produção (valores validados pela documentação
do pgBackRest):

- `repo1-cipher-type=aes-256-cbc` (valores aceitos: `none` ou `aes-256-cbc`).
- `repo1-s3-uri-style=host` para AWS S3 (`bucket.endpoint`, padrão) ou `path`
  para Ceph RGW/SeaweedFS (`endpoint/bucket`).

Recomendações:

- Ative versionamento e bloqueio de objetos (object lock) no bucket.
- Use credenciais com permissão apenas no bucket de backup.
- Guarde `repo1-cipher-pass` no secret manager: sem ele o repositório cifrado é
  irrecuperável.
- Aplique a NetworkPolicy do PostgreSQL permitindo saída TCP 443 para o endpoint
  S3.

## Monitoramento

- Alertas já definidos em `deploy/observability/prometheus-rules.yaml`:
  - `CommerceBackupJobFailed` (crítico): `kube_job_status_failed` > 0 em
    `pgbackrest-(full|diff|check).*`;
  - `CommerceBackupFullStale` (crítico): último full bem-sucedido há mais de
    8 dias (`kube_cronjob_status_last_successful_time`);
  - `CommerceBackupDiffStale` (aviso): último diff bem-sucedido há mais de
    50 horas (cobre o intervalo do domingo, em que roda o full).
  Runbooks correspondentes em [`RUNBOOKS.md`](RUNBOOKS.md).
- Em stacks externos sem essas métricas do kube-state-metrics, alerte de forma
  equivalente (por exemplo `pgbackrest info --output=json` em um exporter).
- Verifique atraso de arquivamento no Postgres:

```sql
SELECT archived_count, failed_count, last_archived_wal, last_failed_wal
FROM pg_stat_archiver;
```

- `make backup-info` deve mostrar `status: ok` e backups recentes.
- Faça um `restore-drill` antes do go-live e depois de mudanças de infraestrutura
  ou trimestralmente; registre o tempo de restore obtido.
