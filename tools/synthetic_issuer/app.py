"""Minimal OIDC provider for local/test (authorization code + PKCE S256, refresh,
client credentials for machine test tokens, revocation, end-session).

All client secrets come from the local environment (.env.local); nothing is hard-coded.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import secrets
import time
import uuid
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote_plus, urlencode

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from jwt.algorithms import RSAAlgorithm
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PERSONAS: list[dict[str, Any]] = json.loads((Path(__file__).with_name("personas.json")).read_text())


class IssuerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=(".env.local",), extra="ignore")

    app_env: str
    synthetic_issuer_url: str = "http://127.0.0.1:8090"
    synthetic_issuer_audience: str = "callbacksurvey-api"
    synthetic_issuer_bff_client_id: str = "callbacksurvey-bff"
    synthetic_issuer_bff_client_secret: str = Field(min_length=16)
    synthetic_issuer_redirect_uris: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000/auth/callback"]
    )
    synthetic_issuer_post_logout_uris: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000/signed-out"]
    )
    synthetic_issuer_machine_clients: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict
    )
    synthetic_issuer_access_ttl: int = 300
    synthetic_issuer_key_dir: str = ".local/synthetic-issuer"

    @field_validator(
        "synthetic_issuer_redirect_uris", "synthetic_issuer_post_logout_uris", mode="before"
    )
    @classmethod
    def _split_list(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [x.strip() for x in value.split(",") if x.strip()]
        return value

    @field_validator("synthetic_issuer_machine_clients", mode="before")
    @classmethod
    def _parse_clients(cls, value: Any) -> Any:
        if isinstance(value, str):
            return json.loads(value) if value.strip() else {}
        return value


class RefusedEnvironmentError(RuntimeError):
    pass


ISSUER_CSS = """
:root{color-scheme:light}
*{box-sizing:border-box}
body{margin:0;font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;
  background:#f5f7fa;color:#0f172a;font-size:14px;line-height:1.45}
main{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:32px 16px;
  border-top:3px solid #c8102e}
.card{width:100%;max-width:680px;background:#fff;border:1px solid #e3e8ef;border-radius:14px;
  box-shadow:0 1px 2px rgba(15,23,42,.04);padding:28px}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px}
.chip{margin-left:auto;font-size:11px;font-weight:600;letter-spacing:.06em;color:#92400e;
  background:#fef3c7;border:1px solid #fcd34d;border-radius:999px;padding:3px 9px}
h1{margin:22px 0 4px;font-size:20px;font-weight:600}
.lead{margin:0 0 18px;color:#475569}
ul{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));
  gap:10px}
@media (max-width:560px){ul{grid-template-columns:1fr}}
button{width:100%;display:flex;align-items:center;gap:12px;text-align:left;min-height:58px;
  padding:10px 14px;border:1px solid #e3e8ef;border-radius:10px;background:#fff;color:#0f172a;
  font:inherit;cursor:pointer}
button:hover{border-color:#c8102e;background:#fff5f7}
button:focus-visible{outline:2px solid #c8102e;outline-offset:2px}
.av{flex:none;width:32px;height:32px;border-radius:999px;background:#fde8ec;color:#a50e25;
  display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700}
.txt{display:flex;flex-direction:column;gap:2px;min-width:0}
.nm{font-weight:600}
.ds{font-size:12px;color:#64748b}
"""


def _load_key(key_dir: str) -> rsa.RSAPrivateKey:
    path = Path(key_dir) / "signing-key.pem"
    if path.exists():
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        assert isinstance(key, rsa.RSAPrivateKey)  # noqa: S101
        return key
    path.parent.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    return key


def create_issuer_app(settings: IssuerSettings | None = None) -> FastAPI:
    s = settings or IssuerSettings()
    if s.app_env not in {"local", "test"}:
        raise RefusedEnvironmentError("synthetic issuer runs only when APP_ENV is local or test")
    issuer = s.synthetic_issuer_url.rstrip("/")
    key = _load_key(s.synthetic_issuer_key_dir)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    kid = hashlib.sha256(json.dumps(public_jwk, sort_keys=True).encode()).hexdigest()[:16]
    public_jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    pending: dict[str, dict[str, Any]] = {}
    codes: dict[str, dict[str, Any]] = {}
    refresh: dict[str, dict[str, Any]] = {}
    personas = {p["key"]: p for p in PERSONAS}
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def sign(claims: dict[str, Any]) -> str:
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})

    def access_token(sub: str, client: str, extra: dict[str, Any]) -> str:
        now = int(time.time())
        return sign(
            {
                "iss": issuer,
                "aud": s.synthetic_issuer_audience,
                "sub": sub,
                "azp": client,
                "iat": now,
                "nbf": now,
                "exp": now + s.synthetic_issuer_access_ttl,
                "jti": uuid.uuid4().hex,
                **extra,
            }
        )

    def client_auth(request: Request, form: dict[str, str]) -> str:
        cid, secret = form.get("client_id"), form.get("client_secret")
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode()
            except Exception:
                raise HTTPException(401, "invalid_client") from None
            raw_id, _, raw_secret = decoded.partition(":")
            # RFC 6749 §2.3.1: credentials are form-urlencoded before Basic encoding.
            cid, secret = unquote_plus(raw_id), unquote_plus(raw_secret)
        if (
            cid == s.synthetic_issuer_bff_client_id
            and secret
            and secrets.compare_digest(secret, s.synthetic_issuer_bff_client_secret)
        ):
            return cid
        if (
            cid in s.synthetic_issuer_machine_clients
            and secret
            and secrets.compare_digest(secret, s.synthetic_issuer_machine_clients[cid])
        ):
            return cid
        raise HTTPException(401, "invalid_client")

    @app.get("/.well-known/openid-configuration")
    def discovery() -> dict[str, Any]:
        return {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "jwks_uri": f"{issuer}/jwks",
            "revocation_endpoint": f"{issuer}/revoke",
            "end_session_endpoint": f"{issuer}/end_session",
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code", "refresh_token", "client_credentials"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
        }

    @app.get("/jwks")
    def jwks() -> dict[str, Any]:
        return {"keys": [public_jwk]}

    @app.get("/static/issuer.css")
    def issuer_css() -> Response:
        """Static stylesheet for the persona selector (no inline styles; design-system §5)."""
        return Response(ISSUER_CSS, media_type="text/css", headers={"Cache-Control": "no-store"})

    @app.get("/authorize", response_class=HTMLResponse)
    def authorize(
        client_id: str,
        redirect_uri: str,
        response_type: str,
        state: str,
        code_challenge: str,
        code_challenge_method: str,
        nonce: str = "",
        scope: str = "openid",
    ) -> HTMLResponse:
        if client_id != s.synthetic_issuer_bff_client_id or redirect_uri not in (
            s.synthetic_issuer_redirect_uris
        ):
            raise HTTPException(400, "invalid_client_or_redirect_uri")
        if response_type != "code" or code_challenge_method != "S256" or not code_challenge:
            raise HTTPException(400, "pkce_s256_required")
        rid = secrets.token_urlsafe(24)
        pending[rid] = {
            "redirect_uri": redirect_uri,
            "state": state,
            "nonce": nonce,
            "challenge": code_challenge,
            "client_id": client_id,
            "scope": scope,
            "exp": time.time() + 300,
        }

        def initials(name: str) -> str:
            words = [w for w in name.replace("Synthetic ", "").split() if w]
            return "".join(w[0] for w in words[:2]).upper() or "U"

        options = "".join(
            f'<li><button type="submit" name="persona" value="{html.escape(p["key"])}">'
            f'<span class="av" aria-hidden="true">{html.escape(initials(p["name"]))}</span>'
            f'<span class="txt"><span class="nm">{html.escape(p["name"])}</span>'
            f'<span class="ds">{html.escape(p.get("description", ""))}</span></span>'
            "</button></li>"
            for p in PERSONAS
        )
        return HTMLResponse(
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Synthetic sign-in</title><link rel='stylesheet' href='/static/issuer.css'>"
            "</head><body><main><div class='card'><div class='brand'>"
            "<svg viewBox='0 0 36 36' width='32' height='32' role='img'"
            " aria-label='CallBackSurvey'>"
            "<rect width='36' height='36' rx='9' fill='#c8102e'/><path d='M24 12.5a8 8 0 1 0 0 11'"
            " fill='none' stroke='#fff' stroke-width='2.6' stroke-linecap='round'/>"
            "<circle cx='25.5' cy='18' r='2.2' fill='#ffd1d9'/></svg>"
            "<span>CallBackSurvey</span><span class='chip'>LOCAL / TEST ONLY</span></div>"
            "<h1>Synthetic sign-in (local/test only)</h1>"
            "<p class='lead'>Choose a synthetic persona. No real identity is used.</p>"
            f"<form method='post' action='/authorize/select'><input type='hidden' name='rid' "
            f"value='{rid}'><ul>{options}</ul></form></div></main></body></html>"
        )

    @app.post("/authorize/select")
    def select(rid: Annotated[str, Form()], persona: Annotated[str, Form()]) -> RedirectResponse:
        req = pending.pop(rid, None)
        if req is None or req["exp"] < time.time() or persona not in personas:
            raise HTTPException(400, "invalid_request")
        code = secrets.token_urlsafe(32)
        codes[code] = {**req, "persona": persona, "exp": time.time() + 60}
        query = urlencode({"code": code, "state": req["state"], "iss": issuer})
        return RedirectResponse(f"{req['redirect_uri']}?{query}", status_code=303)

    def persona_claims(p: dict[str, Any]) -> dict[str, Any]:
        claims: dict[str, Any] = {"name": p["name"], "groups": p["groups"]}
        if "email" in p:
            claims["email"] = p["email"]
        return claims

    @app.post("/token")
    async def token(request: Request) -> JSONResponse:
        form = {k: str(v) for k, v in (await request.form()).items()}
        client = client_auth(request, form)
        grant = form.get("grant_type")
        if grant == "authorization_code":
            entry = codes.pop(form.get("code", ""), None)
            if (
                entry is None
                or entry["exp"] < time.time()
                or entry["client_id"] != client
                or (form.get("redirect_uri") != entry["redirect_uri"])
            ):
                raise HTTPException(400, "invalid_grant")
            verifier = form.get("code_verifier", "")
            digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            if not verifier or digest.rstrip(b"=").decode() != entry["challenge"]:
                raise HTTPException(400, "invalid_grant")
            p = personas[entry["persona"]]
            return _tokens(p, client, entry["nonce"], entry["scope"])
        if grant == "refresh_token":
            r = refresh.pop(form.get("refresh_token", ""), None)
            if r is None or r["client_id"] != client:
                raise HTTPException(400, "invalid_grant")
            return _tokens(personas[r["persona"]], client, None, r["scope"])
        if grant == "client_credentials" and client in s.synthetic_issuer_machine_clients:
            return JSONResponse(
                {
                    "access_token": access_token(
                        client,
                        client,
                        {"client_id": client, "scope": "callbacks.read callbacks.write"},
                    ),
                    "token_type": "Bearer",
                    "expires_in": s.synthetic_issuer_access_ttl,
                }
            )
        raise HTTPException(400, "unsupported_grant_type")

    def _tokens(p: dict[str, Any], client: str, nonce: str | None, scope: str) -> JSONResponse:
        now = int(time.time())
        rt = secrets.token_urlsafe(32)
        refresh[rt] = {"persona": p["key"], "client_id": client, "scope": scope}
        body: dict[str, Any] = {
            "access_token": access_token(p["sub"], client, persona_claims(p)),
            "token_type": "Bearer",
            "expires_in": s.synthetic_issuer_access_ttl,
            "refresh_token": rt,
            "scope": scope,
        }
        id_claims: dict[str, Any] = {
            "iss": issuer,
            "aud": client,
            "sub": p["sub"],
            "iat": now,
            "exp": now + s.synthetic_issuer_access_ttl,
            **persona_claims(p),
        }
        if nonce:
            id_claims["nonce"] = nonce
        body["id_token"] = sign(id_claims)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @app.post("/revoke")
    async def revoke(request: Request) -> JSONResponse:
        form = {k: str(v) for k, v in (await request.form()).items()}
        client_auth(request, form)
        refresh.pop(form.get("token", ""), None)
        return JSONResponse({})

    @app.get("/end_session", response_model=None)
    def end_session(post_logout_redirect_uri: str | None = None) -> RedirectResponse | JSONResponse:
        if post_logout_redirect_uri and post_logout_redirect_uri in (
            s.synthetic_issuer_post_logout_uris
        ):
            return RedirectResponse(post_logout_redirect_uri, status_code=303)
        return JSONResponse({"status": "signed_out"})

    return app
