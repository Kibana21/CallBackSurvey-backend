"""Bearer access-token validation (FR-SEC-001, AC-F001-001; ADR-012).

RS256/ES256 only; issuer, audience, exp/nbf/iat with leeway; JWKS cached by kid and
refreshed at most once per minute on an unknown kid.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from jwt import PyJWK

ALGORITHMS = ["RS256", "ES256"]


class TokenRejectedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ValidatedToken:
    claims: dict[str, Any]


class JwksProvider:
    """Fetches keys from the issuer's discovery document (or an explicit JWKS URL)."""

    def __init__(self, issuer: str, jwks_url: str | None = None, min_refresh_seconds: int = 60):
        self.issuer = issuer.rstrip("/")
        self.jwks_url = jwks_url
        self.min_refresh = min_refresh_seconds
        self._keys: dict[str, PyJWK] = {}
        self._last_fetch = 0.0

    async def _fetch(self) -> None:
        async with httpx.AsyncClient(timeout=3.0) as client:
            url = self.jwks_url
            if url is None:
                disc = await client.get(f"{self.issuer}/.well-known/openid-configuration")
                disc.raise_for_status()
                url = str(disc.json()["jwks_uri"])
            resp = await client.get(url)
            resp.raise_for_status()
            keys: dict[str, PyJWK] = {}
            for k in resp.json().get("keys", []):
                if "kid" in k:
                    keys[str(k["kid"])] = PyJWK(k)
            self._keys = keys
            self._last_fetch = time.monotonic()

    async def get(self, kid: str) -> PyJWK | None:
        if kid not in self._keys and time.monotonic() - self._last_fetch >= self.min_refresh:
            try:
                await self._fetch()
            except Exception:
                return None
        return self._keys.get(kid)


class StaticKeys:
    """Test double: a fixed key set."""

    def __init__(self, keys: dict[str, PyJWK]) -> None:
        self._keys = keys

    async def get(self, kid: str) -> PyJWK | None:
        return self._keys.get(kid)


class TokenValidator:
    def __init__(self, keys: Any, issuer: str, audience: str, leeway: int = 60) -> None:
        self.keys, self.issuer, self.audience, self.leeway = (
            keys,
            issuer.rstrip("/"),
            audience,
            leeway,
        )

    async def validate(self, raw: str) -> ValidatedToken:
        try:
            header = jwt.get_unverified_header(raw)
        except jwt.PyJWTError:
            raise TokenRejectedError("malformed") from None
        if header.get("alg") not in ALGORITHMS:
            raise TokenRejectedError("algorithm_not_allowed")
        kid = header.get("kid")
        key = await self.keys.get(str(kid)) if kid else None
        if key is None:
            raise TokenRejectedError("unknown_key")
        try:
            claims = jwt.decode(
                raw,
                key=key,
                algorithms=ALGORITHMS,
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError:
            raise TokenRejectedError("expired") from None
        except jwt.InvalidAudienceError:
            raise TokenRejectedError("wrong_audience") from None
        except jwt.InvalidIssuerError:
            raise TokenRejectedError("wrong_issuer") from None
        except jwt.InvalidSignatureError:
            raise TokenRejectedError("bad_signature") from None
        except jwt.PyJWTError:
            raise TokenRejectedError("invalid") from None
        return ValidatedToken(claims)
