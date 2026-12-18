# ADR 0002 — Outbox transacional

## Contexto

E-mails de verificação/reset e efeitos assíncronos não podem ser perdidos se o
processo cair entre o commit e o envio, nem enviados se a transação sofrer
rollback. Um broker externo adicionaria infraestrutura e consistência
eventual no ponto de escrita.

## Decisão

- Persistir a intenção em `outbox_messages` na **mesma transação** do token/
  mudança de estado (`app/services/outbox.py`).
- Worker separado (`app/worker.py`) reivindica lotes com `FOR UPDATE SKIP
  LOCKED`, entrega com retry exponencial (`min(2^attempts, 300)` s) e marca
  `failed` (dead-letter) ao esgotar `max_attempts`.
- Visibility timeout devolve mensagens presas em `processing` para `pending`.
- Entrega é **at-least-once**; consumidores devem ser idempotentes.
- Administração: `GET /api/v1/admin/outbox/dead-letters` e
  `POST .../{id}/retry` (recoloca em `pending`, zera tentativas, audita a ação).
- `EMAIL_DELIVERY=sync` em local/testes envia na requisição.

## Consequências

- Nenhuma perda de e-mail em crash/rollback; pico de falha de SMTP não quebra
  cadastro/reset.
- Latência de entrega depende do poll do worker (ou entrega síncrona em
  desenvolvimento).
- Monitoramento via `commerce_outbox_messages_total{result="failed"}` e alerta
  `CommerceApiOutboxDeadLetters`.
