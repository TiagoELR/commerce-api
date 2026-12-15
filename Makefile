.DEFAULT_GOAL := help
UV ?= uv

.PHONY: help install run worker cleanup test cov lint fmt type migrate revision up down logs admin lock audit k8s-forward k8s-deploy k8s-status

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%-12s %s\n", $$1, $$2}'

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

lint: ## Lint and format check
	$(UV) run ruff check . && $(UV) run ruff format --check .

fmt: ## Auto-fix lint and formatting
	$(UV) run ruff check --fix . && $(UV) run ruff format .

type: ## Static type check
	$(UV) run mypy app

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
	kubectl -n commerce rollout status deployment/commerce-api --timeout=180s

k8s-forward: ## Expose local Kubernetes API on :8000 and :8080
	kubectl -n commerce port-forward svc/commerce-api 8000:80 8080:80

k8s-status: ## Show local Kubernetes resources
	kubectl -n commerce get pods,svc,configmap
