.DEFAULT_GOAL := help
UV ?= uv
KUSTOMIZE ?= kustomize
KUBECONFORM ?= kubeconform
K8S_VERSION ?= 1.34.0

.PHONY: help install run worker cleanup test cov lint fmt type pre-commit ci migrate revision up down logs admin lock audit openapi openapi-check observability-rules rules-check k8s-forward k8s-deploy k8s-status k8s-validate k8s-config-check cluster-up cluster-status cluster-forward backup-bootstrap backup-full backup-diff backup-check backup-info restore-drill load-seed load-login load-checkout-hot load-checkout-race load-webhooks load-smoke load-all

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%-20s %s\n", $$1, $$2}'

install: ## Install package with dev dependencies from uv.lock
	$(UV) sync --frozen --extra dev

run: ## Run API with autoreload
	$(UV) run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

worker: ## Run the outbox worker (EMAIL_DELIVERY=outbox)
	$(UV) run python -m app.worker

cleanup: ## Apply retention (tokens, keys, carts, outbox)
	$(UV) run python -m app.cli cleanup

test: ## Run test suite (uses TEST_DATABASE_URL or commerce_test on :5432)
	$(UV) run pytest -q

cov: ## Run tests with coverage gate
	$(UV) run pytest -q --cov=app --cov-report=term-missing

lock: ## Regenerate uv.lock after changing dependencies
	$(UV) lock

audit: ## Audit installed dependencies for known vulnerabilities
	$(UV) run pip-audit --skip-editable --progress-spinner off

openapi: ## Regenerate docs/openapi.json snapshot
	$(UV) run python scripts/dump_openapi.py

openapi-check: ## Verify docs/openapi.json matches the application
	$(UV) run python scripts/dump_openapi.py --check

observability-rules: ## Render local Prometheus rules from the PrometheusRule CRD
	$(UV) run python scripts/render_prometheus_rules.py

rules-check: ## Verify rendered Prometheus rules are up to date
	$(UV) run python scripts/render_prometheus_rules.py
	git diff --exit-code deploy/observability/prometheus-rules-local.yaml

lint: ## Lint and format check
	$(UV) run ruff check . && $(UV) run ruff format --check .

fmt: ## Auto-fix lint and formatting
	$(UV) run ruff check --fix . && $(UV) run ruff format .

type: ## Static type check
	$(UV) run mypy app scripts tests

pre-commit: ## Install git hooks and run pre-commit on all files
	$(UV) run pre-commit install
	$(UV) run pre-commit run --all-files

ci: lint type cov openapi-check rules-check k8s-config-check ## Run CI quality checks locally (requires Postgres and kustomize)

migrate: ## Apply migrations
	alembic upgrade head

revision: ## Create migration (make revision m="message")
	alembic revision --autogenerate -m "$(m)"

up: ## Start local stack
	docker compose up --build -d

down: ## Stop local stack and remove volumes
	docker compose down -v

logs: ## Follow API logs
	docker compose logs -f api

admin: ## Create an admin (make admin email=you@example.com)
	$(UV) run python -m app.cli create-admin --email "$(email)"

k8s-deploy: ## Build image and deploy local Kubernetes overlay
	docker build -t commerce-api:local .
	kubectl apply -k deploy/k8s/overlays/local
	kubectl -n commerce rollout restart deployment/commerce-api deployment/commerce-worker
	kubectl -n commerce rollout status deployment/commerce-api --timeout=180s
	kubectl -n commerce rollout status deployment/commerce-worker --timeout=180s

cluster-up: ## Bootstrap complete local cluster (platform + app + observability)
	./scripts/local-cluster.sh up

cluster-status: ## Show all local cluster platform and app resources
	./scripts/local-cluster.sh status

cluster-forward: ## Forward ingress, Grafana, Prometheus, Alertmanager, Mailpit, Tempo, Loki
	./scripts/local-cluster.sh forward

k8s-forward: ## Expose local Kubernetes API on :8000 and :8080
	kubectl -n commerce port-forward svc/commerce-api 8000:80 8080:80

k8s-status: ## Show local Kubernetes resources
	kubectl -n commerce get pods,svc,configmap,pvc,cronjob

k8s-validate: ## Validate Kubernetes manifests (kustomize + kubeconform)
	for dir in deploy/k8s/overlays/local deploy/k8s/overlays/staging \
		deploy/k8s/overlays/production \
		deploy/k8s/backup/overlays/local deploy/k8s/backup/overlays/production \
		deploy/k8s/platform \
		deploy/k8s/platform/overlays/observability-production; do \
		$(KUSTOMIZE) build "$$dir" | $(KUBECONFORM) -strict -summary -kubernetes-version $(K8S_VERSION) -; \
	done
	$(KUSTOMIZE) build deploy/gitops | $(KUBECONFORM) -strict -summary -ignore-missing-schemas -

k8s-config-check: ## Validate rendered overlay ConfigMaps against app settings guardrails
	$(UV) run python scripts/validate_manifest_config.py

backup-bootstrap: ## Create the pgBackRest stanza (local cluster)
	kubectl -n commerce exec postgres-0 -- pgbackrest --stanza=commerce --config=/etc/pgbackrest/pgbackrest.conf stanza-create

backup-full: ## Run a full pgBackRest backup (local cluster)
	kubectl -n commerce exec postgres-0 -- pgbackrest --stanza=commerce --config=/etc/pgbackrest/pgbackrest.conf backup --type=full

backup-diff: ## Run a differential pgBackRest backup (local cluster)
	kubectl -n commerce exec postgres-0 -- pgbackrest --stanza=commerce --config=/etc/pgbackrest/pgbackrest.conf backup --type=diff

backup-check: ## Check pgBackRest configuration/archive (local cluster)
	kubectl -n commerce exec postgres-0 -- pgbackrest --stanza=commerce --config=/etc/pgbackrest/pgbackrest.conf check

backup-info: ## Show pgBackRest backup info (local cluster)
	kubectl -n commerce exec postgres-0 -- pgbackrest --stanza=commerce --config=/etc/pgbackrest/pgbackrest.conf info

restore-drill: ## Restore latest backup into a temporary pod and verify (local cluster)
	./scripts/restore-drill.sh

load-seed: ## Seed verified users for k6 load tests (dedicated DB only)
	$(UV) run python scripts/seed_load.py

load-login: ## k6 login/Argon2 load scenario (VUS=3 DURATION=15s)
	./load/run.sh scenarios/login.js

load-checkout-hot: ## k6 hot checkout load scenario (VUS=8 DURATION=15s)
	./load/run.sh scenarios/checkout-hot.js

load-checkout-race: ## k6 concurrent stock/coupon race (RACE_USERS=10)
	./load/run.sh scenarios/checkout-race.js

load-webhooks: ## k6 duplicate webhook race (VUS=20, WEBHOOK_SECRET required)
	./load/run.sh scenarios/webhooks-concurrent.js

load-smoke: ## k6 smoke test with SLO thresholds (catalog + health)
	./load/run.sh scenarios/smoke.js

load-all: ## Run all k6 load scenarios sequentially
	./load/run.sh scenarios/login.js
	./load/run.sh scenarios/checkout-hot.js
	./load/run.sh scenarios/checkout-race.js
	./load/run.sh scenarios/webhooks-concurrent.js
