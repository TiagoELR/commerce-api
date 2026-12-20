# Observabilidade

A API expõe três sinais independentes:

| Sinal | Implementação | Onde |
|---|---|---|
| Logs | structlog JSON (`staging`/`production`) com `request_id`, `trace_id` e `span_id` | stdout |
| Métricas | Prometheus (HTTP + negócio + pool de DB) | `/metrics` |
| Traces | OpenTelemetry (FastAPI, SQLAlchemy, Redis, httpx) | OTLP/HTTP |
| Erros | Sentry (sem PII, sem corpos de request) | DSN externo |

## Configuração

```dotenv
OTEL_ENABLED=true
OTEL_SERVICE_NAME=commerce-api
OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector.observability.svc.cluster.local:4318
OTEL_EXPORTER_OTLP_HEADERS=authorization=Bearer <token>   # opcional
OTEL_TRACES_SAMPLE_RATIO=0.1
OTEL_EXPORTER_TIMEOUT_SECONDS=10

SENTRY_DSN=https://<key>@o0.ingest.sentry.io/0
SENTRY_TRACES_SAMPLE_RATE=0.0
```

- `OTEL_ENABLED=false` (padrão) mantém o processo sem exportador; o envio é
  assíncrono (`BatchSpanProcessor`) e não bloqueia requisições.
- Use amostragem por cabeça (`ParentBased(TraceIdRatioBased(ratio))`): em
  produção comece com `0.05`–`0.1` e ajuste pelo custo do backend.
- O endpoint recebe `/v1/traces` automaticamente; um caminho completo também é
  aceito.
- O SDK do Sentry usa `data_collection` para não coletar usuário nem corpos HTTP.
- Logs ganham `trace_id`/`span_id` automaticamente quando há span ativo, o que
  permite pular do Grafana/Loki para o trace no backend OTLP. Em `staging` e
  `production` o renderer é JSON (consumido pelo Promtail/Loki); `local` e
  `test` usam console para leitura humana.
- Spans recebem atributos de domínio via `annotate_current_span`
  (`app/core/observability.py`): `enduser.id`/`enduser.role` em requisições
  autenticadas, `order.id`/`order.number`/`order.total`/`order.currency` e
  `payment.provider` no checkout, `refund.id`/`refund.amount` no reembolso, e
  `order.*`/`payment.event_type` nos webhooks.
  Assim é possível filtrar traces por usuário/pedido sem criar traces extras.

## Métricas

Além das métricas HTTP padrão do `prometheus-fastapi-instrumentator`
(`http_requests_total`, `http_request_duration_seconds`), a aplicação expõe:

| Métrica | Tipo | Labels |
|---|---|---|
| `commerce_api_info` | Info | `version`, `environment` |
| `commerce_db_pool_connections` | Gauge | `state` = `size`, `checked_out`, `overflow` |
| `commerce_orders_created_total` | Counter | `currency` |
| `commerce_orders_paid_total` | Counter | `currency` |
| `commerce_order_value` | Histogram | `currency` |
| `commerce_checkout_attempts_total` | Counter | `result` = `success` ou código de erro em minúsculas |
| `commerce_payment_webhooks_total` | Counter | `provider`, `result` |
| `commerce_payment_refunds_total` | Counter | `provider`, `result` (`succeeded`, `pending`, `failed`, `timeout`, `error` ou `code` de `AppError`) |
| `commerce_auth_requests_total` | Counter | `action` (`register`, `login`, `refresh`), `result` |
| `commerce_outbox_messages_total` | Counter | `topic`, `result` (`sent`, `retry`, `failed`) |
| `commerce_outbox_backlog` | Gauge | `status` (`pending`, `processing`, `failed`) |
| `commerce_webhook_deliveries_total` | Counter | `event`, `result` (`sent`, `skipped`, `retry`, `failed`) |
| `commerce_webhook_delivery_duration_seconds` | Histogram | `event` |

