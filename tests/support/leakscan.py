"""Suite-wide leakage scan (AC-F001-012 / TC-F001-012).

Collects every application log line, every API response (headers + body) produced through the
test clients, and every audit row written during the run, then searches them for the sentinel,
bearer tokens (JWTs), database connection strings and inline credentials.
"""

from __future__ import annotations

import io
import re
import sys
from dataclasses import dataclass, field
from typing import Any

SENTINEL = "SENTINEL-7f3c"
PATTERNS: dict[str, re.Pattern[str]] = {
    "sentinel": re.compile(re.escape(SENTINEL)),
    "jwt": re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"),
    "connection_string": re.compile(r"postgres(?:ql)?(?:\+\w+)?://", re.IGNORECASE),
    "inline_credential": re.compile(r"[A-Za-z0-9_.-]+:[^@\s/]+@(?:localhost|127\.0\.0\.1)"),
    "bearer_value": re.compile(r"(?i)bearer[ \t]+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{20,}"),
}


class Tee(io.TextIOBase):
    def __init__(self, sink: io.StringIO) -> None:
        self.sink = sink

    def write(self, s: str) -> int:
        self.sink.write(s)
        sys.__stdout__.write(s) if sys.__stdout__ else None
        return len(s)

    def flush(self) -> None:
        if sys.__stdout__:
            sys.__stdout__.flush()


@dataclass
class Collector:
    logs: io.StringIO = field(default_factory=io.StringIO)
    responses: list[str] = field(default_factory=list)
    audit_rows: list[str] = field(default_factory=list)

    def add_response(self, headers: Any, body: str) -> None:
        self.responses.append("\n".join(f"{k}: {v}" for k, v in headers.items()) + "\n\n" + body)

    def scan(self) -> list[str]:
        findings = []
        surfaces = {
            "logs": [self.logs.getvalue()],
            "responses": self.responses,
            "audit": self.audit_rows,
        }
        for surface, texts in surfaces.items():
            for name, pattern in PATTERNS.items():
                hits = sum(1 for t in texts if pattern.search(t))
                if hits:
                    findings.append(f"{surface}: {name} found in {hits} item(s)")
        return findings

    def summary(self) -> str:
        return (
            f"log_lines={len(self.logs.getvalue().splitlines())} "
            f"responses={len(self.responses)} audit_rows={len(self.audit_rows)}"
        )


COLLECTOR = Collector()
AUDIT_SNAPSHOT_SQL = (
    "SELECT concat_ws(' ', action, actor_ref, entity_ref, correlation_id, details::text) "
    "FROM audit_events"
)
