# Runbooks de alertas

Cada alerta de `deploy/observability/prometheus-rules.yaml` aponta para uma
âncora deste documento (`runbook_url`). Comece sempre pelos sinais básicos:

```bash
kubectl -n commerce get pods,deploy,jobs,hpa
kubectl -n commerce logs deploy/commerce-api --tail=200
kubectl -n commerce logs deploy/commerce-worker --tail=200
curl -fsS localhost:8000/health/ready | jq
curl -fsS localhost:8000/metrics | grep -E 'commerce_|http_requests_total' | head -50
```

No cluster local, `make cluster-forward` expõe Prometheus (`:9090`), Grafana
(`:3000`), Alertmanager (`:9093`), Tempo (`:3200`), Loki (`:3100`) e Mailpit
(`:8025`). Em produção, use o Grafana/Prometheus do provedor e os links de
trace/log correlacionados por `trace_id`.

## CommerceApiSLOFastBurn

**Significado**: o orçamento de erro de disponibilidade (99,9%) está queimando
> 14,4x nas janelas de 5 min e 1 h. Há impacto visível em usuários.

1. Abra o dashboard **Commerce API** e identifique a rota/status dominante em
   `HTTP requests by status` e `5xx error ratio`.
2. Verifique se o problema coincide com um deploy recente:
   `kubectl -n commerce rollout history deploy/commerce-api`.
3. Se o deploy for a causa provável, faça rollback imediato:
   `kubectl -n commerce rollout undo deploy/commerce-api` (ou reverta o commit
   de promoção no GitOps — ver [`CHANGE_MANAGEMENT.md`](CHANGE_MANAGEMENT.md)).
4. Confira dependências: `/health/ready` (Postgres/Redis), `Database pool`,
   logs de exceção não tratada e alertas de webhook/outbox correlatos.
5. Se o tráfego for legítimo e houver capacidade, escale o HPA ou aumente
   `replicas` temporariamente; se for abuso, bloqueie no ingress/WAF.
6. Registre início/fim e causa provável no canal de incidentes e abra
   postmortem em até 2 dias úteis.

## CommerceApiSLOSlowBurn

**Significado**: taxa de erro elevada de forma sustentada (6x em 1h e 6h), sem
necessariamente página imediata. Evita que um erro crônico consuma o orçamento.

1. Compare `5xx error ratio` por rota e por `status` no Grafana (1h/6h).
2. Procure deploys, mudanças de configuração ou aumento de tráfego nas últimas
   24 h; verifique `CHANGELOG.md` e histórico do Argo CD.
3. Investigue dependências degradadas: latência de banco, timeout do provedor
   de pagamento, SMTP/circuit breaker, Redis (rate limit/denylist).
4. Abra um ticket de confiabilidade com o gráfico e a rota afetada; não é
   necessário rollback de emergência se não houver piora rápida.
5. Se evoluir para `CommerceApiSLOFastBurn`, siga o runbook crítico.

## CommerceApiSLOLatencyBreach

**Significado**: p95 acima de 500 ms por 10 minutos.

1. No dashboard, veja `Latency` por rota e se o pico é em leitura, checkout ou
   webhook.
2. Verifique `Database pool` (checked_out/size/overflow), slow queries e
   saturação de CPU/memória dos pods (`kubectl top pods -n commerce`).
3. Cheque timeouts e circuit breaker de SMTP/pagamento e latência do Redis;
   picos de checkout podem refletir lock de estoque ou dependência externa.
4. Ações: escale réplicas/HPA, adicione índice/migração se houver query lenta
   recorrente, reduza `OTEL_TRACES_SAMPLE_RATIO` se o exportador estiver
   degradando o processo e aplique rate limit mais restrito se for abuso.
5. Confirme recuperação no painel e nos thresholds do k6 smoke em staging.

## CommerceApiDown

**Significado**: o Prometheus não consegue fazer scrape de uma instância por
2 minutos.

1. `kubectl -n commerce get pods -l app.kubernetes.io/name=commerce-api` e
   `kubectl -n commerce describe pod <pod>` — veja eventos, OOMKilled,
   CrashLoopBackOff, readiness e imagem.
