"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from callbacksurvey import __version__
from callbacksurvey.api.deps import RejectionSampler
from callbacksurvey.api.middleware import (
    AccessLogMiddleware,
    BodySizeLimitMiddleware,
    JsonContentTypeMiddleware,
)
from callbacksurvey.api.routers import (
    access,
    assignment,
    audit,
    cases,
    configuration,
    conversation,
    health,
    intake,
    me,
    sources,
    studio,
)
from callbacksurvey.core.clock import Clock, SystemClock
from callbacksurvey.core.config import (
    ConfigurationError,
    Settings,
    api_runtime_errors,
    get_settings,
)
from callbacksurvey.core.correlation import CorrelationMiddleware
from callbacksurvey.core.crypto import Keyring
from callbacksurvey.core.db import Database, build_engine
from callbacksurvey.core.dbtarget import resolve_database_target
from callbacksurvey.core.errors import install_error_handlers
from callbacksurvey.core.logging import configure_logging
from callbacksurvey.core.ratelimit import RateLimiter
from callbacksurvey.modules.identity.tokens import JwksProvider, TokenValidator


def create_app(
    settings: Settings | None = None,
    database: Database | None = None,
    token_validator: TokenValidator | None = None,
    clock: Clock | None = None,
    keyring: Keyring | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    runtime_errors = api_runtime_errors(settings)
    if keyring is not None:  # injected (tests): only the key presence checks are satisfied
        runtime_errors = [
            e for e in runtime_errors if not e.startswith(("context_kek", "dedupe_hmac_key"))
        ]
    if runtime_errors:
        raise ConfigurationError(runtime_errors)
    clock = clock or SystemClock()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        owned = database is None
        db = database
        if db is None:
            target = resolve_database_target(
                settings.app_database_url.get_secret_value(),
                test_mode=settings.app_env == "test",
            )
            db = Database(build_engine(target), target)
            # Test destination is validated on a live connection before serving.
            await db.verify_destination()
        app.state.db = db
        try:
            yield
        finally:
            if owned:
                await db.dispose()

    docs = settings.is_local_or_test
    app = FastAPI(
        title="CallBackSurvey API",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    app.state.clock = clock
    app.state.keyring = keyring or Keyring.from_settings(settings)
    app.state.token_validator = token_validator or TokenValidator(
        JwksProvider(settings.auth_issuer, settings.auth_jwks_url),
        settings.auth_issuer,
        settings.auth_audience,
        settings.auth_leeway_seconds,
    )
    app.state.rejection_sampler = RejectionSampler(settings.token_rejection_audit_per_minute, clock)
    app.state.rate_limiter = RateLimiter(settings.rate_limit_per_minute, clock)
    if database is not None:
        app.state.db = database
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(me.router)
    app.include_router(access.router)
    app.include_router(audit.router)
    app.include_router(sources.router)
    app.include_router(intake.router)
    app.include_router(cases.router)
    app.include_router(configuration.router)
    app.include_router(studio.router)
    app.include_router(assignment.router)
    app.include_router(conversation.router)
    # Middleware order: outermost added last.
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(JsonContentTypeMiddleware)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(CorrelationMiddleware)
    return app
