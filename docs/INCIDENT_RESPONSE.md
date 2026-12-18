# Resposta a incidentes

## Severidades

| Severidade | Critério | Resposta |
|---|---|---|
| **SEV1** | Indisponibilidade total da API/checkout, perda/corrupção de dados, vazamento de segredos/dados pessoais, alerta `CommerceApiSLOFastBurn` ou `CommerceApiDown` generalizado | Página imediata, incident commander nomeado, comunicação a cada 30 min, postmortem obrigatório |
| **SEV2** | Degradação relevante (5xx > 1%, latência alta sustentada, webhooks rejeitados, outbox em dead-letter, migração falha) sem indisponibilidade total | Plantão assume em 15 min, updates a cada 60 min, postmortem recomendado |
| **SEV3** | Alerta warning isolado, erro crônico de baixo impacto, capacidade apertada | Ticket no próximo dia útil, investigação em horário comercial |
| **SEV4** | Aviso interno sem impacto a usuários | Backlog |

## Fluxo

1. **Detecção**: alerta do Alertmanager (com `runbook_url`), dashboard Grafana,
   `load-smoke`/`restore-drill` agendados ou relato de suporte. O alerta deve
   ser acusado no canal de plantão.
2. **Triagem** (primeiros 5 min): confirme impacto, escopo, severidade e se há
   deploy/mudança recente. Abra o incidente no canal dedicado com horário,
   sintoma, sistemas afetados e link do dashboard.
3. **Mitigação antes de causa raiz**: siga o runbook correspondente em
   [`RUNBOOKS.md`](RUNBOOKS.md). Ações preferenciais:
   - rollback do rollout/commit de promoção (ver
     [`CHANGE_MANAGEMENT.md`](CHANGE_MANAGEMENT.md));
   - desativar feature flag (`FEATURE_FLAGS`) ou bloquear rota no ingress/WAF;
   - escalar réplicas/HPA ou ativar PgBouncer;
   - reprocessar outbox/dead-letters após corrigir a causa.
4. **Comunicação**: status simples (investigando / mitigado / monitorando /
   resolvido) para stakeholders e suporte; nunca inclua segredos, tokens,
   e-mails ou dados pessoais em canais de incidente.
5. **Encerramento**: confirme sinais normalizados (SLO, 5xx, checkout, pool,
   outbox, webhooks), registre linha do tempo e ações tomadas.
6. **Postmortem** (SEV1 em até 2 dias úteis, SEV2 em até 5): sem culpa, com
   linha do tempo, causa raiz, impacto quantificado (minutos, requisições,
   pedidos, orçamento de erro consumido), o que funcionou, o que falhou e ações
   com dono/prazo. Ações entram no backlog e no `CHANGELOG.md` quando entregues.

## Incidentes de segurança

- Presuma comprometimento e contenha primeiro: revogue/rotacione segredos
  (`SECRET_KEY`/`JWT_KEYS`, `PAYMENT_WEBHOOK_SECRET`, credenciais de banco/Redis,
  SMTP, tokens do CI/Argo CD), invalide sessões (denylist/refresh tokens),
  bloqueie IPs no ingress/WAF.
- Preserve evidências (logs no Loki, traces no Tempo, audit logs
  `GET /api/v1/admin/audit-logs`, eventos do cluster) antes de limpar.
- Avalie obrigações LGPD (ANPD/titulares) com jurídico/DPO; o endpoint
  `DELETE /api/v1/users/me` cobre solicitações individuais.
- Se houver imagem/artefato suspeito, bloqueie o registry/namespace via Kyverno
  e faça rollback para tag assinada verificada.
- Rotacione chaves com `kid` (ver [`SECURITY.md`](SECURITY.md)) e remova a chave
  antiga apenas após o TTL máximo dos tokens emitidos.

## Comunicação interna

- Canal: `#incidentes` (ou equivalente). Use thread única por incidente.
- Template de status:
  `[SEVx][EM ANDAMENTO] <título> — impacto: <quem/o quê>; mitigação: <ação>; próxima atualização: <hora>`.
- Alertas críticos do Alertmanager têm rota dedicada (`repeat_interval: 1h`);
  warnings seguem agrupados e com menor frequência
  (`deploy/k8s/examples/alertmanager-production.yaml`).

## Ferramentas de diagnóstico

```bash
# Estado dos workloads e eventos
kubectl -n commerce get pods,deploy,jobs,hpa,pdb
kubectl -n commerce describe pod <pod>
kubectl -n commerce logs deploy/commerce-api --tail=200

# Métricas e regras carregadas
curl -fsS localhost:9090/api/v1/rules | jq -r '.data.groups[] | [.name, (.rules|length)] | @tsv'
curl -fsS localhost:9090/api/v1/alerts | jq -r '.data.alerts[] | [.labels.alertname, .state] | @tsv'

# Trial correlacionado: use o trace_id dos logs no Grafana/Tempo ou Loki
curl -fsS 'localhost:3200/api/search?tags=service.name%3Dcommerce-api&limit=5'

# Outbox e webhooks (admin com MFA)
curl -fsS -H "Authorization: Bearer $ADMIN_TOKEN" \
  localhost:8000/api/v1/admin/outbox/dead-letters | jq
curl -fsS -H "Authorization: Bearer $ADMIN_TOKEN" \
  'localhost:8000/api/v1/admin/audit-logs?action=order.status_updated' | jq

# Backup e restore
make backup-info && make backup-check && make restore-drill
```
