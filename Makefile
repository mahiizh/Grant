.PHONY: help dev migrate test test-unit test-int test-gate eval eval-zero-leak eval-compare perf-baseline lint format typecheck check up down logs ps clean frontend-dev frontend-build

# Keep Compose and the backend on the same env file. Fall back to .env.example
# so `make up` still works before the first `cp .env.example .env`.
COMPOSE_ENV := $(if $(wildcard .env),.env,.env.example)
COMPOSE := docker compose --env-file $(COMPOSE_ENV) -f infra/docker-compose.yml

help:
	@echo "Available commands:"
	@echo "  make dev            - Run FastAPI development server with auto-reload"
	@echo "  make frontend-dev   - Run React Vite development server (port 3000)"
	@echo "  make frontend-build - Build production frontend bundle"
	@echo "  make test           - Run all unit and CI eval gate tests"
	@echo "  make test-gate      - Run isolated unit + integration + ACL safety gate"
	@echo "  make ingest         - OFFLINE EVAL ONLY: ingest corpus/ into live stores (do not use for normal app setup)"
	@echo "  make eval           - Clean-ingest into an isolated DB/collection and score the golden test split"
	@echo "  make eval-compare   - Run dense/sparse/hybrid/full/graph_forced on the same split and print one comparison table"
	@echo "  make lint           - Run Ruff linter"
	@echo "  make format         - Run Ruff code formatter"
	@echo "  make typecheck      - Run Mypy static type checker"
	@echo "  make check          - Run all checks (lint, format-check, typecheck, test)"
	@echo "  make up             - Start local infrastructure (fails if POSTGRES_PORT is not Docker Postgres)"
	@echo "  make migrate        - Apply Alembic migrations to PostgreSQL"
	@echo "  make down           - Stop local infrastructure"
	@echo "  make logs           - Tail docker infrastructure logs"
	@echo "  make ps             - Show status of infrastructure containers"
	@echo "  make clean          - Remove temporary and cache files"

# `make dev` intentionally targets the developer stores, so opt in to writes here.
# The launcher runs the API and ingestion worker as separate processes.
# Isolated test/eval runs do not load this env file.
dev: migrate
	uv run --env-file dev-writes.env --directory backend python -m app.dev

frontend-dev:
	cd frontend && npm run dev

frontend-build:
	cd frontend && npm run build

# tests/gate_runner.py pins the isolated store names before pytest loads
# conftest, so the gate works identically under cmd.exe and POSIX shells.
TEST_UV := uv run --directory backend python -m tests.gate_runner

test:
	uv run --directory backend pytest -v

test-unit:
	$(TEST_UV) tests/unit -v

test-int:
	$(TEST_UV) tests/integration -v -m integration

# CI safety gate: hermetic unit suite plus live-container integration/ACL
# suites. Requires `make up` locally; CI starts equivalent service containers.
test-gate:
	$(TEST_UV) tests/unit -v
	$(TEST_UV) tests/integration -v -m integration
	$(MAKE) eval-zero-leak

worker:
	uv run --env-file dev-writes.env --directory backend python -m app.indexing.outbox_worker

worker-ingest:
	uv run --env-file dev-writes.env --directory backend python -m app.workers.ingestion_worker

migrate:
	uv run --directory backend alembic upgrade head

# OFFLINE EVAL ONLY: loads synthetic/practice corpus into live stores.
# Normal app usage should ingest only user-uploaded documents via the UI/API.
ingest: migrate
	uv run --env-file dev-writes.env --directory backend python -m app.ingestion.cli

reconcile: migrate
	uv run --env-file dev-writes.env --directory backend python -m app.indexing.reconciler $(if $(REPAIR),--repair,--dry-run)

# Isolated evaluation: dedicated PostgreSQL DB + Qdrant collection, clean ingest,
# then the golden test split. Extra flags: SPLIT=dev|test|all CONFIG=dense|sparse|hybrid|full|graph_forced
# BUDGET_USD=0.50 CONCURRENCY=2 JSON_REPORT=path JUDGE=1 JUDGE_MODEL=... JUDGE_THRESHOLD=0.5
eval:
	uv run --directory backend python -m app.tools.eval_cli \
		--corpus-dir $(or $(CORPUS_DIR),$(CURDIR)/evals/corpus) \
		--golden-dir $(or $(GOLDEN_DIR),$(CURDIR)/evals/golden) \
		--acl-manifest $(or $(ACL_MANIFEST),$(CURDIR)/evals/corpus/acl_manifest.json) \
		--config $(or $(CONFIG),full) \
		--split $(or $(SPLIT),test) \
		$(if $(BUDGET_USD),--budget-usd $(BUDGET_USD),) \
		$(if $(CONCURRENCY),--concurrency $(CONCURRENCY),) \
		$(if $(FRESH_LLM_CACHE),--fresh-llm-cache,) \
		$(if $(filter 1 true yes,$(JUDGE)),--judge,) \
		$(if $(JUDGE_MODEL),--judge-model $(JUDGE_MODEL),) \
		$(if $(JUDGE_THRESHOLD),--judge-threshold $(JUDGE_THRESHOLD),) \
		$(if $(JSON_REPORT),--json-report $(JSON_REPORT),)