2. Verifique se o Pod está pronto e se `/health/ready` responde localmente:
   `kubectl -n commerce port-forward svc/commerce-api 8000:80`.
3. Cheque `NetworkPolicy` (porta 8000 para o namespace `observability`),
   `ServiceMonitor`/anotações de scrape e se o Prometheus está saudável.
4. Se apenas uma réplica caiu, remova o pod para recriação; se todas caíram,
   valide segredos/ConfigMap e faça rollback da última mudança.
5. Em caso de indisponibilidade total do Postgres, priorize restaurar o banco
   (ver [`BACKUP.md`](BACKUP.md)) antes de reiniciar a API em loop.

## CommerceApiHigh5xxRate

**Significado**: mais de 1% das requisições retornam 5xx por 5 minutos.

1. Acesse os logs JSON da API e filtre `level=error`/`exception` no Loki; use o
   `trace_id` para abrir o trace no Tempo e localizar o span de SQL/HTTP.
2. Verifique se o erro é `DATABASE_UNAVAILABLE`, `PAYMENT_PROVIDER_ERROR`,
   `RATE_LIMIT_UNAVAILABLE` (Redis fora em rota sensível) ou exceção não
   tratada.
3. Se começou após deploy, rollback; se for dependência externa, verifique
   circuit breaker/timeout e acione o provedor.
4. Confirme que erros 5xx estão caindo e que o alerta de burn rate normalizou.
5. Abra postmortem se o impacto durou mais de 5 minutos ou atingiu checkout.

## CommerceApiLatencyP95High

**Significado**: p95 acima de 1 s por 10 minutos (alerta operacional anterior
ao SLO de 500 ms).

1. Compare rotas lentas em `HTTP requests by status`/`Latency` e verifique
   pool de banco e CPU dos pods.
2. Procure picos de checkout (locks de estoque/cupom), login (Argon2 sob carga)
   ou exportação OTel bloqueada; revise `OTEL_EXPORTER_TIMEOUT_SECONDS`.
3. Verifique volume de requisições e `429`/`FORWARDED_ALLOW_IPS` (um IP de
   ingress mal configurado faz todos compartilharem o mesmo bucket).
4. Escale horizontalmente ou ajuste recursos/limites; se persistir, abra
   investigação de query lenta e índices.

## CommerceApiDBPoolSaturated

**Significado**: conexões `checked_out` acima de 80% do tamanho do pool por
10 minutos.

1. Compare `commerce_db_pool_connections{state=...}` por pod e o número de
   réplicas; confira `max_connections` do Postgres.
2. Procure queries lentas ou locks prolongados:
   `SELECT pid, state, wait_event_type, wait_event, query FROM pg_stat_activity WHERE datname='commerce';`
3. Verifique se há migração/backup ou pico de checkout; reduza tráfego via
   rate limit/feature flag se necessário.
4. Em produção com PgBouncer, valide `DEFAULT_POOL_SIZE`/pool mode e se a
   `DATABASE_URL` aponta para `pgbouncer:6432`. Em transaction pooling, confirme
   `DB_PREPARED_STATEMENT_CACHE_SIZE=0` na API (caches do SQLAlchemy e asyncpg
   desligados) e `MAX_PREPARED_STATEMENTS=0` no PgBouncer; caches ligados atrás
   do pooler causam erros intermitentes de prepared statement. Verifique também
   se `/etc/pgbouncer` e `/tmp` estão graváveis (`emptyDir`) e o volume do
   PgBouncer em `Ready`.
5. Ajuste `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` com cautela (pods × pool deve ficar
   abaixo de `max_connections`) e reinicie o rollout.

## CommerceApiDBPoolOverflow

**Significado**: há conexões de overflow em uso (pool primário esgotado) por
10 minutos.

1. Confirme se é tráfego real acima da capacidade ou vazamento de conexão
   (sessões abertas além do UoW).
2. Verifique queries lentas e tempo de checkout; se for pico, escale ou ative
   PgBouncer.
3. Aplicar o mesmo procedimento de `CommerceApiDBPoolSaturated` para alinhar
   `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` e `max_connections`.

