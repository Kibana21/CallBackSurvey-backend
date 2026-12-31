"""Structured JSON logging with redaction (NFR-SEC-003, AC-F001-012)."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

from callbacksurvey.core.correlation import _current

SENSITIVE_KEY = re.compile(
    r"(authorization|token|secret|password|passwd|cookie|email|e-mail|dsn|database_url|"
    r"api_key|private_key|credential|claims|name$)",
    re.IGNORECASE,
)
DB_URL_PASSWORD = re.compile(r"(postgres(?:ql)?(?:\+\w+)?://[^:/@\s]+:)[^@\s]+@")
BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+")
REDACTED = "[REDACTED]"
SAFE_KEYS = frozenset({"event", "level", "timestamp", "logger", "correlation_id", "code"})


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        value = DB_URL_PASSWORD.sub(r"\1[REDACTED]@", value)
        return BEARER.sub("Bearer [REDACTED]", value)
    if isinstance(value, dict):
        return {
            k: (REDACTED if SENSITIVE_KEY.search(str(k)) else _redact_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_redact_value(v) for v in value]
    return value


def redact(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    for key in list(event_dict.keys()):
        if key in SAFE_KEYS:
            if isinstance(event_dict[key], str):
                event_dict[key] = _redact_value(event_dict[key])
            continue
        if SENSITIVE_KEY.search(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = _redact_value(event_dict[key])
    return event_dict


def add_correlation(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    cid = _current.get()
    if cid is not None:
        event_dict.setdefault("correlation_id", cid)
    return event_dict


_default_stream: Any = None


def set_default_stream(stream: Any) -> None:
    """Route all application logs to `stream` (used by the test-suite leak scan)."""
    global _default_stream
    _default_stream = stream


def configure_logging(level: str = "INFO", stream: Any = None) -> None:
    """JSON logs for structlog and stdlib loggers alike, all passing through redaction."""
    out = stream or _default_stream or sys.stdout
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        add_correlation,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact,
    ]
    handler = logging.StreamHandler(out)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.JSONRenderer(),
            ],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        processors=[*shared, structlog.processors.JSONRenderer()],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        logger_factory=structlog.PrintLoggerFactory(file=out),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = "callbacksurvey") -> Any:
    return structlog.get_logger(name)
