"""Covers AC-F002-014 / TC-F002-014 (static: no telephony, provider or outbound HTTP client in
intake/case modules) and D-05 / TC-F003 note (no src/ code writes call_attempts)."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "callbacksurvey"
FORBIDDEN_IMPORTS = (
    "httpx",
    "requests",
    "aiohttp",
    "urllib.request",
    "google",
    "genai",
    "openai",
    "twilio",
    "taskiq",
    "redis",
)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_intake_and_case_modules_have_no_outbound_clients() -> None:
    files = [*(SRC / "modules" / "intake").glob("*.py"), *(SRC / "modules" / "cases").glob("*.py")]
    assert files
    hits = [
        f"{f.name}: {name}"
        for f in files
        for name in _imports(f)
        if name.split(".")[0] in {x.split(".")[0] for x in FORBIDDEN_IMPORTS}
    ]
    assert hits == []


def test_no_runtime_code_creates_call_attempts() -> None:
    offenders = []
    for f in SRC.rglob("*.py"):
        if f.name == "models.py" and f.parent.name == "cases":
            continue  # the model definition itself
        text = f.read_text()
        if "CallAttempt(" in text or "INSERT INTO call_attempts" in text.replace("\n", " "):
            offenders.append(str(f.relative_to(SRC)))
    assert offenders == []
