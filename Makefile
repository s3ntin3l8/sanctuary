# Sanctuary Development Makefile

PYTHON_EXE ?= $(shell command -v python3.14 2>/dev/null || command -v python3 2>/dev/null || command -v python 2>/dev/null)
PYTHON := .venv/bin/python
UVICORN := .venv/bin/uvicorn
PYTEST := $(PYTHON) -m pytest
PRECOMMIT := .venv/bin/pre-commit
ALEMBIC := .venv/bin/alembic

# Single source of truth for the Celery queue split (see app/tasks/celery_app.py).
CELERY := $(PYTHON) -m celery -A app.tasks.celery_app
# The ingest/ai process counts are read from the DB when the recipe runs (the OCR
# host's request limit + 2, which also takes the `remote` queue; the chat host's limit + 2,
# Settings -> AI -> Hosts). The same call writes the host limits to Redis. Fallbacks: the
# default limit (2) + 2 for both.
INGEST_WORKER := $(CELERY) worker -n ingest@%h --loglevel=INFO -Q interactive,remote,ingest --concurrency=$$($(PYTHON) -m app.cli.worker_pools ingest 2>/dev/null || echo 4)
AI_WORKER := $(CELERY) worker -n ai@%h --loglevel=INFO -Q interactive,ai --concurrency=$$($(PYTHON) -m app.cli.worker_pools ai 2>/dev/null || echo 4)
MAINTENANCE_WORKER := $(CELERY) worker -n maintenance@%h --loglevel=INFO -Q maintenance --concurrency=2
BEAT := $(CELERY) beat --loglevel=INFO

NPM_FE := npm --prefix frontend

.PHONY: help setup run run-stable run-debug server worker worker-ingest worker-ai worker-maintenance frontend-build watch-frontend frontend-test api-types test test-unit test-integration test-e2e test-e2e-isolated seed demo screenshots screenshots-landing screenshots-audit screenshots-audit-auth visual-check migrate lint clean redis db-up prod prod-down _check-no-celery _check-venv-python

test: ## Run all tests (excludes E2E)
	rm -rf .pytest_cache __pycache__ app/__pycache__ app/*/__pycache__ app/*/*/__pycache__ 2>/dev/null || true
	$(PYTEST) --ignore=tests/e2e -p no:cacheprovider

test-e2e: ## Run E2E tests (requires running server on localhost:8000)
	$(PYTEST) -m e2e

test-e2e-isolated: db-up ## Run E2E tests against a fully throwaway server + DB (mirrors CI; never touches your dev data)
	@echo "Resetting throwaway e2e DB..."
	@docker compose exec -T db psql -U $(POSTGRES_USER) -d postgres -c "DROP DATABASE IF EXISTS sanctuary_test_e2e" >/dev/null
	@docker compose exec -T db psql -U $(POSTGRES_USER) -d postgres -c "CREATE DATABASE sanctuary_test_e2e" >/dev/null
	@echo "Migrating throwaway DB..."
	@DATABASE_URL="postgresql+psycopg://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@localhost:5432/sanctuary_test_e2e" $(ALEMBIC) upgrade head
	@echo "Starting throwaway app server..."
	@DATABASE_URL="postgresql+psycopg://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@localhost:5432/sanctuary_test_e2e" \
	 CELERY_TASK_ALWAYS_EAGER=true \
	 AUTH_ENABLED=false \
	 SESSION_SECRET="e2e-isolated-ephemeral-not-a-real-secret" \
	 $(UVICORN) app.main:app --host 127.0.0.1 --port 8000 > /tmp/sanctuary_test_e2e_server.log 2>&1 & \
	 echo $$! > /tmp/sanctuary_test_e2e_server.pid; \
	 trap 'kill "$$(cat /tmp/sanctuary_test_e2e_server.pid)" 2>/dev/null; rm -f /tmp/sanctuary_test_e2e_server.pid' EXIT INT TERM; \
	 for i in $$(seq 1 30); do curl -sf http://127.0.0.1:8000 >/dev/null && break; sleep 1; done; \
	 DATABASE_URL="postgresql+psycopg://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@localhost:5432/sanctuary_test_e2e" $(PYTEST) -m e2e; \
	 status=$$?; \
	 echo "--- throwaway server log (tail) ---"; tail -50 /tmp/sanctuary_test_e2e_server.log || true; \
	 exit $$status

-include .env
export

# Defaults if not set in .env
HOST ?= 127.0.0.1
PORT ?= 8000
POSTGRES_USER ?= sanctuary
POSTGRES_DB ?= sanctuary

help: ## Show this help message
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' Makefile | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

.venv: ## Create virtual environment
	@test -n "$(PYTHON_EXE)" || (echo "ERROR: No python3.14/python3/python found on PATH. Install Python 3.14 first." && exit 1)
	@$(PYTHON_EXE) -c 'import sys; sys.exit(sys.version_info < (3, 14))' || (echo "ERROR: $(PYTHON_EXE) is older than Python 3.14 (the tree uses 3.14-only syntax). Install Python 3.14 first." && exit 1)
	$(PYTHON_EXE) -m venv .venv
	$(PYTHON) -m pip install --upgrade pip

