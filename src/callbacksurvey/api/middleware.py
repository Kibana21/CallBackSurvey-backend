"""Request guards and access logging."""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from callbacksurvey.core.errors import problem_body
from callbacksurvey.core.logging import get_logger

BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
# CP-03 operations that take no request body in the contract (validate<Type>Version).
BODYLESS_SUFFIXES = ("/validate",)


class JsonContentTypeMiddleware:
    """Reject non-JSON bodies on /api routes with 415 UNSUPPORTED_MEDIA_TYPE."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] in BODY_METHODS
            and scope["path"].startswith("/api/")
            and not scope["path"].endswith(BODYLESS_SUFFIXES)
        ):
            ctype = ""
            for name, value in scope.get("headers", []):
                if name == b"content-type":
                    ctype = value.decode("latin-1").split(";")[0].strip().lower()
            if ctype != "application/json":
                import json

                body = json.dumps(problem_body(415, "UNSUPPORTED_MEDIA_TYPE")).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 415,
                        "headers": [
                            (b"content-type", b"application/problem+json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


class AccessLogMiddleware:
    """Logs method, route path, status and duration only (no query, headers or bodies)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.log = get_logger("callbacksurvey.access")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = {"code": 500}

        async def capture(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            self.log.info(
                "http_request",
                method=scope["method"],
                path=scope["path"],
                status=status["code"],
                duration_ms=round((time.perf_counter() - start) * 1000, 2),
            )


INTAKE_PATHS = frozenset({"/api/v1/callback-requests", "/api/v1/manual-callback-requests"})
INTAKE_MAX_BODY = 64 * 1024
# CP-03 draft saves: one configuration document set per request, at most 512 KiB (contract 0.4.0).
CONFIG_DRAFT_PREFIXES = (
    "/api/v1/program-versions/",
    "/api/v1/rule-set-versions/",
    "/api/v1/question-module-versions/",
    "/api/v1/conversation-profile-versions/",
    "/api/v1/survey-versions/",
)
CONFIG_MAX_BODY = 512 * 1024


def _limit_for(scope: Scope, default: int) -> int | None:
    path, method = scope["path"], scope["method"]
    if path in INTAKE_PATHS and method in BODY_METHODS:
        return default
    if method == "PUT" and path.startswith(CONFIG_DRAFT_PREFIXES):
        return CONFIG_MAX_BODY
    return None


class BodySizeLimitMiddleware:
    """413 PAYLOAD_TOO_LARGE for intake bodies above 64 KiB (AC-F002-004), checked on the
    declared length and on the bytes actually received."""

    def __init__(self, app: ASGIApp, limit: int = INTAKE_MAX_BODY) -> None:
        self.app, self.limit = app, limit

    async def _reject(self, send: Send) -> None:
        import json

        body = json.dumps(problem_body(413, "PAYLOAD_TOO_LARGE")).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/problem+json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = _limit_for(scope, self.limit) if scope["type"] == "http" else None
        if limit is None:
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", []):
            if name == b"content-length" and value.isdigit() and int(value) > limit:
                await self._reject(send)
                return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > limit:
                await self._reject(send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
