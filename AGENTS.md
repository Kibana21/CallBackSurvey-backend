# AGENTS.md — CallBackSurvey-backend

Primary engineering instructions for anyone (human or agent) working in this repository. `CLAUDE.md` points here.

## 1. Responsibilities
This repository holds the Python backend of CallBackSurvey:
- the FastAPI API;
- domain modules;
- SQLAlchemy models and Alembic migrations;
- the audit chain;
- operator CLI commands;
- the local/test-only synthetic OIDC issuer (`tools/synthetic_issuer/`).

It also owns **all** Alembic migrations, including the `bff_sessions` table used by `CallBackSurvey-frontend`. All tables live in the `callbacksurvey` schema (ADR-016).

It does **not** define requirements. CallBackSurvey is not a CRM, policy administration system or customer master. Never add PAS/CRM integrations or upstream enterprise dependencies.

## 2. Specification authority
- The single source of truth is the sibling repository `CallBackSurvey-specs`. Its path is configured with `CALLBACKSURVEY_SPECS_PATH` (default `../CallBackSurvey-specs`). Never copy specification content into this repository.
- Read `CallBackSurvey-specs/AGENTS.md` first, then the active checkpoint in `08-delivery/roadmap.md` and its checkpoint file.
- Navigation for CP-01:
  - `05-features/F001-security/` (spec, AC-F001-001..024, TC-F001-001..024)
  - `04-contracts/openapi.yaml` (operations with `x-checkpoint: CP-01`)
  - `02-architecture/access-control-model.md`
  - `02-architecture/audit-integrity.md`
  - `02-architecture/security-architecture.md`
  - `03-data/logical-data-model.md`
  - ADR-001/002/003/011/012/013/014/015/016
  - `08-delivery/plans/CP-01-implementation-plan.md`
- If code and specs disagree, the specs win. If the specs are ambiguous or conflict with each other, **stop and raise it**. Never invent business rules, permissions, endpoints or fields.
- `SPECS_REVISION` in this repository records the specs revision being implemented.

## 3. Checkpoint discipline
- Implement only the active checkpoint, in the batches and order the approved implementation plan defines. Do not build later-checkpoint features or speculative abstractions. CP-01 excludes intake, cases, surveys, conversation, Gemini/LLM, audio, telephony, evaluation, scheduling, TaskIQ/Redis and deployment.
- Do not introduce frameworks, services or infrastructure that the approved plan doesn't list. Propose additions with a requirement and rationale, and wait for approval.
- **No git commits, pushes or remote operations** unless the owner explicitly asks. No CI/CD or host-specific workflow files (ADR-015).

## 4. Architecture boundaries
- Modular monolith. Package layout: `src/callbacksurvey/` with `api/` (routers, dependencies, problem mapping), `core/` (config, db, logging, correlation, errors, clock, ids), `modules/<name>/` (domain, service, repository, models, schemas) and `cli/`.
- Modules interact only through each other's `service` interfaces. Never write another module's tables directly.
- API DTOs (Pydantic) are separate from SQLAlchemy models. Routers contain no business logic.
- Authorisation is enforced server-side on every operation through the policy engine (`modules/access/policy.py`). UI hiding is never a control.
- Audit is written through `modules/audit/writer.py` only. Changes and audit commit in the same transaction, and a failed audit write means the change fails.
- No provider SDKs (Gemini, OpenAI, telephony) and no Redis/TaskIQ in CP-01.

## 5. Coding standards and naming
- Python 3.12 (pinned). Fully typed; `mypy --strict` clean. `ruff check` and `ruff format` clean. No `# type: ignore` without a justification comment.
- Pydantic v2 strict models for config and DTOs. UTC `datetime` only. Decimal for money. Opaque UUID identifiers.
- Naming:
  - snake_case for modules, functions and DB objects;
  - PascalCase for classes;
  - permission codes, role codes, problem codes and audit actions exactly as written in the specs;
  - migration files `NNNN_<summary>.py`.
- Errors: raise domain exceptions that map to the specs' problem codes. Never return stack traces, SQL, hostnames or PII.
- Logging: structlog JSON, always with a `correlation_id`. Never log tokens, secrets, request bodies, cookies, emails or names.

## 6. Security restrictions
- Never read, print, copy, move, modify, delete, transmit or use any file in the `GoogleLive/` prototype, including its credential file (CP00-001). Never commit credentials. `.env*` files other than `.env.example` are gitignored.
- No real customer data, real phone numbers, AI provider access or telephony. Synthetic fixtures only.
- Synthetic authentication and the synthetic issuer work only when `APP_ENV` is `local` or `test`. Any other environment must refuse to boot if they are enabled or trusted.
- No hard-coded secrets or production credentials, and no insecure fallbacks.

