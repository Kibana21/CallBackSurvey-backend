# CallBackSurvey-backend local commands (ADR-015: local execution only).
# The project environment is always .venv; an unrelated active VIRTUAL_ENV is ignored.
SHELL := /bin/bash
UV := env -u VIRTUAL_ENV uv
RUN := $(UV) run

.PHONY: setup db-check migrate migrate-test seed issuer run test test-unit test-integration \
        test-contract test-process lint format typecheck security deps-allowlist check e2e-backend perf-intake perf-cp03 demo-cp04 examples-cp04 workflow

setup:            ## install locked dependencies (Python 3.12)
	$(UV) sync --frozen

db-check:         ## read-only: show current_database() and server version for dev and test
	$(RUN) callbacksurvey db check

migrate:          ## apply migrations to the development database (callbacksurvey)
	$(RUN) alembic upgrade head

migrate-test:     ## apply migrations to the validated callbacksurvey_test database
	APP_ENV=test $(RUN) alembic upgrade head

seed:             ## load synthetic seed data (local/test only)
	$(RUN) callbacksurvey seed synthetic

issuer:           ## start the synthetic OIDC issuer on 127.0.0.1:8090 (local/test only)
	$(RUN) python -m tools.synthetic_issuer

run:              ## start the API on 127.0.0.1:8001 (API_PORT)
	$(RUN) callbacksurvey serve

test:             ## all backend tests
	$(RUN) pytest

test-unit:
	$(RUN) pytest tests/unit

test-integration:
	$(RUN) pytest tests/integration

test-contract:
	$(RUN) pytest tests/contract

test-process:
	$(RUN) pytest tests/process

lint:
	$(RUN) ruff check .
	$(RUN) ruff format --check .

format:
	$(RUN) ruff format .
	$(RUN) ruff check --fix .

typecheck:
	$(RUN) mypy

deps-allowlist:   ## fail if forbidden packages (AI, telephony, Redis/TaskIQ) are installed
	$(RUN) python scripts/check_dependencies.py

security: deps-allowlist
	$(RUN) detect-secrets-hook --baseline .secrets.baseline $$(git ls-files -co --exclude-standard)
	mkdir -p .local && $(UV) export --frozen --no-emit-project --all-groups --format requirements-txt > .local/requirements-audit.txt
	$(RUN) pip-audit --strict --no-deps --disable-pip --progress-spinner off -r .local/requirements-audit.txt
	$(RUN) ruff check --select S .

check: lint typecheck security test   ## full local quality gate

e2e-backend:      ## prepare callbacksurvey_test for Playwright (guarded migrate, cleanup, seed)
	APP_ENV=test $(RUN) callbacksurvey test-db prepare-e2e

perf-intake:      ## AC-F002-019: local intake/read latency on callbacksurvey_test (report: .local/perf-intake.json)
	APP_ENV=test $(RUN) python scripts/perf_intake.py

perf-cp03:        ## AC-F004-052, AC-F005-029: validation, rule evaluation and intake latency on callbacksurvey_test (report: .local/perf-cp03.json)
	APP_ENV=test $(RUN) python scripts/perf_cp03.py

demo-cp04:        ## CP-04 Milestone 1: synthetic conversations through the real engine, in memory (no database, no model)
	$(RUN) python scripts/demo_cp04_m1.py

examples-cp04:    ## CP-04 Milestone 2: regenerate the workflow examples of the evidence package (no database, no model)
	$(RUN) python scripts/generate_cp04_m2_examples.py

workflow:         ## The complete workflow of a survey (read-only). Example: make workflow SURVEY=SFU_STANDARD ARGS="--view outline --format prompt"
	$(RUN) callbacksurvey workflow show $(SURVEY) $(ARGS)

