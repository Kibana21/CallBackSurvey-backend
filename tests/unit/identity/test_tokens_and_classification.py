"""Covers AC-F001-001 (token validation) and AC-F001-004 (classification, fail closed)."""

from __future__ import annotations

import pytest

from callbacksurvey.modules.identity.credentials import CredentialKind, classify
from callbacksurvey.modules.identity.tokens import TokenRejectedError
from tests.support import tokens

STAFF = ["callbacksurvey-bff"]
MACHINE = {"synthetic-source-client": "SYNTH_SOURCE"}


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
    assert classify(claims, STAFF, MACHINE).kind is kind