## CommerceApiCheckoutFailureRate

**Significado**: mais de 20% das tentativas de checkout falham (excluindo
`success`) por 10 minutos.

1. No painel `Checkout outcomes`, veja a distribuição de `result` (ex.:
   `out_of_stock`, `payment_provider_error`, `cart_empty`, `coupon_*`,
   `rate_limited`).
2. Se predominar `payment_provider_error`, verifique status/latência do
   provedor e logs `payment_provider_timeout`/`circuit_breaker`.
3. Se predominar `out_of_stock`, valide estoque e possível corrida de compras;
   se `rate_limited`, verifique se um IP/proxy compartilha bucket ou se é abuso.
4. Se o erro surgiu após deploy, faça rollback e valide o fluxo de checkout em
   staging/load-smoke.
5. Confirme que `commerce_checkout_attempts_total{result="success"}` voltou a
   crescer e que não há pedidos presos em `pending_payment` inesperados.

## CommerceApiWebhookFailures

**Significado**: webhooks de pagamento rejeitados por assinatura inválida,
payload inválido, provedor desconhecido ou erro de provedor.

1. Identifique `provider` e `result` no alerta e nos logs
   (`payment_webhook_rejected`, `invalid_signature`, `payment_provider_error`).
2. Valide se `PAYMENT_WEBHOOK_SECRET` do Secret confere com o configurado no
   provedor e se o ingress preserva o corpo bruto/headers de assinatura.
3. Se for assinatura inválida generalizada, trate como possível ataque ou
   rotação de segredo e restrinja por IP do provedor no ingress/WAF.
4. Se for erro de provedor/timeout, verifique disponibilidade do provedor e
   reprocessamento de eventos (a deduplicação por `(provider, event_id)` é
   idempotente; reentregas seguras).
5. Para eventos válidos não aplicados, verifique `payment_events` e pedidos em
   `pending_payment`; siga `CommerceApiNoPaidOrders` se necessário.

## CommerceApiWebhookDeliveryFailures

**Significado**: mais de 20% das tentativas de entrega de webhooks de saída
terminaram em `retry` ou `failed` nos últimos 10 min.

1. Identifique `event`/`result` no painel “Webhook deliveries by event/result”
   e nos logs `outbox_delivery_failed`.
2. Causas comuns: endpoint do cliente fora/5xx, DNS/TLS, timeout
   (`WEBHOOK_TIMEOUT_SECONDS`), bloqueio de egress pela NetworkPolicy ou URL
   inválida após mudança.
3. Valide conectividade a partir do cluster e confirme que o destino responde
   2xx em menos de 5 s.
4. Se o destino estiver indisponível, o retry com backoff continua; após
   `WEBHOOK_MAX_ATTEMPTS` a mensagem vira dead-letter e pode ser reenviada em
   `POST /api/v1/admin/outbox/dead-letters/{id}/retry`.
5. Se a falha for generalizada e o destino for interno, verifique
   NetworkPolicy/ingress; se for externa, comunique o cliente e considere
   pausar o endpoint (`active=false`) para evitar acúmulo.

## CommerceApiWebhookDeliveryLatency

**Significado**: p95 da duração de entrega de webhooks acima de 5 s por 10 min
(o timeout padrão é 10 s).

1. Veja p50/p95 no painel “Webhook delivery latency” e correlacione com
   `CommerceApiWebhookDeliveryFailures`.
2. Endpoints lentos podem estar perto do timeout; se o cliente não conseguir
   responder em tempo, reduza o volume por evento ou ajuste
   `WEBHOOK_TIMEOUT_SECONDS` com cautela (o worker fica ocupado durante a
   chamada).
3. Verifique saturação de egress/DNS e latência de rede para o destino;
   compare com o p95 HTTP global.
4. Se a latência for causada por poucas tentativas presas, reinicie o worker e
   confirme que `commerce_outbox_backlog{status="processing"}` não cresce.
5. Se o destino for crônico, desative o endpoint ou reduza os eventos
   assinados até o cliente corrigir.