_check-venv-python: ## Internal: refuse an existing .venv built with Python older than 3.14
	@if [ -x $(PYTHON) ]; then $(PYTHON) -c 'import sys; sys.exit(sys.version_info < (3, 14))' || (echo "ERROR: .venv was built with Python older than 3.14 (the tree uses 3.14-only syntax). Run: rm -rf .venv && make setup" && exit 1); fi

setup: _check-venv-python .venv ## Install dependencies (prod + dev/test) and pre-commit hooks
	$(PYTHON) -m pip install -r requirements-dev.txt
	$(PYTHON) -m playwright install chromium
	$(NPM_FE) ci
	$(NPM_FE) run build
	$(PRECOMMIT) install
	$(PRECOMMIT) install --hook-type pre-push
	@touch .env
	@grep -q '^SECRETS_ENCRYPTION_KEY=.' .env || { \
		printf '\nSECRETS_ENCRYPTION_KEY=%s\n' "$$($(PYTHON) -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" >> .env; \
		echo "Generated SECRETS_ENCRYPTION_KEY in .env — back it up: losing it makes stored Gmail/AI credentials unreadable."; }
	@grep -q '^POSTGRES_PASSWORD=.' .env || { \
		pw="$$($(PYTHON) -c 'import secrets; print(secrets.token_hex(24))')"; \
		printf '\nPOSTGRES_PASSWORD=%s\n' "$$pw" >> .env; \
		echo "Generated POSTGRES_PASSWORD in .env (the app builds its default DATABASE_URL from it)."; }

redis: ## Start Redis (Docker)
	docker compose up redis -d --wait

db-up: ## Start Postgres (Docker)
	docker compose up db -d --wait

prod: ## Start the full stack via Docker Compose (docker-compose.yml + docker-compose.override.yml, if present)
	docker compose pull
	docker compose up -d

prod-down: ## Stop the stack started by `make prod`
	docker compose down

_check-no-celery: ## Internal: refuse to start if celery beat/workers already running
	@if pgrep -f "celery -A app.tasks.celery_app (beat|worker)" >/dev/null 2>&1; then \
		echo "ERROR: celery beat or worker already running:"; \
		pgrep -fa "celery -A app.tasks.celery_app (beat|worker)" | sed 's/^/  /'; \
		echo "Kill them first, then re-run. Otherwise you get duplicate beats (every scheduled task fires N× → recover-pipeline storms)."; \
		exit 1; \
	fi

run: _check-no-celery db-up redis ## Start Postgres+Redis, web server, ingest (OCR), maintenance and AI workers, and beat scheduler
	@$(UVICORN) app.main:app --host $(HOST) --port $(PORT) --reload & \
	$(INGEST_WORKER) & \
	$(MAINTENANCE_WORKER) & \
	$(BEAT) & \
	trap 'kill 0' EXIT INT TERM; \
	$(AI_WORKER)

run-stable: _check-no-celery db-up redis ## Start without --reload (use for ingestion/pipeline testing — avoids recovery loops)
	@$(UVICORN) app.main:app --host $(HOST) --port $(PORT) & \
	$(INGEST_WORKER) & \
	$(MAINTENANCE_WORKER) & \
	$(BEAT) & \
	trap 'kill 0' EXIT INT TERM; \
	$(AI_WORKER)

run-debug: _check-no-celery db-up redis ## Start server with DEBUG logging (+ Postgres, Redis, all workers)
	@$(UVICORN) app.main:app --host $(HOST) --port $(PORT) --reload --log-level debug & \
	LOG_LEVEL=debug DEBUG=True $(INGEST_WORKER) & \
	LOG_LEVEL=debug DEBUG=True $(MAINTENANCE_WORKER) & \
	$(BEAT) & \
	trap 'kill 0' EXIT INT TERM; \
	LOG_LEVEL=debug DEBUG=True $(AI_WORKER)

server: ##  web server
	@$(UVICORN) app.main:app --host $(HOST) --port $(PORT) --reload

worker: _check-no-celery ## Start all three Celery workers (ingest + maintenance + ai) and beat scheduler
	@$(INGEST_WORKER) & \
	$(MAINTENANCE_WORKER) & \
	$(BEAT) & \
	trap 'kill 0' EXIT INT TERM; \
	$(AI_WORKER)

worker-ingest: ## Start only the ingest (OCR) Celery worker
	$(INGEST_WORKER)

worker-ai: ## Start only the AI Celery worker (LLM/embeddings/light I/O)
	$(AI_WORKER)

worker-maintenance: ## Start only the maintenance Celery worker (recovery sweep, housekeeping)
	$(MAINTENANCE_WORKER)

frontend-build: ## Build the SPA (frontend/ -> frontend/dist, served by the app)
	$(NPM_FE) run build

watch-frontend: ## Rebuild the SPA on every change (Terminal 3)
	$(NPM_FE) run watch

frontend-test: ## Typecheck, lint and unit-test the SPA
	$(NPM_FE) run typecheck
	$(NPM_FE) run lint
	$(NPM_FE) test

