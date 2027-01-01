# CallBackSurvey-backend

Python backend for CallBackSurvey, a standalone customer callback and survey management platform. It is built with FastAPI, SQLAlchemy 2, Alembic and PostgreSQL on Python 3.12 (uv).

**Status:** CP-01 (platform foundation and security) is planned but not yet implemented. The repository currently contains only instruction documents.

- Requirements, contracts and decisions: `../CallBackSurvey-specs` (authoritative).
- Engineering rules: [AGENTS.md](AGENTS.md).
- CP-01 plan: `../CallBackSurvey-specs/08-delivery/plans/CP-01-implementation-plan.md`.

## Local prerequisites (CP-01)
- `uv` (installs Python 3.12 automatically from `.python-version`)
- Your existing local PostgreSQL (version 14 or later) with database `Call360_db` (schema `callbacksurvey`), a manually created schema `callbacksurvey_test`, and the user configured in `APP_DATABASE_URL`
- `make`
- The sibling checkout `../CallBackSurvey-specs`

## Quick start (available after batch CP-01A/B)
```bash
make setup          # uv sync (Python 3.12 + locked dependencies)
cp .env.example .env.local   # then set APP_DATABASE_URL=postgresql+psycopg://<user>:<password>@localhost:5432/Call360_db
make db-check       # read-only: confirms dev and test databases and server version
make migrate        # apply Alembic migrations to schema callbacksurvey
make seed           # synthetic organisation, principals and role assignments (local only)
make issuer         # synthetic OIDC issuer on http://127.0.0.1:8090 (local/test only)
make run            # API on http://127.0.0.1:8001 (needs CONTEXT_KEK and DEDUPE_HMAC_KEY, see .env.example)
make check          # full local quality gate: lint, format, types, security, migrations, tests
```

No real customer data, AI provider access or telephony is used or permitted in CP-01.