## CommerceApiOutboxDeadLetters

**Significado**: mensagens do outbox esgotaram tentativas (`status=failed`).

1. Liste via API admin (requer MFA se `ADMIN_MFA_REQUIRED=true`):
   `GET /api/v1/admin/outbox/dead-letters` e inspecione `topic`, `attempts`,
   `last_error` e `traceparent` (correlacione com o trace no Tempo).
2. Verifique a causa comum: SMTP fora/credenciais, circuit breaker aberto,
   endereço rejeitado ou template inválido. Em produção `EMAIL_BACKEND=smtp`
   com `SMTP_HOST` obrigatório.
3. Corrija a causa (ex.: segredo SMTP, liberar egress porta 587/1025), depois
   reprocesse:
   `POST /api/v1/admin/outbox/dead-letters/{id}/retry`.
   O retry trava a linha (`FOR UPDATE`), zera `attempts`, devolve a mensagem
   para `pending` e registra a auditoria `outbox.requeued` no mesmo commit; o
   worker a reivindica no próximo poll. Repetições concorrentes recebem `409
   OUTBOX_MESSAGE_NOT_FAILED`.
4. Se o volume for grande, avalie o impacto (e-mails de verificação/reset
   atrasados) e comunique o suporte; monitore `commerce_outbox_messages_total`.
5. Em caso de SMTP instável recorrente, valide throttle/timeout e o circuit
   breaker (`CIRCUIT_BREAKER_FAILURE_THRESHOLD`, `CIRCUIT_BREAKER_RECOVERY_SECONDS`).

## CommerceApiOutboxBacklog

**Significado**: `commerce_outbox_backlog{status="pending"}` acima de 50 por
15 min; o worker não está drenando na mesma taxa de enfileiramento.

1. Confirme que o worker está rodando e sendo scrapeado:
   `kubectl -n commerce get deploy commerce-worker` e
   `curl -fsS localhost:9100/metrics | grep commerce_outbox_backlog`.
2. Compare `pending` com `processing`: `processing` alto e estável sugere
   mensagens presas (worker travado/visibility timeout). O lease vence quando
   `available_at <= now` (sem espera duplicada); mensagens que já atingiram
   `max_attempts` viram `failed` automaticamente (poison-pill protection) e
   devem ser tratadas via `CommerceApiOutboxDeadLetters`. Caso contrário,
   aguarde o lease ou reinicie o worker com rollout.
3. Verifique logs `worker_batch_failed`/`outbox_delivery_failed`, latência de
   SMTP/webhooks e `CommerceApiWebhookDeliveryLatency`.
4. Se o volume for sazonal, escale as réplicas do worker ou reduza
   `OUTBOX_POLL_SECONDS`; o claim usa `FOR UPDATE SKIP LOCKED`, então múltiplas
   réplicas são seguras.
5. Após normalizar, confirme que `pending` volta a cair e que não há `failed`
   acumulando.

## CommerceApiMigrationFailed

**Significado**: o Job de migração (`commerce-api-migrate`) falhou.

1. Leia os logs do Job:
   `kubectl -n commerce logs job/commerce-api-migrate --tail=200`.
2. Causas comuns: `DATABASE_URL` inválido/segredo ausente, Postgres ainda não
   pronto, migração com lock longo, ou conflito de schema.
3. Se o deploy já aplicou a nova versão da API, faça rollback do rollout e do
   commit de promoção; **não** rode `alembic downgrade` sem backup verificado e
   janela ([`CHANGE_MANAGEMENT.md`](CHANGE_MANAGEMENT.md)).
4. Corrija a migração seguindo expand/contract e valide localmente com
   `alembic upgrade head && alembic check` em banco limpo.
5. Recrie o Job (`kubectl -n commerce delete job commerce-api-migrate`) e
   reaplique o overlay; confirme `kubectl wait --for=condition=complete`.

## CommerceApiNoPaidOrders

**Significado**: existem pedidos criados na última hora, mas nenhum
`commerce_orders_paid_total` incrementou.

1. Verifique se o provedor de pagamento está configurado e saudável
   (`GET /api/v1/payments/providers`) e se os webhooks chegam ao ingress
   (logs de acesso/`commerce_payment_webhooks_total`).