api-types: ## Regenerate frontend/src/api/{openapi.json,schema.d.ts} from the /api/v1 routes
	$(PYTHON) scripts/export_openapi.py
	$(NPM_FE) run api-types

test-unit: ## Run unit tests
	$(PYTEST) --ignore=tests/e2e -m unit

test-integration: ## Run integration tests
	$(PYTEST) --ignore=tests/e2e -m integration

seed: db-up ## Reset database (drop+recreate schema) and seed with advanced triage combinations
	$(ALEMBIC) downgrade base
	$(ALEMBIC) upgrade head
	$(PYTHON) scripts/seed_dummy_data.py

demo: _check-venv-python ## Throwaway isolated demo with seeded data (scratch tree/DB/HOME, allowlisted env, loopback :3985); Ctrl-C deletes it. KEEP=1 keeps the scratch dir
	$(PYTHON) -m scripts.demo.instance $(if $(KEEP),--keep)

# Visual pipeline (s3ntin3l8/visual-kit): README and landing screenshots, audit evidence, and the
# per-change visual check, all rendered in one pinned image against `make demo`. The image is pinned in
# visual/Dockerfile (Dependabot bumps it); visual/.kit/run.sh is extracted from it. Spec: visual-kit's CONTRACT.md.
VISUAL_IMAGE := visual-kit-local/sanctuary
VISUAL_RUN := VISUAL_KIT_IMAGE=$(VISUAL_IMAGE) visual/.kit/run.sh

visual/.kit/run.sh: visual/Dockerfile
	docker build -q -t $(VISUAL_IMAGE) - < visual/Dockerfile
	mkdir -p visual/.kit && docker run --rm $(VISUAL_IMAGE) host-files | tar -x -C visual/.kit

screenshots: visual/.kit/run.sh ## README screenshots into docs/screenshots (committed). FORCE=1 replaces a folder visual-kit did not write
	$(VISUAL_RUN) readme $(if $(FORCE),--force)

screenshots-landing: visual/.kit/run.sh ## Landing-page stills and loops into OUT (default ./landing-shots) for personal-landing
	$(VISUAL_RUN) landing --out "$(or $(OUT),landing-shots)" $(if $(FORCE),--force)

screenshots-audit: visual/.kit/run.sh ## Audit evidence for AUDIT=YYYY-MM-<scope>-<topic> into docs/audit/assets/ (local only)
	@test -n "$(AUDIT)" || { echo "AUDIT=YYYY-MM-<scope>-<topic> is required"; exit 1; }
	$(VISUAL_RUN) audit --slug "$(AUDIT)" $(if $(FORCE),--force)

screenshots-audit-auth: visual/.kit/run.sh ## Audit evidence for /login and /signup (the demo with the login screen on) into docs/audit/assets/<AUDIT>-auth/
	@test -n "$(AUDIT)" || { echo "AUDIT=YYYY-MM-<scope>-<topic> is required"; exit 1; }
	VISUAL_CONFIG=visual/scenes.auth.json $(VISUAL_RUN) audit --slug "$(AUDIT)-auth" $(if $(FORCE),--force)

# Only a whole number from 1 to 99 is forwarded (what the launcher accepts): an ambient REPEAT=yes, 0 or 100 in the environment is ignored, as the launcher does.
REPEAT_OK := 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 37 38 39 40 41 42 43 44 45 46 47 48 49 50 51 52 53 54 55 56 57 58 59 60 61 62 63 64 65 66 67 68 69 70 71 72 73 74 75 76 77 78 79 80 81 82 83 84 85 86 87 88 89 90 91 92 93 94 95 96 97 98 99
REPEAT_N := $(and $(REPEAT),$(if $(word 2,$(strip $(REPEAT))),,$(filter $(REPEAT_OK),$(strip $(REPEAT)))))
# An invalid REPEAT given on the command line is an error, before the image build: a typo must not look like a determinism check that ran once.
ifneq ($(filter visual-check,$(MAKECMDGOALS)),)
ifeq ($(origin REPEAT),command line)
ifneq ($(strip $(REPEAT)),)
ifeq ($(REPEAT_N),)
$(error REPEAT must be a whole number from 1 to 99, got "$(REPEAT)")
endif
endif
endif
endif

visual-check: visual/.kit/run.sh ## Before/after of the touched routes (ROUTES=/triage,/cases) against BASE (default origin/main) -> visual/.out/check/report/; REPEAT=N also recaptures the head N-1 times and fails if it is not deterministic
	$(VISUAL_RUN) check $(if $(ROUTES),--routes "$(ROUTES)") $(if $(BASE),--base "$(BASE)") $(if $(FORCE),--force) $(if $(REPEAT_N),--repeat "$(REPEAT_N)")

migrate: db-up ## Run database migrations
	$(ALEMBIC) upgrade head

lint: ## Run pre-commit hooks on all files, then the SPA typecheck + lint
	$(PRECOMMIT) run --all-files
	$(NPM_FE) run typecheck
	$(NPM_FE) run lint

clean: ## Clean up temporary files
	find . -type d -name "__pycache__" -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
