"""Covers AC-F001-003 (policy scope decision table) and SoD rules (AC-F001-007, unit level)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import decode_cursor, encode_cursor
from callbacksurvey.core.ratelimit import RateLimiter
from callbacksurvey.modules.access import seed_v1
from callbacksurvey.modules.access.policy import ActiveAssignment, Grant, decide, index_grants
from callbacksurvey.modules.access.scope import ResourceScope, Scope, overlaps
from callbacksurvey.modules.access.sod import check_assignment
from callbacksurvey.modules.access.synthetic_seed import SEED

ORG = "SYNTH_ORG"
GRANTS = index_grants([Grant(r, p, lvl, st) for r, p, lvl, st in seed_v1.ROLE_PERMISSIONS])


def _a(role: str, **dims: tuple[str, ...] | None) -> ActiveAssignment:
    return ActiveAssignment(uuid.uuid4(), role, Scope(ORG, **dims))


SG_OPS = _a("OPERATIONS_OFFICER", market_codes=("SG",))
ALL_OPS = _a("OPERATIONS_OFFICER")
PROG_OPS = _a("OPERATIONS_OFFICER", program_codes=("P1",))
SRC_OPS = _a("OPERATIONS_OFFICER", source_codes=("S1",))


@pytest.mark.parametrize(
    ("assignments", "permission", "resource", "allowed", "reason"),
    [
        ([SG_OPS], "case.read", ResourceScope(ORG, market_code="SG"), True, "granted"),
        ([SG_OPS], "case.read", ResourceScope(ORG, market_code="MY"), False, "out_of_scope"),
        ([ALL_OPS], "case.read", ResourceScope(ORG, market_code="MY"), True, "granted"),
        ([PROG_OPS], "case.read", ResourceScope(ORG, program_code="P1"), True, "granted"),
        ([PROG_OPS], "case.read", ResourceScope(ORG, program_code="P2"), False, "out_of_scope"),
        ([SRC_OPS], "case.read", ResourceScope(ORG, source_code="S1"), True, "granted"),
        ([SRC_OPS], "case.read", ResourceScope(ORG, source_code="S2"), False, "out_of_scope"),
        # missing required attribute never matches "all"
        (
            [ALL_OPS],
            "case.read",
            ResourceScope(ORG, required=("market_code",)),
            False,
            "out_of_scope",
        ),
        (
            [SG_OPS],
            "case.read",
            ResourceScope("OTHER_ORG", market_code="SG"),
            False,
            "out_of_scope",
        ),
        ([SG_OPS], "access.admin", None, False, "no_permission"),
        ([_a("PLATFORM_ADMIN")], "access.admin", None, True, "granted"),
        ([_a("PLATFORM_ADMIN")], "access.admin", ResourceScope("OTHER_ORG"), False, "out_of_scope"),
        ([_a("PLATFORM_ADMIN")], "audit.read", None, False, "no_permission"),
        ([_a("PLATFORM_ADMIN")], "evidence.read", None, False, "no_permission"),
        ([_a("AUDITOR")], "audit.read", None, True, "granted"),
        (
            [_a("COMPLIANCE_REVIEWER", market_codes=("SG",))],
            "review.decide",
            ResourceScope(ORG, market_code="SG"),
            False,
            "out_of_scope",
        ),  # T without object check
        ([], "access.read", None, False, "no_permission"),
    ],
)
def test_policy_decision_table(
    assignments: list[ActiveAssignment],
    permission: str,
    resource: ResourceScope | None,
    allowed: bool,
    reason: str,
) -> None:
    d = decide(assignments, GRANTS, permission, ORG, resource)
    assert (d.allowed, d.reason) == (allowed, reason)


def test_object_level_grant_requires_object_check() -> None:
    rev = _a("COMPLIANCE_REVIEWER", market_codes=("SG",))
    d = decide(
        [rev],
        GRANTS,
        "review.decide",
        ORG,
        ResourceScope(ORG, market_code="SG"),
        object_check=lambda a: a is rev,
    )
    assert d.allowed
    assert d.scope_level == "T"


def test_scope_overlap() -> None:
    assert overlaps(Scope(ORG, ("SG",)), Scope(ORG))
    assert not overlaps(Scope(ORG, ("SG",)), Scope(ORG, ("MY",)))
    assert overlaps(Scope(ORG, ("SG", "MY")), Scope(ORG, ("MY",), ("P1",)))


@pytest.mark.parametrize(
    ("new_role", "new_scope", "existing", "rule"),
    [
        (
            "SURVEY_CHECKER",
            Scope(ORG, ("SG",)),
            [_a("SURVEY_MAKER", market_codes=("SG",))],
            "SOD-001",
        ),
        ("SURVEY_CHECKER", Scope(ORG, ("MY",)), [_a("SURVEY_MAKER", market_codes=("SG",))], None),
        ("SURVEY_MAKER", Scope(ORG), [_a("SURVEY_CHECKER", market_codes=("SG",))], "SOD-001"),
        ("COMPLIANCE_REVIEWER", Scope(ORG), [_a("PLATFORM_ADMIN")], "SOD-003"),
        ("AUDITOR", Scope(ORG), [_a("PLATFORM_ADMIN")], "SOD-003"),
        ("PLATFORM_ADMIN", Scope(ORG), [_a("SUPERVISOR")], "SOD-003"),
        ("PLATFORM_ADMIN", Scope(ORG), [_a("OPERATIONS_OFFICER")], None),
    ],
)
def test_sod_rules(
    new_role: str, new_scope: Scope, existing: list[ActiveAssignment], rule: str | None
) -> None:
    assert check_assignment(new_role, new_scope, existing, GRANTS) == rule


def test_rate_limiter_window_and_retry_after() -> None:
    clock = FakeClock()
    rl = RateLimiter(5, clock)
    assert all(rl.check("k") is None for _ in range(5))
    retry = rl.check("k")
    assert retry is not None
    assert retry >= 1
    clock.advance(retry)
    assert rl.check("k") is None


@pytest.mark.parametrize("into_the_minute", [0.0, 0.4, 18.38, 41.62, 59.0, 59.61, 59.999])
def test_the_wait_given_is_never_shorter_than_needed(into_the_minute: float) -> None:
    """AC-F001-020 / AC-F004-098: a caller who waits exactly the number of seconds the service
    gave is allowed again. (Found in Milestone 4: the wait was rounded down, so a person who
    pressed "Try again" when the countdown ended could be up to a second early and was refused
    a second time.)"""
    clock = FakeClock()
    clock.advance(into_the_minute)
    rl = RateLimiter(3, clock)
    assert all(rl.check("k") is None for _ in range(3))
    wait = rl.check("k")
    assert wait is not None
    assert 1 <= wait <= 60
    assert wait >= 60 - into_the_minute  # never shorter than what is left of the minute
    assert wait < 60 - into_the_minute + 1  # and never a whole second longer
    clock.advance(wait)
    assert rl.check("k") is None


def test_cursor_round_trip_and_rejection() -> None:
    assert decode_cursor(encode_cursor({"s": 5}), ("s",)) == {"s": 5}
    for bad in ("not-base64!!", encode_cursor({"x": 1})):
        with pytest.raises(ProblemError):
            decode_cursor(bad, ("s",))


def test_seed_matches_issuer_personas() -> None:
    personas = json.loads(
        (Path(__file__).resolve().parents[3] / "tools/synthetic_issuer/personas.json").read_text()
    )
    subs = {p["sub"] for p in personas}
    groups = {g for p in personas for g in p["groups"]}
    for ptype, ref, _role, _m in SEED:
        assert ref in (subs if ptype == "USER" else groups)
