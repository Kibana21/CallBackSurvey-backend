"""Request guards and access logging."""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from callbacksurvey.core.errors import problem_body
from callbacksurvey.core.logging import get_logger

BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


class JsonContentTypeMiddleware:
    """Reject non-JSON bodies on /api routes with 415 UNSUPPORTED_MEDIA_TYPE."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] in BODY_METHODS
            and scope["path"].startswith("/api/")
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
