"""Opaque cursor encoding (FR-SEC-006, AC-F001-019)."""

from __future__ import annotations

import base64
import json
from typing import Any

from callbacksurvey.core.errors import ProblemError

MAX_LIMIT = 100


def encode_cursor(values: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(values, separators=(",", ":")).encode()).decode()


def decode_cursor(raw: str | None, keys: tuple[str, ...]) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode()))
        if not isinstance(data, dict) or set(data) != set(keys):
            raise ValueError
        return data
    except Exception:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/query/cursor", "code": "invalid_cursor"}],
        ) from None