## 7. Database safety (ADR-016)
- `APP_DATABASE_URL` (`postgresql+psycopg://…/Call360_db`) is the **only** database configuration. Schemas are fixed in code: `callbacksurvey` (development) and `callbacksurvey_test` (tests); every connection pins `search_path` to exactly one. One credential serves queries, migrations, audit and BFF sessions. All tables live in schema `callbacksurvey`.
- Never hard-code, commit, generate, print or overwrite credentials. Never create or modify databases, users, roles or schemas. The owner provisions database `Call360_db` and the schemas `callbacksurvey` and `callbacksurvey_test`.
- **Tests** use only schema `callbacksurvey_test` in the same database, with the same `APP_DATABASE_URL`. The harness aborts unless the host is local, no URL parameter or libpq variable can override the destination or schema, and the live connection confirms `current_database()` and `current_schema() = callbacksurvey_test`. If the test database is unavailable, tests fail rather than skip. Tests never target schema `callbacksurvey`.
- No `CREATE DATABASE`/`DROP DATABASE` anywhere. Database tests are serialised by an advisory lock. They use transaction rollback, or the single guarded controlled-cleanup function when committed data is required.
- Always use PostgreSQL. Never substitute SQLite.
- Every schema change is an Alembic migration that is reviewed. Never edit an applied migration. `downgrade` is allowed only on the validated test database; development is forward-only. `alembic check` must report no drift.
- Audit tables are protected by immutability triggers. Never add update or delete paths for audit rows, and never disable triggers outside the guarded test cleanup or tamper tests. The shared credential *can* bypass the triggers: this is an acknowledged development limitation (ADR-016), not a permission.

## 7a. Synthetic fixtures and existing development data (owner rule, 1 Jan 2027, CP-03 Milestone 3 closure)
- A synthetic fixture loader must **never replace, discard, retire or overwrite** a draft or any other configuration a person authored without the owner's separate, explicit approval. `callbacksurvey seed synthetic` has no option that does so.
- If existing development data conflicts with installing a fixture, **report the conflict and stop that operation**. Do not work around it.
- Automated fixture setup, load tests and anything that needs existing versions set aside use the isolated test schema (`callbacksurvey_test`) only. `seed_cp03(..., replace_drafts=True | clear_candidates=True)` raises on any other destination.
- Existing cases, snapshots, assignment decisions and history are preserved. Never edit database records directly to get round a lifecycle operation; corrections to published fixtures are new versions through create, save, submit, approve and publish.
- The development insurance program's archived version 3 (a draft with a spouse-name field, set aside on 1 Jan 2027) is kept with its content and history. Do not restore it or replace another version with it unless the owner asks.

## 8. Testing expectations
- Tests map to acceptance criteria. Every test module docstring names the AC/TC IDs it covers (e.g. `"""Covers AC-F001-007 / TC-F001-007."""`).
- Layers:
  - unit (`tests/unit`, no DB)
  - integration (`tests/integration`, real PostgreSQL test database)
  - contract (`tests/contract`, schemathesis against the specs' OpenAPI)
  - process (`tests/process`, boot/config)
- Verify persisted state and audit rows, not just HTTP responses. Include negative and failure paths. Use fake clocks for time behaviour.
- Never claim a test count, pass, performance figure or approval that wasn't produced by an actual run.

## 9. Dependency management
`uv` only (`uv add`, `uv lock`). Exact versions are locked in `uv.lock`. New runtime dependencies need plan approval. Run `make security` (pip-audit, detect-secrets) after any dependency change.

## 10. Local commands (available from batch CP-01A)
| Purpose | Command |
|---|---|
| Install | `make setup` |
| Configure env | copy `.env.example` to `.env.local` and set `APP_DATABASE_URL` yourself (tooling never writes credentials) |
| Check DB connectivity (read-only) | `make db-check` |
| Apply migrations | `make migrate` (dev), `make migrate-test` (test DB, guarded) |
| Load synthetic seed data (local only) | `make seed` |
| Start synthetic issuer | `make issuer` |
| Start API | `make run` |
| Tests | `make test` (or `test-unit`, `test-integration`, `test-contract`) |
| Lint / format / types | `make lint`, `make format`, `make typecheck` |
| Security checks | `make security` |
| Full local quality gate | `make check` |

## 11. Definition of done (per batch and for CP-01)
1. Scope matches the approved plan batch, with no extras.
2. Mapped ACs are demonstrated by tests that pass when run locally.
3. `make check` exits 0 on a clean checkout.
4. The migration round-trip in schema `callbacksurvey_test` passes, `alembic check` reports no drift, and no test touched schema `callbacksurvey`.
5. No secrets, PII or credentials appear in the code, logs or fixtures.
6. The specs' contract matches the implementation (contract tests pass).
7. Evidence is recorded: exact commands, tool versions, outputs and exit codes, plus known limitations.
8. The owner approves. Agents never mark a batch or checkpoint as accepted.