Evite adicionar labels de alta cardinalidade (IDs, e-mails, números de pedido).
As métricas do worker (`commerce_outbox_messages_total`, `commerce_outbox_backlog`,
`commerce_webhook_deliveries_total` e
`commerce_webhook_delivery_duration_seconds`) são expostas em `:9100/metrics`;
para o job `commerce-worker` no Prometheus, crie um scrape separado ou use as
anotações dos pods. O backlog é recalculado ao fim de cada ciclo de dispatch e
inclui mensagens `pending`, `processing` e `failed`.

## Coleta no Kubernetes

Os pods já têm as anotações de scrape:

```yaml
prometheus.io/scrape: "true"
prometheus.io/port: "8000"
prometheus.io/path: "/metrics"
```

Se usar o Prometheus Operator, crie um `ServiceMonitor` para o serviço
`commerce-api` (porta `http`) e ajuste o label `job` para `commerce-api`, usado
nas regras de alerta. O `/metrics` é bloqueado no Ingress; apenas o scrape
interno deve acessá-lo.

### Collector OTLP

Qualquer collector compatível serve (OTel Collector, Grafana Alloy, Datadog
Agent OTLP). Um exemplo mínimo:

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  otlphttp:
    endpoint: https://otlp-gateway.example.com
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [otlphttp]
```

A NetworkPolicy do overlay de produção libera egress para o namespace
`observability` na porta `4318`, além de `443` (Sentry/provedores) e `587`
(SMTP). Restrinja os CIDRs quando conhecidos.

## Stack completa no cluster local

`deploy/k8s/platform` sobe uma stack de observabilidade completa em workloads
separados no namespace `observability` (bootstrap em
[DEPLOYMENT.md](DEPLOYMENT.md#10-cluster-local-completo-docker-desktop-kubernetes)):

| Componente | Imagem | Papel |
|---|---|---|
| Prometheus | `prom/prometheus:v2.55.1` | scrape dos pods `commerce-api`/`commerce-worker`, `kube-state-metrics` e de si próprio; carrega regras nativas |
| Alertmanager | `quay.io/prometheus/alertmanager:v0.28.1` | agrupa alertas e envia e-mail ao Mailpit |
| Grafana | `grafana/grafana:11.5.2` | datasources Prometheus/Tempo/Loki e dashboard `Commerce API` |
| kube-state-metrics | `registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.15.0` | métricas de objetos Kubernetes (Jobs, pods, HPA etc.) |
| OTel Collector | `otel/opentelemetry-collector-contrib:0.123.0` | recebe OTLP HTTP `4318`/gRPC `4317` da API e exporta traces para o Tempo |
| Tempo | `grafana/tempo:2.7.2` | backend de traces OTLP com armazenamento local (retenção curta) |
| Loki | `grafana/loki:3.4.2` | backend de logs em filesystem local |
| Promtail | `grafana/promtail:3.4.2` | DaemonSet que coleta os logs dos pods e envia ao Loki |
| Mailpit | `axllent/mailpit:v1.21.7` | SMTP local (`mail:1025`) e UI/API (`8025`) para e-mails do worker e do Alertmanager |

Detalhes de fiação:

- **Métricas**: `prometheus-config` usa Kubernetes pod SD no namespace
  `commerce` filtrando por label `app.kubernetes.io/name` e porta `8000`/`9100`;
  os jobs aparecem como `commerce-api` (uma série por réplica) e
  `commerce-worker`. As regras vêm do ConfigMap gerado por
  `deploy/observability/kustomization.yaml` a partir de
  `prometheus-rules-local.yaml` (derivado do `PrometheusRule`).
- **Alertas**: `alertmanager-config` aponta `smtp_smarthost` para
  `mailpit.mail.svc.cluster.local:1025` (`smtp_require_tls: false`), envia
  para `ops@commerce.local` com `group_wait: 10s` e suprime
  `CommerceApiPodNotReady` enquanto `CommerceApiDown` estiver ativo.
- **Traces**: a API exporta OTLP/HTTP para
  `http://otel-collector.observability.svc.cluster.local:4318` com amostragem
  `1.0` no overlay local; o collector faz batch e envia OTLP/gRPC ao Tempo.
