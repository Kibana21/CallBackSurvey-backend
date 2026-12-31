"""Test key material and token minting (never used outside tests)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWK
from jwt.algorithms import RSAAlgorithm

from callbacksurvey.modules.identity.tokens import StaticKeys, TokenValidator

ISSUER = "http://127.0.0.1:8090"
AUDIENCE = "callbacksurvey-api"
STAFF_CLIENT = "callbacksurvey-bff"
MACHINE_CLIENT = "synthetic-source-client"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "test-kid"


def _jwk(key: rsa.RSAPrivateKey, kid: str) -> PyJWK:
    data = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    data.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return PyJWK(data)


def validator() -> TokenValidator:
    return TokenValidator(StaticKeys({KID: _jwk(_KEY, KID)}), ISSUER, AUDIENCE, leeway=0)


def mint(
    sub: str = "synthetic:platform-admin",
    *,
    client: str = STAFF_CLIENT,
    groups: list[str] | None = None,
    name: str | None = "Synthetic Persona",
    ttl: int = 300,
    issuer: str = ISSUER,
    audience: str = AUDIENCE,
    key: str = "good",
    extra: dict[str, Any] | None = None,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "sub": sub,
        "azp": client,
        "iat": now - 10,
        "nbf": now - 10,
        "exp": now + ttl,
        "jti": uuid.uuid4().hex,
        "groups": groups or [],
    }
    if name:
        claims["name"] = name
    claims.update(extra or {})
    signing = _KEY if key == "good" else _OTHER_KEY
    return jwt.encode(claims, signing, algorithm="RS256", headers={"kid": KID})


def invalid_variants() -> dict[str, str | None]:
    return {
        "missing": None,
        "expired": mint(ttl=-120),
        "wrong_signature": mint(key="other"),
        "wrong_issuer": mint(issuer="https://evil.example.invalid"),
        "wrong_audience": mint(audience="someone-else"),
    }


def machine_token(client: str = MACHINE_CLIENT) -> str:
    return mint(
        sub=client,
        client=client,
        name=None,
        extra={"client_id": client, "scope": "callbacks.read callbacks.write"},
    )
