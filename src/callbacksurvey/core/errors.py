"""Problem+json error model (FR-SEC-006, AC-F001-018).

Problem bodies never contain stack traces, SQL, file paths, hostnames or submitted values.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from callbacksurvey.core.correlation import current_correlation_id
from callbacksurvey.core.logging import get_logger

PROBLEM_MEDIA_TYPE = "application/problem+json"

TITLES: dict[str, str] = {
    "AUTH_REQUIRED": "Authentication required",
    "PERMISSION_DENIED": "Permission denied",
    "CREDENTIAL_TYPE_NOT_PERMITTED": "Credential type not permitted",
    "SELF_ASSIGNMENT_FORBIDDEN": "Self-assignment forbidden",
    "NOT_FOUND": "Not found",
    "METHOD_NOT_ALLOWED": "Method not allowed",
    "MALFORMED_REQUEST": "Malformed request",
    "UNSUPPORTED_MEDIA_TYPE": "Unsupported media type",
    "VALIDATION_FAILED": "Validation failed",
    "CONFLICT": "Conflict",
    "VERSION_CONFLICT": "Version conflict",
    "SOD_CONFLICT": "Separation-of-duties conflict",
    "DUPLICATE_ASSIGNMENT": "Duplicate assignment",
    "ALREADY_REVOKED": "Already revoked",
    "IDEMPOTENCY_CONFLICT": "Request conflicts with an earlier request using the same reference",
    "SOURCE_INACTIVE": "Source system is not active",
    "PROGRAM_NOT_PERMITTED": "Program not permitted for this source",
    "PAYLOAD_TOO_LARGE": "Payload too large",
    "INVALID_STATE_TRANSITION": "Invalid state transition",
    # CP-04 (conversation tests; contract cp04-api-and-tool-contracts.md §2.6)
    "SURVEY_VERSION_UNAVAILABLE": "The pinned survey version is on hold or withdrawn",
    "SURVEY_NOT_TESTABLE": "This survey version cannot be run",
    "STALE_TURN": "The conversation has moved on since this reply was prepared",
    "TEST_ENDED": "This test conversation has ended",
    "CONTEXT_BUDGET_EXCEEDED": "The conversation context is larger than the budget",
    "DELIVERY_MODE_NOT_SUPPORTED": "The delivery mode is not supported here",
    "ALREADY_CANCELLED": "Case already cancelled",
    "CANCEL_ALREADY_REQUESTED": "Cancellation has already been requested",
    "DUPLICATE_SOURCE": "Source code already registered",
    "IDENTITY_BINDING_CONFLICT": "Identity binding conflict",
    # CP-03 configuration lifecycle (configuration-authoring.md §8.4)
    "DRAFT_EXISTS": "A draft version already exists",
    "CANDIDATE_EXISTS": "Another version is already submitted or approved",
    "VALIDATION_BLOCKED": "Validation errors block submission",
    "WARNINGS_NOT_ACKNOWLEDGED": "Validation warnings have not been acknowledged",
    "EVIDENCE_MISSING": "Required release evidence is missing",
    "CONTENT_HASH_MISMATCH": "The reviewed content does not match the stored content",
    "PUBLISH_BLOCKED": "Publish checks failed",
    "IN_USE": "The version is still in use",
    "HOLD_EXISTS": "The version is already on hold",
    "NO_ACTIVE_HOLD": "The version is not on hold",
    "RATE_LIMITED": "Rate limited",
    "DEPENDENCY_UNAVAILABLE": "Dependency unavailable",
    "INTERNAL_ERROR": "Internal error",
}


class ProblemError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str | None = None,
        errors: list[dict[str, str]] | None = None,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        if code not in TITLES:
            raise ValueError(f"unknown problem code {code}")
        self.status = status
        self.code = code
        self.detail = detail
        self.errors = errors
        self.headers = headers or {}
        self.extra = extra or {}


def problem_body(
    status: int, code: str, detail: str | None = None, errors: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": f"urn:callbacksurvey:problem:{code.lower()}",
        "title": TITLES[code],
        "status": status,
        "code": code,
        "correlation_id": current_correlation_id(),
    }
    if detail:
        body["detail"] = detail
    if errors is not None:
        body["errors"] = errors[:100]
    return body


def problem_response(
    status: int,
    code: str,
    detail: str | None = None,
    errors: list[dict[str, str]] | None = None,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    return JSONResponse(
        {**problem_body(status, code, detail, errors), **(extra or {})},
        status_code=status,
        media_type=PROBLEM_MEDIA_TYPE,
        headers=headers,
    )


def _pointer(loc: tuple[Any, ...]) -> str:
    parts = [str(p) for p in loc]
    if parts and parts[0] in {"body", "query", "path", "header"}:
        source, rest = parts[0], parts[1:]
        prefix = "" if source == "body" else f"/{source}"
        return prefix + "".join("/" + p.replace("~", "~0").replace("/", "~1") for p in rest) or "/"
    return "/" + "/".join(parts)


# Pydantic error types -> contract 422 codes (04-contracts/README.md). Unknown types pass through.
VALIDATION_CODES = {
    "extra_forbidden": "unknown_field",
    "missing": "required",
    "string_pattern_mismatch": "pattern",
    "string_too_short": "min_length",
    "string_too_long": "max_length",
    "too_short": "min_properties",
    "too_long": "max_properties",
    "greater_than_equal": "minimum",
    "less_than_equal": "maximum",
    "literal_error": "enum",
    "enum": "enum",
    "string_type": "type",
    "int_type": "type",
    "int_parsing": "type",
    "bool_type": "type",
    "bool_parsing": "type",
    "dict_type": "type",
    "list_type": "type",
    "model_type": "type",
    "uuid_parsing": "format",
    "datetime_parsing": "format",
}


def _code(pydantic_type: str) -> str:
    return VALIDATION_CODES.get(pydantic_type, pydantic_type)


def _validation_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        return problem_response(500, "INTERNAL_ERROR")
    errs = exc.errors()
    if any(e.get("type") == "json_invalid" for e in errs):
        return problem_response(400, "MALFORMED_REQUEST")
    items = [
        {"pointer": _pointer(tuple(e.get("loc", ()))), "code": _code(str(e.get("type")))}
        for e in errs
    ]
    return problem_response(422, "VALIDATION_FAILED", errors=items)


def _problem_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ProblemError):
        return problem_response(500, "INTERNAL_ERROR")
    return problem_response(exc.status, exc.code, exc.detail, exc.errors, exc.headers, exc.extra)


def _http_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        return problem_response(500, "INTERNAL_ERROR")
    if exc.status_code == 404:
        return problem_response(404, "NOT_FOUND")
    if exc.status_code == 405:
        # Standard method-not-allowed semantics (RFC 9110 §15.5.6), including Allow.
        allow = (exc.headers or {}).get("Allow") or (exc.headers or {}).get("allow")
        return problem_response(
            405, "METHOD_NOT_ALLOWED", headers={"Allow": allow} if allow else None
        )
    if exc.status_code == 415:
        return problem_response(415, "UNSUPPORTED_MEDIA_TYPE")
    if exc.status_code == 401:
        return problem_response(401, "AUTH_REQUIRED")
    if exc.status_code == 403:
        return problem_response(403, "PERMISSION_DENIED")
    return problem_response(500, "INTERNAL_ERROR")


def _unhandled(_: Request, exc: Exception) -> JSONResponse:
    get_logger("callbacksurvey.errors").error("unhandled_exception", error_type=type(exc).__name__)
    return problem_response(500, "INTERNAL_ERROR")


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _validation_handler)
    app.add_exception_handler(ProblemError, _problem_handler)
    app.add_exception_handler(StarletteHTTPException, _http_handler)
    app.add_exception_handler(Exception, _unhandled)