2. Cheque `PAYMENT_WEBHOOK_SECRET` e, se `CommerceApiWebhookFailures` estiver
   ativo, trate-o primeiro. Para reembolsos, acompanhe
   `commerce_payment_refunds_total{result=~"timeout|error|failed|pending"}`
   e eventos `payment.refunded`/`order.refunded` no outbox.
3. Inspecione pedidos recentes e `payment_events`:
   `SELECT status, count(*) FROM orders GROUP BY status;`
   e eventos `ignored`/`orphan` nos logs (`webhook_order_not_found`).
4. Se o provedor estiver fora, comunique o status; para `fake`, valide o
   endpoint de webhook e a assinatura.
5. Após corrigir, reexecute o smoke de checkout em staging (k6 smoke e testes
   de pedidos) antes de encerrar o incidente.

## CommerceApiPodNotReady

**Significado**: um pod `commerce-api-*` está com `Ready=false` há 5 minutos
(readiness probe falhando ou pod sem condições de servir).

1. Inspecione o pod:
   `kubectl -n commerce describe pod <pod>` e
   `kubectl -n commerce logs <pod> --tail=200`.
2. Causas comuns: `/health/ready` retornando 503 (Postgres/Redis fora),
   `CrashLoopBackOff` por configuração inválida (guardrails do `Settings`),
   imagem/tag incorreta, falta de memória ou NetworkPolicy bloqueando probes.
   Os endpoints `/health/live` e `/health/ready` são isentos do
   `ALLOWED_HOSTS` no middleware, então um `400 Invalid host` no log indica
   tráfego para outra rota, não para o probe.
3. Verifique dependências: `kubectl -n commerce get pods,svc,endpoints` e
   `kubectl -n commerce logs deploy/commerce-api --tail=100`.
4. Se o rollout novo causou o problema, faça rollback
   (`kubectl -n commerce rollout undo deployment/commerce-api`); se foi o
   cluster (nó/recursos), drene/escale conforme capacity.
5. Confirme recuperação com `kubectl -n commerce rollout status
   deployment/commerce-api` e `curl -fsS localhost:8000/health/ready`.

## CommerceWorkerDown

**Significado**: o Prometheus não consegue mais scrapear o `commerce-worker`
(`up{job="commerce-worker"} == 0`) há 2 minutos; e-mails/outbox e entregas de
webhooks de saída ficam parados.

1. Verifique o pod e os logs:
   `kubectl -n commerce get pods -l app.kubernetes.io/name=commerce-worker` e
   `kubectl -n commerce logs deploy/commerce-worker --tail=200`.
2. Confira `up{job="commerce-worker"}` no Prometheus e se a porta `9100` está
   respondendo (`kubectl -n commerce exec deploy/commerce-worker -- curl -fsS
   localhost:9100/metrics | head`).
3. Causas comuns: crash do worker (config/DB/Redis), imagem quebrada,
   NetworkPolicy bloqueando scrape do namespace `observability`, ou pod
   removido pelo HPA/rollout.
4. Se o pod estiver rodando mas sem métricas, verifique se a label
   `app.kubernetes.io/name=commerce-worker` e a porta do container continuam
   corretas (o scrape depende delas).
5. Após corrigir, confirme que `commerce_outbox_backlog` cai e que
   `commerce_outbox_messages_total{result="sent"}` volta a crescer. Mensagens
   pendentes não são perdidas; um lote manual pode ser drenado com
   `python -m app.worker --once`.

## CommerceBackupJobFailed

**Significado**: um Job `pgbackrest-full`, `pgbackrest-diff` ou
`pgbackrest-check` terminou com falha (`kube_job_status_failed > 0`).

1. Identifique o Job e leia os logs:
   `kubectl -n commerce get jobs | grep pgbackrest` e
   `kubectl -n commerce logs job/<job> --tail=200`.
2. Verifique o estado da stanza e do arquivamento de WAL:
   `make backup-info` e
   `SELECT archived_count, failed_count, last_failed_wal FROM pg_stat_archiver;`.
