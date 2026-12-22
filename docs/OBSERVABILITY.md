# Observabilidade

A API expõe três sinais independentes:

| Sinal | Implementação | Onde |
|---|---|---|
| Logs | structlog JSON (`staging`/`production`) com `request_id`, `trace_id` e `span_id` | stdout |
| Métricas | Prometheus (HTTP + negócio + pool de DB) | `/metrics` |
| Traces | OpenTelemetry (FastAPI, SQLAlchemy, Redis, httpx; worker com spans de outbox/webhook e propagação de `traceparent`) | OTLP/HTTP |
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
- O worker chama `configure_observability()` sem app FastAPI: inicializa
  OTel/Sentry com `service.name` `<OTEL_SERVICE_NAME>-worker` (padrão
  `commerce-api-worker`) e instrumenta SQLAlchemy/Redis/httpx. Cada ciclo gera
  `outbox.dispatch_batch` (`outbox.claimed`/`sent`/`failed`) e cada entrega
  gera `outbox.deliver` (`outbox.message_id`, `outbox.topic`, `outbox.attempt`,
  `outbox.result`, `outbox.error_type`, `outbox.duration_ms`) e
  `webhook.event`/`webhook.endpoint_id`; falhas marcam o span com status de
  erro. O `SIGTERM` faz flush dos spans/Sentry antes de encerrar.
- **Propagação de traces**: no enqueue de e-mail/webhook, o `traceparent` W3C
  do span ativo é gravado em `outbox_messages.traceparent` (migração
  `a9c4e7f2b6d1`). O worker reconstrói esse contexto, então
  `outbox.deliver` e o span HTTP do webhook continuam o mesmo trace da
  requisição original; logs do worker também carregam `trace_id`/`span_id`. O
  campo `traceparent` é exposto em `GET /api/v1/admin/outbox/dead-letters` para
  correlacionar dead-letters com o Tempo.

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
(SMTP). No namespace `observability`, a NetworkPolicy default-deny libera
apenas o necessário por componente (Prometheus → pods `8000`/`9100` e
blackbox `9115`, blackbox → commerce `80`/`8000`, ingress `443` e HTTPS
externo `443`, Grafana → Prometheus/Tempo/Loki, OTel Collector → Tempo,
Alertmanager → Mailpit `1025`, Loki → Alertmanager `9093`, Promtail →
Loki/API Kubernetes, além de DNS). Restrinja os CIDRs quando conhecidos.

## Stack completa no cluster local

