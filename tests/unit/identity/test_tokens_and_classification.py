"""Covers AC-F001-001 (token validation) and AC-F001-004 (classification, fail closed)."""

from __future__ import annotations

import uuid

import pytest

from callbacksurvey.modules.identity.credentials import CredentialKind, classify
from callbacksurvey.modules.identity.tokens import TokenRejectedError
from tests.support import tokens

STAFF = ["callbacksurvey-bff"]
BOUND = {"synthetic-source-client": uuid.UUID("00000000-0000-4000-8000-0000000000a1")}


async def test_valid_staff_token_accepted() -> None:
    claims = (await tokens.validator().validate(tokens.mint())).claims
    assert claims["sub"] == "synthetic:platform-admin"


@pytest.mark.parametrize(
    ("variant", "reason"),
    [
        ("expired", "expired"),
        ("wrong_signature", "bad_signature"),
        ("wrong_issuer", "wrong_issuer"),
        ("wrong_audience", "wrong_audience"),
    ],
)
async def test_invalid_tokens_rejected(variant: str, reason: str) -> None:
    raw = tokens.invalid_variants()[variant]
    assert raw is not None
    with pytest.raises(TokenRejectedError) as exc:
        await tokens.validator().validate(raw)
    assert exc.value.reason == reason


async def test_malformed_and_unknown_key_rejected() -> None:
    v = tokens.validator()
    with pytest.raises(TokenRejectedError):
        await v.validate("not-a-jwt")
    import jwt

    bad = jwt.encode({"sub": "x"}, "secret-value-for-hs256-test-only", algorithm="HS256")
    with pytest.raises(TokenRejectedError) as exc:
        await v.validate(bad)
    assert exc.value.reason == "algorithm_not_allowed"


@pytest.mark.parametrize(
    ("claims", "kind"),
    [
        ({"azp": "callbacksurvey-bff", "scope": "openid profile"}, CredentialKind.STAFF),
        ({"azp": "synthetic-source-client", "scope": "callbacks.read"}, CredentialKind.MACHINE),
        ({"client_id": "synthetic-source-client"}, CredentialKind.MACHINE),
        # fail-closed cases: never staff
        ({"azp": "unknown-client"}, CredentialKind.UNRECOGNISED),
        ({}, CredentialKind.UNRECOGNISED),
        ({"azp": "callbacksurvey-bff", "scope": "callbacks.write"}, CredentialKind.UNRECOGNISED),
        ({"azp": "callbacksurvey-bff", "client_id": "other"}, CredentialKind.UNRECOGNISED),
        ({"client_id": "unknown-machine", "scope": "callbacks.read"}, CredentialKind.UNRECOGNISED),
    ],
)
def test_classification(claims: dict[str, str], kind: CredentialKind) -> None:
    """AC-F001-004 with the CP-02 registry binding (access-control-model §8.3)."""
    client = claims.get("azp") or claims.get("client_id")
    bound = BOUND.get(str(client)) if client else None
    assert classify(claims, STAFF, bound).kind is kind


def test_bound_staff_client_is_contradictory() -> None:
    """A registry binding equal to a staff client is never trusted either way (fail closed)."""
    bound = uuid.UUID("00000000-0000-4000-8000-0000000000a2")
    assert classify({"azp": "callbacksurvey-bff"}, STAFF, bound).kind is CredentialKind.UNRECOGNISED
