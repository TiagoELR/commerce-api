# Testes de carga

Os cenários usam **k6** (Apache-2.0), executado localmente ou pela imagem
oficial `grafana/k6:2.4.0` via Docker. Nenhuma ferramenta com restrição
comercial é necessária.

O wrapper `load/run.sh` usa o binário `k6` se estiver no `PATH`; caso contrário,
sobe o container oficial com o diretório `load/` montado em modo somente
leitura. Ele repassa as variáveis dos cenários (`BASE_URL`, `HOST_HEADER`,
`WEBHOOK_SECRET`, `LOAD_*`, `VUS`, `DURATION`, `INITIAL_STOCK`, `RACE_USERS`,
`RUN_ID`).

## Cenários

| Cenário | Arquivo | O que valida | Principais thresholds |
|---|---|---|---|
| Login / Argon2 | `load/scenarios/login.js` | `POST /auth/login` com usuários verificados; mede custo de Argon2id sob concorrência | checks > 99%, falhas HTTP < 1%, p95 < 1,5 s, p99 < 3 s |
| Checkout quente | `load/scenarios/checkout-hot.js` | Muitos usuários adicionando ao carrinho e fechando pedidos no mesmo produto/cupom | zero falhas de checkout, `stock >= 0`, estoque decrementado, cupom dentro de `max_uses`, pedido p95 < 1,5 s e p99 < 3 s |
| Corrida de checkout | `load/scenarios/checkout-race.js` | N usuários com carrinhos prontos disputando 1 unidade de estoque e 1 uso de cupom | exatamente 1 sucesso, N-1 conflitos esperados (`INSUFFICIENT_STOCK` 409 ou `COUPON_EXHAUSTED` 422), zero 5xx, estoque final 0 e cupom usado 1 vez |
| Webhooks duplicados | `load/scenarios/webhooks-concurrent.js` | N entregas concorrentes do mesmo `payment.succeeded` assinado com HMAC | exatamente 1 `processed`, N-1 `ignored (duplicate event)`, zero inesperados, pedido `paid` com `paid_at` e estoque decrementado uma única vez |
| Smoke SLO | `load/scenarios/smoke.js` | Health, catálogo e listagem de produtos com 2 VUs | checks > 99%, falhas HTTP < 1%, p95 < 500 ms, p99 < 1 s |

Cada execução cria produto/cupom próprios com um `RUN_ID` único (ou gerado a
partir do timestamp), limpa os carrinhos dos usuários de carga no `setup` e
valida as invariantes no `teardown`. Assim, uma execução não contamina a
seguinte mesmo quando usuários perdem uma corrida e ficam com carrinho ativo.

### Parâmetros

| Variável | Padrão | Uso |
|---|---|---|
| `BASE_URL` | k6 local: `http://127.0.0.1:8000`; Docker: `http://host.docker.internal:8000` | URL da API |
| `HOST_HEADER` | `127.0.0.1` apenas no modo Docker local | Cabeçalho `Host` para satisfazer o `ALLOWED_HOSTS` local |
| `LOAD_USERS` | `30` | Quantidade de clientes semeada (`load-user-001` … `load-user-030@load.example.com`) |
| `LOAD_PASSWORD` | `Load-Test-Password-123` | Senha dos usuários de carga |
| `LOAD_ADMIN_EMAIL` | `load-admin@load.example.com` | Administrador dedicado criado pelo seed |
| `WEBHOOK_SECRET` | — | Mesmo `PAYMENT_WEBHOOK_SECRET` da API (obrigatório no cenário de webhooks) |
| `VUS` | login `3`, checkout quente `8`, webhooks `20` | Usuários virtuais |
| `DURATION` | `15s` | Duração dos cenários contínuos |
| `INITIAL_STOCK` | `20000` | Estoque inicial do produto do checkout quente (também é o `max_uses` do cupom) |
| `RACE_USERS` | `10` | Participantes da corrida de checkout |
| `RUN_ID` | gerado | Identificador único para SKU/cupom/evento |

> Os cenários criam produtos, cupons, pedidos e webhooks. Use somente ambientes
> locais ou de staging dedicados. `scripts/seed_load.py` recusa rodar com
> `ENVIRONMENT=production` (a menos que `--allow-production` seja passado
> explicitamente, o que não é recomendado).

## Preparação do ambiente

### 1. Subir a API

Com Docker Compose:

```bash
docker compose up --build -d
```

Com o cluster Kubernetes local (Docker Desktop):

```bash
make k8s-deploy
make k8s-forward          # terminal separado; expõe :8000 e :8080
```

O `make k8s-deploy` recompila a imagem `commerce-api:local`, aplica o overlay e
faz `rollout restart` da API e do worker para garantir que a imagem nova seja
usada mesmo com a mesma tag.

### 2. Semear usuários de carga

O seed grava diretamente no banco de dados de destino (usa `DATABASE_URL` do
ambiente ou do `.env`):

```bash
# Docker Compose / Postgres em localhost:5432
.venv/bin/python scripts/seed_load.py --users 30

# Cluster local: port-forward temporário do Postgres
kubectl -n commerce port-forward svc/postgres 15432:5432 &
PF_PID=$!
DATABASE_URL='postgresql+asyncpg://commerce:commerce@127.0.0.1:15432/commerce' \
  .venv/bin/python scripts/seed_load.py --users 30
kill "$PF_PID"
```

Com `uv` disponível, `make load-seed` executa o mesmo script. O seed é
idempotente: cria ou atualiza os usuários, marca-os como verificados e garante
o administrador de carga. Ele imprime um JSON com o alvo e os e-mails criados.

> O domínio `load.example.com` é usado porque validadores de e-mail rejeitam
> domínios reservados como `.local`.

