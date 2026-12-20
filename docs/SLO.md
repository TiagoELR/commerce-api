# SLOs e orçamento de erro

## Objetivos de serviço

| SLO | SLI | Meta | Janela | Fonte |
|---|---|---|---|---|
| Disponibilidade da API | `1 - (5xx / total)` em todas as rotas HTTP `/api/v1` e health/ready | **99,9%** | 30 dias rolantes | `http_requests_total{job="commerce-api"}` |
| Latência de leitura | p95 de `http_request_duration_seconds` | **≤ 500 ms** | 30 dias rolantes | `http_request_duration_seconds_bucket` |
| Checkout (meta operacional) | p95 de checkout quente + taxa de sucesso | ≤ 800 ms e ≥ 98% de sucesso | 7 dias | `commerce_checkout_attempts_total`, histograma HTTP |
| Entrega de outbox | Mensagens `failed` (dead-letter) por 15 min | **0** | contínuo | `commerce_outbox_messages_total{result="failed"}` |
| Entrega de webhooks de saída | Mensagens `failed` (dead-letter) e p95 da duração da entrega | **0** falhas e p95 ≤ 5 s | 7 dias | `commerce_webhook_deliveries_total{result="failed"}`, `commerce_webhook_delivery_duration_seconds_bucket` |
| Webhooks de pagamento | Rejeições por assinatura/parse/erro de provedor | **0** sustentado por 5 min | contínuo | `commerce_payment_webhooks_total{result=~"..."}` |

O erro aceitável de disponibilidade é **0,1%** (43,2 min de indisponibilidade
total por mês de 30 dias). O orçamento é compartilhado pela API e pelas rotas
críticas de checkout/pagamento.

### Exclusões

- Carga sintética do CI (`load-smoke`) e testes de carga locais não devem
  apontar para o Prometheus de produção.
- Respostas 4xx de cliente (validação, auth, rate limit) não consomem o
  orçamento de disponibilidade, mas alertas de negócio monitoram picos de
  `429`, `401` e falhas de checkout separadamente.

## Regras de gravação e alerta

As regras vivem em `deploy/observability/prometheus-rules.yaml` (`PrometheusRule`
para o Prometheus Operator) e são renderizadas para o cluster local em
`deploy/observability/prometheus-rules-local.yaml` via `make observability-rules`.
O CI falha se o arquivo renderizado estiver desatualizado.

### Métricas de orçamento (recording rules)

| Métrica | Definição |
|---|---|
| `commerce_api:slo_availability_ratio_5m` / `_1h` / `_6h` | Proporção de requisições não-5xx nas janelas |
| `commerce_api:slo_latency_p95_5m` | p95 de latência HTTP (5 min) |
| `commerce_api:slo_error_budget_burn_5m` / `_1h` / `_6h` | `(1 - disponibilidade) / 0,001` nas janelas |

### Alertas multi-janela (burn rate)

| Alerta | Condição | Severidade | Ação |
|---|---|---|---|
| `CommerceApiSLOFastBurn` | burn > 14,4x em 5m **e** 1h por 2m | critical | Página imediata; seguir runbook |
| `CommerceApiSLOSlowBurn` | burn > 6x em 1h **e** 6h por 15m | warning | Ticket/plantão; investigar tendência |
| `CommerceApiSLOLatencyBreach` | p95 > 500 ms por 10m | warning | Revisar dependências e capacity |

Os alertas operacionais complementares (pods/readiness, worker, 5xx, pool de
banco, checkout, webhooks, outbox, migração, backup pgBackRest e “pedidos sem
pagamento”) continuam ativos; cada um aponta para uma âncora de
[`RUNBOOKS.md`](RUNBOOKS.md). A disponibilidade dos backups (RPO ≤ 1 min via
WAL contínuo, full semanal e diff diário) é tratada como objetivo operacional
com alertas próprios, revisada junto aos SLOs.

## Política de orçamento de erro

1. **Burn rate > 14,4x (critical)**: congelar promoções e deploys não
   emergenciais até o alerta cessar; priorizar mitigação (rollback, scale,
   feature flag) sobre causa raiz.
2. **Orçamento mensal esgotado**: apenas correções de confiabilidade/segurança
   entram em produção até o SLO voltar a ficar dentro da meta em 7 dias
   consecutivos; revisão de postura em revisão pós-incidente.
3. **Slow burn (6x)**: abrir item de confiabilidade no próximo ciclo, com
   investigação de tendência (latência, erros de dependência, capacidade).
4. **Exceções**: janelas de manutenção planejadas documentadas em
   `CHANGE_MANAGEMENT.md` podem ser excluídas do cálculo por anotação no
   Prometheus; nunca silencie alertas sem registro.

## Revisão

- Revisão trimestral dos SLOs com dados reais de tráfego e custo de erro.
- Mudanças de SLO exigem atualização deste documento, das regras e do
  `CHANGELOG.md`.
- Dashboards: `deploy/observability/grafana-dashboard.json` inclui os painéis
  de SLO (disponibilidade 1h, burn rate 1h, p95 e taxa de falha de checkout).
