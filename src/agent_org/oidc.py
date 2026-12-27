"""Optional OIDC browser login for the shared gateway. No provider roles are used."""

import asyncio
import os
import secrets
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from time import monotonic
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from agent_org.ui.auth import WebConfig

CALLBACK = "/oauth/login/callback"
COOKIE = "org_oidc"


def endpoint(value: str) -> str:
    url = urlsplit(value)
    if (
        not url.hostname
        or url.username is not None
        or url.fragment
        or url.query
        or "\\" in value
        or any(c.isspace() for c in value)
        or not (
            url.scheme == "https"
            or url.scheme == "http"
            and url.hostname in ("127.0.0.1", "localhost", "::1")
        )
    ):
        raise ValueError("OIDC 需要 HTTPS 或本機回環網址。")
    return value


@lru_cache(maxsize=4)
def keys(url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(url, timeout=5)


@dataclass(frozen=True)
class Flow:
    state: str
    verifier: str
    nonce: str
    deadline: float
    token_url: str
    jwks: str


class Login:
    def __init__(self, config: WebConfig) -> None:
        self.issuer = os.environ.get("ORG_OIDC_ISSUER", "")
        self.client_id = os.environ.get("ORG_OIDC_CLIENT_ID", "")
        self.secret = os.environ.get("ORG_OIDC_CLIENT_SECRET", "")
        self.redirect = (config.public_origin or "") + config.base_path + CALLBACK
        self.flows: dict[str, Flow] = {}
        if self.issuer or self.client_id or self.secret:
            if not self.client_id or not config.public_origin:
                raise ValueError("OIDC 需要 ORG_PUBLIC_ORIGIN 和 ORG_OIDC_CLIENT_ID。")
            endpoint(self.issuer)
            endpoint(self.redirect)

    async def begin(self) -> tuple[str, str]:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            response = await client.get(
                self.issuer.rstrip("/") + "/.well-known/openid-configuration"
            )
            doc = response.raise_for_status().json()
        if not isinstance(doc, dict) or doc.get("issuer") != self.issuer:
            raise ValueError
        url = endpoint(doc["authorization_endpoint"])
        now = monotonic()
        self.flows = {k: v for k, v in self.flows.items() if v.deadline > now}
        if len(self.flows) >= 256:
            self.flows.pop(next(iter(self.flows)))
        cookie = secrets.token_urlsafe(32)
        flow = Flow(
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(48),
            secrets.token_urlsafe(32),
            now + 600,
            endpoint(doc["token_endpoint"]),
            endpoint(doc["jwks_uri"]),
        )
        self.flows[cookie] = flow
        challenge = (
            urlsafe_b64encode(sha256(flow.verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        query = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": self.redirect,
                "scope": " ".join(
                    ["openid"]
                    + [
                        s
                        for s in ("profile", "email")
                        if s in (doc.get("scopes_supported") or [])
                    ]
                )
                if isinstance(doc.get("scopes_supported"), list)
                else "openid profile email",
                "state": flow.state,
                "nonce": flow.nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return cookie, url + "?" + query

    async def finish(self, cookie: str, query: dict[str, str]) -> tuple[str, str]:
        flow = self.flows.pop(cookie, None)
        if (
            not flow
            or flow.deadline <= monotonic()
            or flow.state != query.get("state")
            or query.get("iss", self.issuer) != self.issuer
            or "error" in query
            or not query.get("code")
        ):
            raise ValueError
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            response = await client.post(
                flow.token_url,
                auth=(self.client_id, self.secret)
                if self.secret
                else httpx.USE_CLIENT_DEFAULT,
                data={
                    "grant_type": "authorization_code",
                    "client_id": self.client_id,
                    "code": query["code"],
                    "redirect_uri": self.redirect,
                    "code_verifier": flow.verifier,
                },
            )
            encoded = response.raise_for_status().json()["id_token"]
        if not isinstance(encoded, str):
            raise TypeError
        return await asyncio.to_thread(self.validate, flow, encoded)

    def validate(self, flow: Flow, encoded: str) -> tuple[str, str]:
        key = keys(flow.jwks).get_signing_key_from_jwt(encoded).key
        claims: dict[str, Any] = jwt.decode(
            encoded,
            key,
            algorithms=["RS256"],
            issuer=self.issuer,
            audience=self.client_id,
            options={"require": ["iss", "sub", "iat", "exp", "aud", "nonce"]},
        )
        multiple = isinstance(claims["aud"], list) and len(claims["aud"]) > 1
        if (
            not claims["sub"]
            or claims["nonce"] != flow.nonce
            or ((multiple or "azp" in claims) and claims.get("azp") != self.client_id)
        ):
            raise ValueError
        email = claims.get("email") if claims.get("email_verified") is True else None
        return claims["sub"], email if isinstance(email, str) else ""