### 3. Obter o segredo de webhook (somente ambiente local)

```bash
export WEBHOOK_SECRET="$(kubectl -n commerce get secret commerce-api-secrets \
  -o jsonpath='{.data.PAYMENT_WEBHOOK_SECRET}' | base64 -d)"
```

Nunca versione esse valor; em staging use o segredo do cofre/secret manager.

## Execução

```bash
# smoke rápido
VUS=1 DURATION=2s ./load/run.sh scenarios/login.js

# cenários completos (também disponíveis via make load-*)
./load/run.sh scenarios/login.js
./load/run.sh scenarios/checkout-hot.js
./load/run.sh scenarios/checkout-race.js
WEBHOOK_SECRET="$WEBHOOK_SECRET" ./load/run.sh scenarios/webhooks-concurrent.js

# smoke com thresholds de SLO (não requer seed de usuários)
make load-smoke
```

Via Makefile:

```bash
make load-login
make load-checkout-hot
make load-checkout-race
WEBHOOK_SECRET="$WEBHOOK_SECRET" make load-webhooks
make load-smoke
WEBHOOK_SECRET="$WEBHOOK_SECRET" make load-all
```

Para staging/produção controlada, aponte `BASE_URL` para o host público (sem
`HOST_HEADER`) e use uma quantidade de VUs compatível com as réplicas do
ambiente. Exemplo:

```bash
BASE_URL=https://api.staging.example.com VUS=12 DURATION=30s \
  ./load/run.sh scenarios/checkout-hot.js
```

## Isolamento de rate limit

Os endpoints de autenticação têm rate limit por IP (login 10/min). Os scripts
usam identidades sintéticas da faixa de benchmark `198.18.0.0/15` (RFC 2544) em
`X-Forwarded-For`: cada VU/iteração do login varia o IP, e os logins de `setup`
variam por execução. Isso evita que o próprio teste seja limitado e permite
medir a capacidade real de Argon2 e checkout.

Isso só funciona quando a API confia no proxy que envia `X-Forwarded-For`
(`FORWARDED_ALLOW_IPS=*` no overlay local). Em produção, configure
`FORWARDED_ALLOW_IPS` apenas com os IPs do ingress e nunca use `*`; o rate limit
continua efetivo para clientes reais. O teste não desativa o rate limit da
aplicação.

## Resultados locais de referência

Execução em 2026-12-16 contra o cluster Kubernetes local (Docker Desktop) com
**1 réplica da API** (limites `1 CPU / 512Mi`), Postgres `500m / 512Mi` e Redis
`250m / 192Mi`, usando a imagem do código com as correções de concorrência da
Fase 6 e o k6 `v2.4.0`:

| Cenário | Execuções | Throughput | Latência | Invariantes / erros |
|---|---|---|---|---|
| Login (3 VUs, 15 s) | 43 logins | 2,70 logins/s | p95 1,33 s, p99 1,39 s | 100% checks, 0% falhas HTTP |
| Checkout quente (8 VUs, 15 s) | 262 pedidos | 14,08 pedidos/s | checkout p95 480 ms, p99 642 ms | 0 falhas, 792/792 checks, estoque final 19.738 (20.000 − 262), cupom 262 usos |
| Corrida de checkout (10 usuários) | 10 checkouts concorrentes | — | iteração p95 ~226 ms (inclui setup/teardown) | 1 sucesso, 9 conflitos `INSUFFICIENT_STOCK`, 0 inesperados, estoque 0, cupom 1 uso |
| Webhooks duplicados (20 VUs) | 20 entregas do mesmo evento | — | HTTP p95 358 ms (inclui setup/teardown) | 1 processado, 19 duplicados, 0 inesperados, pedido `paid`, estoque final 1 |

Notas de leitura:

- O login é limitado por CPU por causa do Argon2id (`memory_cost=64 MiB`,
  `time_cost=3`); com 4 VUs na mesma réplica de 1 CPU o p95 local subiu para
  ~1,8 s. O padrão de 3 VUs mantém o threshold local com margem; em staging com
  mais réplicas, aumente `VUS` gradualmente e monitore CPU/memória e p95.
- O checkout quente local ficou abaixo de 1 s no p95, mas o objetivo de
  produção para checkout é mais agressivo (< 800 ms). Use os números locais
  como linha de base de regressão, não como capacidade de produção.
- Os tetos de estoque e cupom são validados por asserções do `teardown`; uma
  regressão de overselling ou de dupla aplicação de cupom faz o k6 falhar o
  threshold e o comando retornar código diferente de zero.

## Interpretação e troubleshooting

- **Falha de `setup` com 409/429**: verifique se o seed foi executado no mesmo
  banco da API, se `LOAD_USERS`/`LOAD_PASSWORD` são iguais aos do seed e se o
  rate limit de login não foi atingido por execuções manuais repetidas no
  mesmo IP.
- **`Invalid host header` no Docker local**: o wrapper define
  `HOST_HEADER=127.0.0.1`; se sobrescrever `BASE_URL` para
  `host.docker.internal`, defina também `HOST_HEADER` ou use um host permitido
  em `ALLOWED_HOSTS`.
- **k6 não encontrado**: o wrapper cai para `docker run grafana/k6:2.4.0`;
  Docker precisa estar disponível e conseguir baixar a imagem.
- **Webhook retorna 401/400**: `WEBHOOK_SECRET` não confere com
  `PAYMENT_WEBHOOK_SECRET` da API ou o payload assinado foi alterado.
- **Lixo de teste no banco**: os dados de carga ficam no ambiente alvo;
  recrie o banco local ou use um banco dedicado para testes de carga. O
  `CronJob`/`make cleanup` ajuda com retenção, mas não remove produtos/pedidos
  criados pelos cenários.