`deploy/k8s/platform` sobe uma stack de observabilidade completa em workloads
separados no namespace `observability` (bootstrap em
[DEPLOYMENT.md](DEPLOYMENT.md#10-cluster-local-completo-docker-desktop-kubernetes)):

| Componente | Imagem | Papel |
|---|---|---|
| Prometheus | `prom/prometheus:v2.55.1` | scrape dos pods `commerce-api`/`commerce-worker`, `kube-state-metrics`, de si próprio e probes do blackbox; carrega regras nativas |
| Blackbox exporter | `prom/blackbox-exporter:v0.25.0` | probes HTTP/HTTPS de disponibilidade e certificado TLS via file_sd (`blackbox-targets`) |
| Alertmanager | `quay.io/prometheus/alertmanager:v0.28.1` | agrupa alertas e envia e-mail ao Mailpit |
| Grafana | `grafana/grafana:11.5.2` | datasources Prometheus/Tempo/Loki e dashboard `Commerce API` |
| kube-state-metrics | `registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.15.0` | métricas de objetos Kubernetes (Jobs, pods, HPA etc.) |
| OTel Collector | `otel/opentelemetry-collector-contrib:0.123.0` | recebe OTLP HTTP `4318`/gRPC `4317` da API e exporta traces para o Tempo |
| Tempo | `grafana/tempo:2.7.2` | backend de traces OTLP com armazenamento local (retenção curta) |
| Loki | `grafana/loki:3.4.2` | backend de logs em filesystem local e ruler para alertas LogQL |
| Promtail | `grafana/promtail:3.4.2` | DaemonSet que coleta os logs dos pods e envia ao Loki |
| Mailpit | `axllent/mailpit:v1.21.7` | SMTP local (`mail:1025`) e UI/API (`8025`) para e-mails do worker e do Alertmanager |

Detalhes de fiação:

- **Métricas**: `prometheus-config` usa Kubernetes pod SD no namespace
  `commerce` filtrando por label `app.kubernetes.io/name` e porta `8000`/`9100`;
  os jobs aparecem como `commerce-api` (uma série por réplica) e
  `commerce-worker`. As regras vêm do ConfigMap gerado por
  `deploy/observability/kustomization.yaml` a partir de
  `prometheus-rules-local.yaml` (derivado do `PrometheusRule`).
- **Probes**: o `blackbox-exporter` expõe `:9115/probe` e lê módulos de
  `blackbox-exporter-config` (`http_2xx`, `https_cert` e `https_cert_local`,
  este último com `Host`/SNI `api.localhost` e `insecure_skip_verify` para o TLS
  self-signed local). O job `blackbox` no Prometheus usa `file_sd` sobre
  `blackbox-targets` (ConfigMap montado em `/etc/prometheus/blackbox-targets`):
  o base sonda `commerce-api:80/health/ready` e o ingress HTTPS local; o overlay
  `observability-production` substitui o alvo por
  `https://api.your-domain.com/health/ready` com o módulo `https_cert` (valida
  cadeia/hostname). O relabel mapeia `module` → `__param_module` e o alvo →
  `__param_target`/`instance`, gerando `probe_success`,
  `probe_http_status_code`, `probe_duration_seconds` e
  `probe_ssl_earliest_cert_expiry`.
- **Alertas de logs**: o Loki usa `ruler.storage.type: local` em
  `/etc/loki/rules` (ConfigMap `loki-rules` montado em `fake/rules.yaml`, tenant
  `fake` com `auth_enabled: false`), `rule_path`/WAL em `/loki`, ring em memória
  e envia ao Alertmanager `:9093`. As regras LogQL (`commerce-api.logs`)
  alertam para `worker_batch_failed`, `unhandled_exception`, erros de
  provider/cancelamento/refund, `refresh_token_reuse_detected` e excesso de
  `outbox_delivery_failed`.
- **Alertas**: `alertmanager-config` aponta `smtp_smarthost` para
  `mailpit.mail.svc.cluster.local:1025` (`smtp_require_tls: false`), envia
  para `ops@commerce.local` com `group_wait: 10s` e suprime
  `CommerceApiPodNotReady` enquanto `CommerceApiDown` estiver ativo.
- **Traces**: a API e o worker exportam OTLP/HTTP para
  `http://otel-collector.observability.svc.cluster.local:4318` com amostragem
  `1.0` no overlay local; o collector faz batch e envia OTLP/gRPC ao Tempo.
  Spans do worker usam `service.name` `commerce-api-worker` e continuam o trace
  da requisição que enfileirou a mensagem via `traceparent`.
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
  `mail` na porta `1025`. Em `observability`, uma policy default-deny libera
  somente as portas de cada componente (incluindo ingress do `ingress-nginx`
  para o Grafana `3000`, Alertmanager → Mailpit `1025`, Prometheus →
  blackbox `9115`, blackbox → commerce `80`/`8000`, ingress `443` e HTTPS
  externo `443`, Loki → Alertmanager `9093` e egress DNS/API Kubernetes
  `443`/`6443` para Prometheus, Promtail e KSM). Em `mail`,
  o Mailpit aceita SMTP `1025` apenas de commerce/Alertmanager e não inicia
  conexões de saída.
- **Persistência**: o Grafana usa o PVC `grafana-data` (5 Gi, `ReadWriteOnce`)
  já no platform base, preservando senha/usuários/dashboards entre restarts. No
  cluster local, Prometheus, Tempo, Loki e Alertmanager usam `emptyDir`; o
  overlay `deploy/k8s/platform/overlays/observability-production` substitui
  esses quatro por PVCs (1–20 Gi) e estende a retenção do Prometheus para 15
  dias (os PVCs não fixam `storageClassName`, use o default do cluster ou
  ajuste). Em produção externa, use backends gerenciados. No Tempo local o
  compactor fica desabilitado (evita disputa de flush/compaction no Docker
  Desktop; os blocos ficam retidos enquanto o pod existir) e o Loki usa
  retenção de 72 h com `compactor.retention_enabled: true` (sem isso o período
  configurado não é aplicado).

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
  - **Probes/TLS** (`commerce-api.probes`): `BlackboxExporterDown`,
    `CommerceApiEndpointProbeFailed`, `CommerceApiTlsCertificateExpiring`
    (< 14 dias) e `CommerceApiTlsCertificateCritical` (< 3 dias), baseados em
    `up{job="blackbox"}`, `probe_success` e `probe_ssl_earliest_cert_expiry`;
  - **Logs** (ruler do Loki, `commerce-api.logs`): `CommerceApiWorkerBatchFailed`,
    `CommerceApiUnhandledException`, `CommerceApiPaymentProviderErrors`,
    `CommerceApiRefundErrors`, `CommerceApiRefreshTokenReuse` e
    `CommerceApiOutboxDeliveryFailedLogs`;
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
  antes de expor o `admin`/`admin` local. O Ingress aplica HSTS (`preload`),
  rate limit/burst/conexões e headers de segurança também na API.
- `GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH` aponta para o dashboard
  provisionado `Commerce API`, então a home do Grafana já abre com os 17
  painéis; o acesso direto é `/d/commerce-api/commerce-api`. O armazenamento
  do Grafana é o PVC `grafana-data` (5 Gi) já no base, portanto usuários,
  senha local e alterações de UI sobrevivem a restarts do pod; ainda assim,
  troque a senha padrão `admin`/`admin` fora do ambiente local e use o overlay
  de produção para retenção/armazenamento gerenciados.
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
# logs da API e do worker devem conter trace_id quando o tracing está ativo
kubectl -n commerce logs deploy/commerce-api | grep trace_id | head
kubectl -n commerce logs deploy/commerce-worker | grep trace_id | head
```

Com `make cluster-up` + `make cluster-forward`, a validação ponta a ponta é:

```bash
# Prometheus: todos os targets up e regras carregadas
curl -fsS localhost:9090/api/v1/targets | jq -r '.data.activeTargets[] | [.labels.job, .health] | @tsv'
curl -fsS localhost:9090/api/v1/rules | jq -r '.data.groups[] | [.name, (.rules | length)] | @tsv'

# Blackbox: probes dos alvos e resultado do certificado
curl -fsS 'localhost:9090/api/v1/query?query=probe_success' | jq -r '.data.result[] | [.metric.instance, .metric.module, .value[1]] | @tsv'
curl -fsS 'localhost:9090/api/v1/query?query=probe_ssl_earliest_cert_expiry' | jq -r '.data.result[] | [.metric.instance, .value[1]] | @tsv'

# Loki ruler: regras carregadas no tenant fake (resposta YAML)
curl -fsS 'localhost:3100/loki/api/v1/rules' | head -n 20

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
trace no Tempo. O worker registra `commerce_outbox_messages_total{result="sent"}`,
continua o mesmo trace da requisição em `outbox.deliver` (exportado como
`commerce-api-worker`) e o e-mail chega ao Mailpit; o Alertmanager também entrega
e-mails ao Mailpit.