3. Causas comuns: repositório S3 inacessível/credenciais expiradas, PVC do
   repositório cheio, cifra/`repo1-s3-uri-style` inválidos (aceitos:
   `repo1-cipher-type=none|aes-256-cbc`, `repo1-s3-uri-style=host|path`), ou
   WAL ausente/quebrado no `check`.
4. Se for o `check` e houver backup íntegro, rode `make backup-full` para uma
   nova base e depois `make backup-check`; se o repositório estiver corrompido,
   siga o procedimento de restore para uma instância nova
   ([`BACKUP.md`](BACKUP.md)).
5. Recrie o Job manualmente (`kubectl -n commerce create job
   --from=cronjob/<cronjob> <nome>`), valide sucesso e registre o incidente.

## CommerceBackupFullStale

**Significado**: não há backup **full** bem-sucedido do `pgbackrest-full` há
mais de 8 dias (a agenda é semanal aos domingos 02:00 UTC).

1. Verifique os CronJobs e Jobs recentes:
   `kubectl -n commerce get cronjob,jobs | grep pgbackrest` e
   `kubectl -n commerce describe cronjob pgbackrest-full`.
2. Cheque `lastScheduleTime`/`lastSuccessfulTime`, a suspensão do CronJob
   (`spec.suspend`), e eventos do namespace.
3. Se o Job falhou, trate `CommerceBackupJobFailed` primeiro. Se nunca rodou,
   valide o bootstrap da stanza (`make backup-bootstrap` / Job
   `pgbackrest-stanza-create` do Argo CD).
4. Rode um backup completo sob demanda (`make backup-full` ou
   `kubectl -n commerce create job --from=cronjob/pgbackrest-full
   pgbackrest-full-manual`), aguarde conclusão e confirme `status: ok` em
   `make backup-info`. Enquanto não houver full recente, evite mudanças de
   schema e considere um restore drill.
5. Revise alertas de `CommerceBackupDiffStale`/`CommerceBackupJobFailed` e o
   espaço do repositório (`df -h` no PVC local ou métricas do bucket).

## CommerceBackupDiffStale

**Significado**: não há backup **diferencial** bem-sucedido do
`pgbackrest-diff` há mais de 50 horas (roda de segunda a sábado às 02:30 UTC;
o domingo é coberto pelo full, logo o intervalo normal chega a ~48 h).

1. Verifique `kubectl -n commerce get cronjob pgbackrest-diff -o yaml` e Jobs
   recentes; confirme se o CronJob está ativo e não suspenso.
2. Se os diffs falharam, siga `CommerceBackupJobFailed`. Se o repositório
   estourou a retenção (`repo1-retention-diff=7`, produção 14), um diff pode
   falhar por não encontrar o full base — confirme `make backup-info`.
3. Dispare um diff manual (`make backup-diff` ou
   `kubectl -n commerce create job --from=cronjob/pgbackrest-diff
   pgbackrest-diff-manual`) e valide a conclusão.
4. Se o horário do CronJob coincidir com janela de manutenção, reagende-a ou
   documente a exceção; o alerta espera 30 min após o limite de 50 h.

## BlackboxExporterDown

**Significado**: o Prometheus não consegue fazer scrape do `blackbox-exporter`
por 2 minutos; probes de endpoint e de expiração de certificado ficam sem dado.

1. Verifique o pod e logs:
   `kubectl -n observability get pods,svc -l app.kubernetes.io/name=blackbox-exporter`
   e `kubectl -n observability logs deploy/blackbox-exporter --tail=200`.
2. Confirme `up{job="blackbox"}` no Prometheus e que o ConfigMap
   `blackbox-exporter-config` monta um YAML válido.
3. Cheque a NetworkPolicy `blackbox-exporter` (ingress do namespace
   `observability` na porta `9115`) e se o Service `blackbox-exporter:9115`
   tem endpoints.
4. Após corrigir, valide `curl -fsS localhost:9090/api/v1/targets` e force um
   probe manual: `curl -fsS 'http://localhost:9115/probe?target=https%3A%2F%2Fapi.localhost%2Fhealth%2Fready&module=https_cert_local'`.

