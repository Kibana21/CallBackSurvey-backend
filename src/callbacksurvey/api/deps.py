"""Request dependencies: database, organisation/audit context, authentication."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Request

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.logging import get_logger
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from callbacksurvey.modules.identity.credentials import (
    Classification,
    CredentialKind,
    classify,
    client_of,
    scopes_of,
)
from callbacksurvey.modules.identity.principals import StaffPrincipal, group_ids, upsert_principal
from callbacksurvey.modules.identity.tokens import TokenRejectedError, TokenValidator
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.sources.service import SourceRecord, find_by_binding

log = get_logger("callbacksurvey.auth")


@dataclass(frozen=True)
class OrgContext:
    organisation_id: uuid.UUID
    organisation_code: str
    writer: AuditWriter


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_db(request: Request) -> Database:
    db: Database | None = getattr(request.app.state, "db", None)
    if db is None:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE")
    return db


async def get_org(request: Request, db: Annotated[Database, Depends(get_db)]) -> OrgContext:
    cached: OrgContext | None = getattr(request.app.state, "org_ctx", None)
    if cached is not None:
        return cached
    settings: Settings = request.app.state.settings
    try:
        async with db.session() as s:
            org = await get_by_code(s, settings.organisation_code)
    except Exception:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE") from None
    if org is None or not org.active:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE")
    ctx = OrgContext(
        org.id,
        org.organisation_code,
        AuditWriter(
            org.id, org.organisation_code, settings.audit_checkpoint_every, request.app.state.clock
        ),
    )
    request.app.state.org_ctx = ctx
    return ctx


class RejectionSampler:
    """At most N `auth.token_rejected` events per reason per minute per process (P-07)."""

    def __init__(self, per_minute: int, clock: Any) -> None:
        self.per_minute, self.clock = per_minute, clock
        self._window: dict[str, tuple[int, int]] = {}

    def allow(self, reason: str) -> bool:
        minute = int(self.clock.now().timestamp() // 60)
        win, count = self._window.get(reason, (minute, 0))
        if win != minute:
            win, count = minute, 0
        if count >= self.per_minute:
            self._window[reason] = (win, count)
            return False
        self._window[reason] = (win, count + 1)
        return True


async def _audit_separately(db: Database, org: OrgContext, entry: AuditEntry) -> None:
    """Own short transaction; failure is logged, never masks the original response (P-08)."""
    try:
        async with db.unit_of_work() as s:
            await org.writer.append(s, entry)
    except Exception:
        log.error("audit_write_failed", action=entry.action)


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


@dataclass(frozen=True)
class SourcePrincipal:
    """An authenticated machine credential bound to exactly one registered source (§8)."""

    source: SourceRecord
    scopes: frozenset[str]

    @property
    def actor_ref(self) -> str:
        return f"source:{self.source.source_code}"


@dataclass(frozen=True)
class _Verified:
    claims: dict[str, Any]
    classification: Classification
    source: SourceRecord | None


async def _verify(request: Request, db: Database, org: OrgContext) -> _Verified:
    """Validate the bearer token and classify it (fail closed). Raises 401/429/503 problems."""
    settings: Settings = request.app.state.settings
    validator: TokenValidator = request.app.state.token_validator
    raw = _bearer(request)
    reason: str | None = None
    claims: dict[str, Any] = {}
    if raw is None:
        reason = "missing"
    else:
        try:
            claims = (await validator.validate(raw)).claims
        except TokenRejectedError as exc:
            reason = exc.reason
    source: SourceRecord | None = None
    c = Classification(CredentialKind.UNRECOGNISED, None)
    if reason is None:
        client = client_of(claims)
        if client is not None:
            try:
                async with db.session() as s:
                    source = await find_by_binding(
                        s, org.organisation_id, str(claims.get("iss", "")), client
                    )
            except Exception:
                raise ProblemError(503, "DEPENDENCY_UNAVAILABLE") from None
        c = classify(claims, settings.auth_staff_clients, source.id if source else None)
        if c.kind is CredentialKind.UNRECOGNISED:
            reason = "unrecognised_credential"
    limiter = request.app.state.rate_limiter
    if reason is not None:
        retry = limiter.check(f"client:{request.client.host if request.client else 'unknown'}")
        if retry is not None:
            raise ProblemError(429, "RATE_LIMITED", headers={"Retry-After": str(retry)})
        sampler: RejectionSampler = request.app.state.rejection_sampler
        if reason != "missing" and sampler.allow(reason):
            await _audit_separately(
                db,
                org,
                AuditEntry(
                    action="auth.token_rejected",
                    outcome="DENIED",
                    actor_type="ANONYMOUS",
                    actor_ref=None,
                    details={"reason": reason, "sampled": True},
                ),
            )
        raise ProblemError(401, "AUTH_REQUIRED", headers={"WWW-Authenticate": "Bearer"})
    return _Verified(claims, c, source if c.kind is CredentialKind.MACHINE else None)


def _route(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else request.url.path


async def _deny_source(
    request: Request, db: Database, org: OrgContext, source: SourceRecord, reason: str
) -> None:
    await _audit_separately(
        db,
        org,
        AuditEntry(
            action="access.denied",
            outcome="DENIED",
            actor_type="SOURCE",
            actor_ref=f"source:{source.source_code}",
            details={"reason": reason, "method": request.method, "route": _route(request)},
        ),
    )


async def _staff_principal(
    request: Request, db: Database, org: OrgContext, v: _Verified
) -> StaffPrincipal:
    settings: Settings = request.app.state.settings
    claims = v.claims
    subject = str(claims["sub"])
    retry_after = request.app.state.rate_limiter.check(f"subject:{subject}")
    if retry_after is not None:
        raise ProblemError(429, "RATE_LIMITED", headers={"Retry-After": str(retry_after)})
    groups_raw = claims.get(settings.auth_groups_claim, [])
    groups = tuple(sorted({str(g) for g in groups_raw})) if isinstance(groups_raw, list) else ()
    name = claims.get("name")
    try:
        async with db.unit_of_work() as s:
            pid = await upsert_principal(s, org.organisation_id, "USER", subject)
            gids = await group_ids(s, org.organisation_id, groups)
    except Exception:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE") from None
    return StaffPrincipal(
        principal_id=pid,
        subject=subject,
        groups=groups,
        display_name=str(name)[:128] if isinstance(name, str) else None,
        auth_mode="SYNTHETIC" if settings.auth_synthetic_enabled else "OIDC",
        group_principal_ids=gids,
    )


async def _source_principal(
    request: Request, db: Database, org: OrgContext, v: _Verified, scope: str
) -> SourcePrincipal:
    assert v.source is not None  # noqa: S101 - MACHINE classification implies a binding
    retry = request.app.state.rate_limiter.check(f"source:{v.source.id}")
    if retry is not None:
        raise ProblemError(429, "RATE_LIMITED", headers={"Retry-After": str(retry)})
    scopes = frozenset(scopes_of(v.claims))
    if scope not in scopes:
        await _deny_source(request, db, org, v.source, "missing_scope")
        raise ProblemError(403, "PERMISSION_DENIED")
    if not v.source.active:
        await _deny_source(request, db, org, v.source, "source_inactive")
        raise ProblemError(403, "SOURCE_INACTIVE")
    return SourcePrincipal(v.source, scopes)


async def _refuse_machine_on_staff_route(
    request: Request, db: Database, org: OrgContext, v: _Verified
) -> None:
    assert v.source is not None  # noqa: S101
    await _deny_source(request, db, org, v.source, "credential_type_not_permitted")
    raise ProblemError(403, "CREDENTIAL_TYPE_NOT_PERMITTED")


async def authenticate(
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    org: Annotated[OrgContext, Depends(get_org)],
) -> StaffPrincipal:
    v = await _verify(request, db, org)
    if v.classification.kind is CredentialKind.MACHINE:
        await _refuse_machine_on_staff_route(request, db, org, v)
    return await _staff_principal(request, db, org, v)


def require_source(scope: str) -> Any:
    """Machine-only dependency: bound, active source holding `scope` (AC-F002-003)."""

    async def dependency(
        request: Request,
        db: Annotated[Database, Depends(get_db)],
        org: Annotated[OrgContext, Depends(get_org)],
    ) -> SourcePrincipal:
        v = await _verify(request, db, org)
        if v.classification.kind is CredentialKind.STAFF:
            raise ProblemError(403, "CREDENTIAL_TYPE_NOT_PERMITTED")
        return await _source_principal(request, db, org, v, scope)

    dependency.__name__ = f"require_source_{scope.replace('.', '_')}"
    return Depends(dependency)


StaffDep = Annotated[StaffPrincipal, Depends(authenticate)]
DbDep = Annotated[Database, Depends(get_db)]
OrgDep = Annotated[OrgContext, Depends(get_org)]


# --- Authorisation (CP-01E) -------------------------------------------------------------

from callbacksurvey.modules.access.policy import ActiveAssignment, GrantIndex, decide  # noqa: E402
from callbacksurvey.modules.access.scope import ResourceScope  # noqa: E402
from callbacksurvey.modules.access.service import (  # noqa: E402
    Actor,
    Catalogue,
    active_assignments,
    load_catalogue,
)


@dataclass(frozen=True)
class AuthzContext:
    principal: StaffPrincipal
    assignments: list[ActiveAssignment]
    grants: GrantIndex
    org: OrgContext

    @property
    def actor(self) -> Actor:
        return Actor(self.principal.actor_ref, self.principal.subject, self.principal.groups)


async def get_catalogue(request: Request, db: Database) -> Catalogue:
    cached: Catalogue | None = getattr(request.app.state, "catalogue", None)
    if cached is None:
        async with db.session() as s:
            cached = await load_catalogue(s)
        request.app.state.catalogue = cached
    return cached


async def authorization_context(
    request: Request,
    principal: StaffPrincipal,
    db: Database,
    org: OrgContext,
) -> AuthzContext:
    """Loads active assignments per request (no cross-request cache: revocation is immediate)."""
    catalogue = await get_catalogue(request, db)
    now = request.app.state.clock.now()
    try:
        async with db.session() as s:
            assignments = await active_assignments(
                s,
                [principal.principal_id, *principal.group_principal_ids],
                org.organisation_code,
                now,
            )
    except Exception:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE") from None
    return AuthzContext(principal, assignments, catalogue.index, org)


async def _authorize(
    request: Request,
    principal: StaffPrincipal,
    db: Database,
    org: OrgContext,
    permission: str,
) -> AuthzContext:
    ctx = await authorization_context(request, principal, db, org)
    decision = decide(ctx.assignments, ctx.grants, permission, org.organisation_code)
    if not decision.allowed:
        await _audit_separately(
            db,
            org,
            AuditEntry(
                action="access.denied",
                outcome="DENIED",
                actor_type="STAFF",
                actor_ref=principal.actor_ref,
                details={
                    "permission": permission,
                    "method": request.method,
                    "route": _route(request),
                    "reason": decision.reason,
                },
            ),
        )
        if decision.reason == "out_of_scope":
            raise ProblemError(404, "NOT_FOUND")
        raise ProblemError(403, "PERMISSION_DENIED")
    return ctx


def require(permission: str) -> Any:
    async def dependency(
        request: Request,
        principal: StaffDep,
        db: DbDep,
        org: OrgDep,
    ) -> AuthzContext:
        return await _authorize(request, principal, db, org, permission)

    dependency.__name__ = f"require_{permission.replace('.', '_')}"
    return Depends(dependency)


async def enforce_resource_scope(
    request: Request,
    db: Database,
    ctx: AuthzContext,
    permission: str,
    resource: ResourceScope,
) -> None:
    """Per-object scope check: out of scope is indistinguishable from absent (404, audited)."""
    decision = decide(ctx.assignments, ctx.grants, permission, ctx.org.organisation_code, resource)
    if decision.allowed:
        return
    await _audit_separately(
        db,
        ctx.org,
        AuditEntry(
            action="access.denied",
            outcome="DENIED",
            actor_type="STAFF",
            actor_ref=ctx.principal.actor_ref,
            details={
                "permission": permission,
                "method": request.method,
                "route": _route(request),
                "reason": decision.reason,
            },
        ),
    )
    raise ProblemError(404, "NOT_FOUND")


async def audit_denial(
    request: Request, db: Database, ctx: AuthzContext, permission: str, reason: str
) -> None:
    """Record a refusal decided inside a command (its own transaction has been rolled back)."""
    await _audit_separately(
        db,
        ctx.org,
        AuditEntry(
            action="access.denied",
            outcome="DENIED",
            actor_type="STAFF",
            actor_ref=ctx.principal.actor_ref,
            details={
                "permission": permission,
                "method": request.method,
                "route": _route(request),
                "reason": reason,
            },
        ),
    )


@dataclass(frozen=True)
class CaseReader:
    """getCase accepts StaffOIDC (case.read) or SourceOAuth (callbacks.read)."""

    staff: AuthzContext | None
    source: SourcePrincipal | None


def require_case_reader() -> Any:
    async def dependency(request: Request, db: DbDep, org: OrgDep) -> CaseReader:
        v = await _verify(request, db, org)
        if v.classification.kind is CredentialKind.MACHINE:
            return CaseReader(None, await _source_principal(request, db, org, v, "callbacks.read"))
        principal = await _staff_principal(request, db, org, v)
        return CaseReader(await _authorize(request, principal, db, org, "case.read"), None)

    return Depends(dependency)


async def authenticated_context(
    request: Request, principal: StaffDep, db: DbDep, org: OrgDep
) -> AuthzContext:
    return await authorization_context(request, principal, db, org)


AuthnCtx = Annotated[AuthzContext, Depends(authenticated_context)]