- **Logs**: o Promtail usa `HOSTNAME` vindo de `spec.nodeName` (o Promtail 3
  filtra pods do nó por essa variável), monta `/var/log/pods` e
  `/var/lib/docker/containers` e aplica `docker: {}` + `json` para extrair
  `level` (e `trace_id`) dos logs JSON. Em nós containerd/CRI troque o stage
  `docker` por `cri`. A label `level` fica disponível nas consultas Loki.
- **Grafana**: provisioning cria Prometheus como datasource padrão, Tempo com
  `tracesToLogsV2` para Loki e Loki com `derivedFields` que extrai `trace_id`
  do JSON (regex tolera espaço após `:`) e linka para o trace no Tempo.
- **Rede**: as NetworkPolicies da API/worker permitem scrape pelo namespace
  `observability` nas portas `8000`/`9100` e egress SMTP para o namespace
  `mail` na porta `1025`.
- **Persistência**: a stack local usa `emptyDir` para Prometheus, Tempo, Loki
  e Grafana (dados efêmeros entre restarts de pod); o overlay
  `deploy/k8s/platform/overlays/observability-production` substitui por PVCs e
  estende a retenção do Prometheus para 15 dias (os PVCs não fixam
  `storageClassName`, use o default do cluster ou ajuste). Em produção externa,
  use backends gerenciados. No Tempo local o compactor fica desabilitado (evita
  disputa de flush/compaction no Docker Desktop; os blocos ficam retidos
  enquanto o pod existir) e o Loki usa retenção de 72 h com
  `compactor.retention_enabled: true` (sem isso o período configurado não é
  aplicado).

## Alertas, SLOs e dashboard

- `deploy/observability/prometheus-rules.yaml`: `PrometheusRule` com:
  - **SLO**: recording rules de disponibilidade (5m/1h/6h), p95 e burn rate,
    alertas multi-janela `CommerceApiSLOFastBurn` (14,4x), `SLOSlowBurn` (6x) e
    `SLOLatencyBreach` (> 500 ms p95); metas e política de orçamento em
    [`SLO.md`](SLO.md);
  - **Disponibilidade/dependências/negócio**: `CommerceApiDown`,
    `High5xxRate`, `LatencyP95High`, `CommerceApiPodNotReady` e
    `CommerceWorkerDown` (pods/worker via kube-state-metrics/Prometheus),
    `DBPoolSaturated`, `DBPoolOverflow`, `CheckoutFailureRate`,
    `WebhookFailures`, `OutboxDeadLetters`, `OutboxBacklog`,
    `WebhookDeliveryFailures`, `WebhookDeliveryLatency`, `MigrationFailed`
    (`kube-state-metrics`) e `NoPaidOrders`;
  - **Backup** (`commerce-api.backup`): `CommerceBackupJobFailed`,
    `CommerceBackupFullStale` e `CommerceBackupDiffStale` (KSM
    `kube_job_status_failed` e `kube_cronjob_status_last_successful_time`);
  - todos os alertas incluem `runbook_url` apontando para âncoras de
    [`RUNBOOKS.md`](RUNBOOKS.md).
- `deploy/k8s/platform/observability/alertmanager-config.yaml` define
  `inhibit_rules` para que `CommerceApiDown` (crítico) suprima
  `CommerceApiPodNotReady` (aviso) no mesmo namespace.
- `deploy/observability/prometheus-rules-local.yaml` é derivado do CRD por
  `scripts/render_prometheus_rules.py` (`make observability-rules`) e o CI
  verifica que está atualizado.
- `deploy/observability/grafana-dashboard.json`: 17 painéis — taxa por status,
  erro 5xx, latência, checkout, pedidos, pool, webhooks de pagamento,
  disponibilidade SLO 1h, burn rate 1h, p95 SLO, taxa de falha de checkout,
  auth por resultado, outbox por tópico/resultado, entregas de webhooks por
  evento/resultado, latência de entrega, backlog do outbox e taxa de falha de
  entrega. Importe no Grafana e selecione a datasource Prometheus.