## CommerceApiEndpointProbeFailed

**Significado**: um alvo do `blackbox-exporter` (`probe_success == 0`, job
`blackbox`) falhou por 2 minutos; pode ser a API interna ou o endpoint HTTPS
público.

1. Identifique o alvo e o módulo nos labels (`instance`, `module`, `service`)
   no Prometheus/Grafana e consulte `probe_http_status_code` e
   `probe_duration_seconds` da mesma série.
2. Probe manual a partir do cluster:
   `kubectl -n observability exec deploy/blackbox-exporter -- wget -qO- 'http://localhost:9115/probe?target=<url>&module=<module>'`.
3. Se o alvo for interno (`commerce-api:80/health/ready`), verifique pods,
   Service/Endpoints, probes e `/health/ready` (Postgres/Redis). Se for o
   ingress HTTPS, verifique Ingress, Secret TLS, DNS e a NetworkPolicy do
   blackbox para `ingress-nginx:443`.
4. Compare com `CommerceApiDown`/`CommerceApiPodNotReady` e com o tráfego real
   no ingress; se apenas o probe falhar, valide `Host`/SNI do módulo
   (`https_cert_local` usa `api.localhost`; produção usa `https_cert`).

## CommerceApiTlsCertificateExpiring

**Significado**: o certificado do endpoint HTTPS público expira em menos de 14
dias (aviso; mais de 3 dias).

1. Confirme o alvo e o valor restante:
   `probe_ssl_earliest_cert_expiry{job="blackbox"} - time()`.
2. Verifique a emissão/renovação no cert-manager
   (`kubectl get certificate,order,challenge -A`) ou no provedor de TLS.
3. Inspecione o certificado servido:
   `openssl s_client -connect api.your-domain.com:443 -servername api.your-domain.com </dev/null 2>/dev/null | openssl x509 -noout -dates -subject`.
4. Se a renovação automática falhou, force reemissão, valide o novo Secret
   `commerce-api-tls` e acompanhe `CommerceApiTlsCertificateCritical`.

## CommerceApiTlsCertificateCritical

**Significado**: o certificado do endpoint HTTPS público expira em menos de 3
dias; risco iminente de indisponibilidade para clientes.

1. Trate imediatamente como incidente crítico e acione o responsável por TLS.
2. Se a renovação automática estiver quebrada, emita/instale um certificado de
   emergência no Secret `commerce-api-tls` do namespace `commerce` (ou troque
   o `certificateRef` no ingress) e confirme que o nginx recarregou.
3. Valide com `openssl s_client` (data `notAfter` futura) e
   `probe_ssl_earliest_cert_expiry`; confirme `probe_success == 1`.
4. Registre a causa (ACME/HTTP-01 bloqueado, DNS errado, secret expirado) e
   corrija o processo de renovação.

## CommerceApiWorkerBatchFailed

**Significado**: o Loki recebeu `worker_batch_failed` do `commerce-worker`
(alerta avaliado pelo ruler do Loki) nos últimos 5 minutos; um lote do outbox
não pôde ser processado.

1. Leia os logs do worker com contexto:
   `kubectl -n commerce logs deploy/commerce-worker --tail=300 | grep -C 3 worker_batch_failed`.
2. Verifique disponibilidade de Postgres/Redis, locks/lease do outbox e erros
   de entrega SMTP/webhook; compare com `CommerceApiOutboxBacklog`,
   `CommerceApiOutboxDeadLetters` e `CommerceWorkerDown`.
3. Se o lote falhou por dados envenenados, inspecione `outbox_messages` em
   `processing`/`failed` e reprocesse dead-letters pela API admin após
   corrigir a causa.
4. Confirme recuperação com `commerce_outbox_messages_total{result="sent"}`
   crescendo e ausência de novos eventos `worker_batch_failed`.

## CommerceApiUnhandledException

**Significado**: o Loki recebeu `unhandled_exception` da `commerce-api`; houve
erro 500 não tratado em alguma rota.

1. Correlacione `trace_id` do log com o Tempo/Grafana e identifique rota,
   status e stack trace nos logs.
