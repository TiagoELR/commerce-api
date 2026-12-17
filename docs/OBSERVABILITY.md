# Observabilidade

A API expõe três sinais independentes:

| Sinal | Implementação | Onde |
|---|---|---|
| Logs | structlog JSON com `request_id`, `trace_id` e `span_id` | stdout |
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
  permite pular do Grafana/Loki para o trace no backend OTLP.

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
| `commerce_auth_requests_total` | Counter | `action` (`register`, `login`, `refresh`), `result` |
| `commerce_outbox_messages_total` | Counter | `topic`, `result` (`sent`, `retry`, `failed`) |

Evite adicionar labels de alta cardinalidade (IDs, e-mails, números de pedido).
As métricas do worker (`commerce_outbox_messages_total`) são expostas em
`:9100/metrics`; para o job `commerce-worker` no Prometheus, crie um scrape
separado ou use as anotações dos pods.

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

## Alertas e dashboard

- `deploy/observability/prometheus-rules.yaml`: `PrometheusRule` com alertas de
  indisponibilidade, 5xx, p95, saturação do pool, falha de checkout, webhooks
  rejeitados, outbox em dead-letter, falha do Job de migração
  (`kube-state-metrics`) e “pedidos criados sem nenhum pago”. O alerta de
  migração exige `kube-state-metrics` no cluster e o label `job` correspondente.
- `deploy/observability/grafana-dashboard.json`: dashboard com taxa por status,
  erro 5xx, latência, checkout, pedidos, pool e webhooks. Importe no Grafana e
  selecione a datasource Prometheus.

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