- O Grafana é exposto pelo Ingress `grafana.localhost` (TLS self-signed
  `observability/grafana-tls` criado por `scripts/local-cluster.sh`); em
  produção o overlay `observability-production` troca o host para
  `grafana.your-domain.com` (placeholder) e exige TLS/autenticação adequados
  antes de expor o `admin`/`admin` local.
- `GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH` aponta para o dashboard
  provisionado `Commerce API`, então a home do Grafana já abre com os 17
  painéis; o acesso direto é `/d/commerce-api/commerce-api`. No platform
  local o armazenamento do Grafana é `emptyDir`, portanto reinícios do pod
  (ex.: mudanças no Deployment) resetam a senha local para `admin`/`admin`
  e alterações feitas na UI; use o overlay de produção/PVC para persistência.
- O Alertmanager local envia tudo ao Mailpit; em produção use rotas por
  severidade (crítico para PagerDuty/Slack/e-mail com `repeat_interval` menor)
  conforme `deploy/k8s/examples/alertmanager-production.yaml`, com
  `inhibit_rules` para suprimir warnings quando houver crítico do mesmo alerta.

Ajuste o label `release` do `PrometheusRule` ao seletor do seu
kube-prometheus-stack.

## Sentry

Configure `SENTRY_DSN` no Secret. O ambiente e a release
(`commerce-api@<versão>`) são preenchidos automaticamente; `traces_sample_rate`
fica em `0` porque o tracing é feito pelo OTel. Erros 5xx não tratados e
exceções de background são enviados sem corpo de request nem dados de usuário.

## Verificação rápida

```bash
curl -fsS localhost:8000/metrics | grep commerce_
# logs devem conter trace_id quando o tracing está ativo
kubectl -n commerce logs deploy/commerce-api | grep trace_id | head
```

Com `make cluster-up` + `make cluster-forward`, a validação ponta a ponta é:

```bash
# Prometheus: todos os targets up e regras carregadas
curl -fsS localhost:9090/api/v1/targets | jq -r '.data.activeTargets[] | [.labels.job, .health] | @tsv'
curl -fsS localhost:9090/api/v1/rules | jq -r '.data.groups[] | [.name, (.rules | length)] | @tsv'

# Grafana: health, datasources e dashboard (port-forward direto)
curl -fsS localhost:3000/api/health
curl -fsS -u admin:admin localhost:3000/api/datasources | jq -r '.[].name'

# Grafana via Ingress HTTPS (self-signed)
curl -kfsS --resolve grafana.localhost:8443:127.0.0.1 \
  https://grafana.localhost:8443/api/health

# Tempo: traces da API e busca por trace_id
curl -fsS 'localhost:3200/api/search?tags=service.name%3Dcommerce-api&limit=5'

# Loki: labels e logs da API (JSON com level/trace_id)
curl -fsS 'localhost:3100/loki/api/v1/labels'
curl -fsS --get localhost:3100/loki/api/v1/query_range \
  --data-urlencode 'query={namespace="commerce",app="commerce-api"}' \
  --data-urlencode 'limit=5' --data-urlencode 'direction=backward'

# Worker -> Mailpit: cadastro gera e-mail de verificação
curl -fsS localhost:8025/api/v1/messages | jq '.total, .messages[0].Subject'

# Alertmanager -> Mailpit: envie um alerta de teste e aguarde ~15s
curl -fsS -X POST localhost:9093/api/v2/alerts -H 'Content-Type: application/json' \
  -d '[{"labels":{"alertname":"MailpitTest","namespace":"commerce","severity":"warning"}}]'
curl -fsS localhost:8025/api/v1/messages | jq -r '.messages[].Subject' | head

# SLO recording rules carregadas
curl -fsS localhost:9090/api/v1/rules | jq -r '.data.groups[].rules[] | select(.type=="recording") | .name'
```

Fluxo de correlação validado no cluster local: requisição autenticada/pública
gera span `POST/GET` no Tempo com spans de SQLAlchemy/Redis; o log JSON
correspondente no Loki contém o mesmo `trace_id`, e o link do Grafana abre o
trace no Tempo. O worker registra `commerce_outbox_messages_total{result="sent"}`
e o e-mail chega ao Mailpit; o Alertmanager também entrega e-mails ao Mailpit.