# CI gate for the checked-in ACL zero-leak golden row. Runs retrieval only so no
# provider quota is needed, against the real isolated PostgreSQL/Qdrant/Neo4j
# test containers (dedicated eval DB/collection, test Neo4j port 7688).
eval-zero-leak:
	uv run --directory backend python -m tests.eval_gate_runner \
		--corpus-dir $(CURDIR)/evals/corpus \
		--golden-dir $(CURDIR)/evals/golden \
		--acl-manifest $(CURDIR)/evals/corpus/acl_manifest.json \
		--config full \
		--split test \
		--no-cache \
		--retrieval-only

# Honest baseline: same corpus, prompt, model, and split; five retrieval configs
# with a cold per-config LLM cache. Extra flags: SPLIT=... BUDGET_USD=... JSON_DIR=...
# JUDGE=1 JUDGE_MODEL=... JUDGE_THRESHOLD=0.5
eval-compare:
	uv run --directory backend python -m app.tools.eval_compare \
		--split $(or $(SPLIT),test) \
		$(if $(BUDGET_USD),--budget-usd $(BUDGET_USD),) \
		$(if $(CONCURRENCY),--concurrency $(CONCURRENCY),) \
		$(if $(filter 1 true yes,$(JUDGE)),--judge,) \
		$(if $(JUDGE_MODEL),--judge-model $(JUDGE_MODEL),) \
		$(if $(JUDGE_THRESHOLD),--judge-threshold $(JUDGE_THRESHOLD),) \
		$(if $(JSON_DIR),--json-dir $(JSON_DIR),)

# Calibrate the LLM judge on 30 hand-labelled answers and write
# evals/calibration/judge_agreement.json for the comparison report.
calibrate-judge:
	uv run --directory backend python -m app.tools.calibrate_judge \
		$(if $(JUDGE_MODEL),--judge-model $(JUDGE_MODEL),) \
		$(if $(JUDGE_THRESHOLD),--judge-threshold $(JUDGE_THRESHOLD),) \
		--write

# Performance baseline on isolated eval stores (Batch 4A). Examples:
#   make perf-baseline CORPUS_DIR=evals/corpus JSON_REPORT=... MD_REPORT=...
perf-baseline:
	uv run --directory backend python -m app.tools.perf_baseline \
		--corpus-dir $(or $(CORPUS_DIR),$(CURDIR)/evals/corpus) \
		$(if $(QUERIES_FILE),--queries-file $(QUERIES_FILE),) \
		$(if $(PERF_ITERATIONS),--iterations $(PERF_ITERATIONS),) \
		$(if $(PERF_WARMUP),--warmup $(PERF_WARMUP),) \
		$(if $(filter 1 true yes,$(PERF_RETRIEVAL_ONLY)),--retrieval-only,) \
		$(if $(filter 1 true yes,$(PERF_NO_CACHE)),--no-cache,) \
		$(if $(filter 1 true yes,$(PERF_CLEAR_CACHE)),--clear-exact-cache,) \
		$(if $(PERF_VIEWER_OWNER),--viewer-owner $(PERF_VIEWER_OWNER),) \
		$(if $(PERF_VIEWER_SHARED_SCOPE),--viewer-shared-scope $(PERF_VIEWER_SHARED_SCOPE),) \
		$(if $(filter 1 true yes,$(PERF_NO_ADMIN)),--no-admin,) \
		$(if $(filter 1 true yes,$(PERF_SKIP_PREPARE)),--skip-prepare,) \
		$(if $(filter 1 true yes,$(PERF_SKIP_ASK)),--skip-ask,) \
		$(if $(filter 1 true yes,$(PERF_CACHE_INVALIDATION)),--include-cache-invalidation,) \
		$(if $(JSON_REPORT),--json-report $(JSON_REPORT),) \
		$(if $(MD_REPORT),--md-report $(MD_REPORT),)

lint:
	uv run --directory backend ruff check app tests

format:
	uv run --directory backend ruff format app tests

typecheck:
	uv run --directory backend mypy app tests

check: lint typecheck test
	uv run --directory backend ruff format --check app tests

up:
	uv run --directory backend python -m app.tools.preflight_postgres
	$(COMPOSE) up -d --wait

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

ps:
	$(COMPOSE) ps

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} +
	find . -type d -name ".pytest_cache" -exec rm -rf {} +
	find . -type d -name ".mypy_cache" -exec rm -rf {} +
	find . -type d -name ".ruff_cache" -exec rm -rf {} +