2. Reproduza ou inspecione dependências (banco, Redis, provedor de pagamento,
   SMTP) e verifique se houve deploy recente
   (`kubectl -n commerce rollout history deploy/commerce-api`).
3. Se o erro veio de uma mudança recente, faça rollback; se for dado/condição
   de entrada, corrija a validação e adicione teste de regressão.
4. Acompanhe `CommerceApiHigh5xxRate`/SLO e confirme que novos
   `unhandled_exception` não aparecem.

## CommerceApiPaymentProviderErrors

**Significado**: logs de erro/timeout ao criar, cancelar ou interpretar
pagamentos no provedor (`payment_provider_*`, `payment_cancel_*`,
`late_payment_refund_unsupported`).

1. Identifique o provider e o evento nos logs:
   `kubectl -n commerce logs deploy/commerce-api --tail=300 | grep -E 'payment_(provider|cancel)|late_payment_refund_unsupported'`.
2. Verifique conectividade/credenciais do provedor (`PAYMENT_PROVIDER`,
   `PAYMENT_PROVIDER_OPTIONS`), timeout e status do provedor externo.
3. Compare com `CommerceApiWebhookFailures`, `CommerceApiCheckoutFailureRate`
   e `CommerceApiNoPaidOrders`; se houver pedidos presos, use a auditoria
   admin para reconciliar status.
4. Se o provedor estiver instável, considere pausar checkout/circuit breaker
   operacional e comunique; após normalizar, valide novo checkout ponta a
   ponta.

## CommerceApiRefundErrors

**Significado**: logs `payment_refund_timeout` ou `payment_refund_failed`; um
reembolso pode ter ficado `pending`/`failed`.

1. Localize o `reference`/pedido nos logs e confira
   `GET /api/v1/admin/orders/{id}/refunds` e a tabela `refunds`.
2. Verifique status do provedor e idempotência (`idempotency_key`); não dispare
   um segundo reembolso manual sem confirmar que o primeiro não foi capturado.
3. Reexecute a reconciliação/reembolso pela API admin com a mesma chave de
   idempotência quando aplicável e valide o evento
   `payment.refunded`/`order.refunded` no outbox.
4. Registre o incidente e acompanhe novos logs de refund.

## CommerceApiRefreshTokenReuse

**Significado**: um refresh token já revogado foi reutilizado
(`refresh_token_reuse_detected`); a família foi revogada automaticamente, mas o
evento pode indicar roubo de token ou bug de cliente.

1. Identifique `user_id` e `family_id` no log e verifique sessões/refresh
   tokens ativos do usuário.
2. Confirme que a família foi revogada e que outros tokens do usuário não
   foram comprometidos; se necessário, revogue todas as sessões e solicite
   troca de senha.
3. Avalie origem/IP/user-agent e rate limit; bloqueie abusadores no
   ingress/WAF se houver padrão coordenado.
4. Não reative a família revogada; oriente o cliente a autenticar novamente e
   monitore novos eventos.

## CommerceApiOutboxDeliveryFailedLogs

**Significado**: mais de 10 logs `outbox_delivery_failed` em 10 minutos
(por tópico); entregas de e-mail/webhook estão falhando repetidamente.

1. Inspecione os logs do worker e agrupe por `topic`/`error` (os logs carregam
   `trace_id`/`span_id` para abrir a entrega no Tempo):
   `kubectl -n commerce logs deploy/commerce-worker --tail=300 | grep outbox_delivery_failed`.
2. Verifique destinos (SMTP/Mailpit em local, endpoints de webhook), DNS,
   timeout, certificado TLS e circuit breaker; compare com
   `CommerceApiOutboxDeadLetters`, `CommerceApiOutboxBacklog` e
   `CommerceApiWebhookDeliveryFailures`.
3. Corrija a causa (credenciais SMTP, URL/segredo do endpoint, conectividade) e
   reprocesse dead-letters pela API admin se necessário.
4. Confirme `commerce_outbox_messages_total{result="sent"}` voltando a subir e
   ausência de novos picos no Loki.
