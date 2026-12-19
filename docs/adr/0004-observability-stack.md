# ADR 0004 — Observabilidade open source com OTLP e Prometheus

## Contexto

A API precisava de logs estruturados, métricas de negócio, traces e alertas
acionáveis sem acoplamento a um fornecedor comercial, e o cluster local devia
espelhar a arquitetura de produção com componentes separados.

## Decisão

- **Logs**: structlog JSON em `staging`/`production`, com `request_id`,
  `trace_id`/`span_id`; coletados por Promtail → Loki.
- **Métricas**: Prometheus scrape de API/worker (`/metrics` bloqueado no
  ingress) + kube-state-metrics; métricas de negócio sem labels de alta
  cardinalidade.
- **Traces**: OpenTelemetry SDK (FastAPI, SQLAlchemy, Redis, httpx) via
  OTLP/HTTP → OTel Collector → Tempo; span anotado com `enduser.id`,
  `order.id`/`order.number` e `payment.provider`. Amostragem configurável.
- **Erros**: Sentry opcional (DSN vazio por padrão), sem PII/corpos.
- **Alertas**: `PrometheusRule` com SLOs multi-janela e alertas operacionais,
  cada um com `runbook_url`; renderizado para o Prometheus local via
  `scripts/render_prometheus_rules.py` (verificado no CI).
- **Dashboards**: `deploy/observability/grafana-dashboard.json` com 17 painéis
  (HTTP, latência, SLO, checkout, pedidos, pool, webhooks, auth, outbox).
- **Produção**: overlay `deploy/k8s/platform/overlays/observability-production`
  troca `emptyDir` por PVCs e amplia retenção do Prometheus.

## Consequências

- Correlação ponta a ponta log ↔ trace ↔ métrica via Grafana/Loki/Tempo.
- Custo controlado por amostragem e retenção; em produção externa, basta
  trocar o endpoint OTLP e usar Prometheus/Grafana gerenciados.
- Regras e dashboard são versionados e validados no CI; o alerta de migração
  depende de kube-state-metrics.
