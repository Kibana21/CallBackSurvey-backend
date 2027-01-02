"""Covers AC-F004-090 / TC-F004-090 (owner refinement F-10: database, environment and
infrastructure constraints preserved), AC-F004-071 (static part: nothing program-specific in
`src/`) and AC-F004-059 (static part: CP-03 routes no call, attempt-start or evaluation run)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "callbacksurvey"
MIGRATIONS = ROOT / "migrations" / "versions"
# Upper-case SQL keywords only: prose such as "program grants" is not DDL.
FORBIDDEN_DDL = re.compile(
    r"\b(CREATE|DROP|ALTER)\s+(DATABASE|ROLE|USER|SCHEMA)\b"
    r"|\bGRANT\s+[A-Z ,]+\s+ON\b|\bSET\s+ROLE\b"
)
FIXTURE_NAMES = (
    "POST_SALE_VERIFICATION",
    "SERVICE_FOLLOW_UP",
    "PSV_STANDARD",
    "SFU_STANDARD",
    "APPOINTMENT_CONFIRMATION",
    "selected_client",
    "ticket_reference",
    "risk_tier",
)
OUTBOUND = {
    "httpx",
    "requests",
    "aiohttp",
    "google",
    "genai",
    "openai",
    "twilio",
    "taskiq",
    "redis",
}


def _python(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.py") if "__pycache__" not in p.parts]


def test_no_database_role_or_schema_ddl_anywhere() -> None:
    offenders = [
        str(p.relative_to(ROOT))
        for p in [*_python(SRC), *_python(MIGRATIONS)]
        if FORBIDDEN_DDL.search(p.read_text())
    ]
    assert offenders == []


def test_migrations_are_0001_to_0014_in_one_chain() -> None:
    # CP-04B adds exactly one structural migration (0013, owner decision D4-04 of 2 Jan 2027).
    # 0014 (owner decision of 2 Jan 2027, Milestone 2 closure item M2-F5) is data only: it
    # rewrites the description of one catalogue row and creates, alters or drops nothing.
    names = sorted(p.name[:4] for p in MIGRATIONS.glob("0*.py"))
    assert names == [f"{n:04d}" for n in range(1, 15)]
    text = (MIGRATIONS / "0014_call_test_description.py").read_text()
    assert 'down_revision: str | None = "0013"' in text
    for statement in ("create_table", "add_column", "drop_", "alter_column", "create_index"):
        assert statement not in text, statement
    assert text.count("UPDATE permissions") == 1
    text = (MIGRATIONS / "0013_conversation_runs.py").read_text()
    assert 'down_revision: str | None = "0012"' in text
    text = (MIGRATIONS / "0012_assignment_decisions.py").read_text()
    assert 'down_revision: str | None = "0011"' in text
    text = (MIGRATIONS / "0011_modules_profiles_surveys.py").read_text()
    assert 'down_revision: str | None = "0010"' in text
    text = (MIGRATIONS / "0010_config_lifecycle.py").read_text()
    assert 'down_revision: str | None = "0009"' in text


def test_source_has_no_program_specific_names_or_prototype_paths() -> None:
    hits = [
        f"{p.relative_to(SRC)}: {name}"
        for p in _python(SRC)
        for name in (*FIXTURE_NAMES, "GoogleLive", "api_key.json")
        if name in p.read_text()
    ]
    assert hits == []


def test_configuration_modules_open_no_outbound_connection() -> None:
    files = [
        *(SRC / "modules" / "configuration").glob("*.py"),
        SRC / "api" / "routers" / "configuration.py",
    ]
    hits = []
    for f in files:
        for node in ast.walk(ast.parse(f.read_text())):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module]
                if isinstance(node, ast.ImportFrom) and node.module
                else []
            )
            hits += [
                f"{f.name}: {n}"
                for n in names
                if n.split(".")[0] in OUTBOUND | {"socket", "urllib"}
            ]
    assert hits == []


def test_no_runtime_dependency_added_for_cp03() -> None:
    import tomllib

    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    names = sorted(re.split(r"[\[<>=~ ]", d, maxsplit=1)[0].lower() for d in deps)
    assert names == sorted(
        [
            "alembic",
            "cryptography",
            "fastapi",
            "httpx",
            "jsonschema",
            "psycopg",
            "pydantic",
            "pydantic-settings",
            "pyjwt",
            "referencing",
            "rfc8785",
            "sqlalchemy",
            "structlog",
            "typer",
            "uvicorn",
        ]
    )
