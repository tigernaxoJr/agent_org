"""MCP authorization for the configured Cortex server, with a pre-registered public client."""

import base64
import hashlib
import os
import re
import secrets
from dataclasses import dataclass
from time import monotonic
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from agent_org.accounts import ENTERPRISE
from agent_org.cortex import _COMPANY, _PERSONAL

CALLBACK = "/oauth/cortex/callback"


@dataclass(frozen=True)
class Flow:
    state: str
    verifier: str
    role: str
    uid: int
    revision: int
    deadline: float
    redirect: str


class CortexOAuth:
    def __init__(self, url: str) -> None:
        self.url = url
        self.backend = url.removesuffix("/api/v1/mcp")
        self.issuer = os.environ.get("ORG_CORTEX_OAUTH_ISSUER", self.backend).rstrip(
            "/"
        )
        self.client_id = os.environ.get("ORG_CORTEX_CLIENT_ID", "agent-org")
        self.pending: dict[str, Flow] = {}

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False)

    async def discover(self) -> set[str]:
        # Internal Docker transport may differ from the public browser address.
        # Never send a request or open a URL chosen by untrusted metadata.
        for endpoint in (self.url, self.issuer):
            parsed = urlsplit(endpoint)
            host = parsed.hostname or ""
            local = host in ("localhost", "127.0.0.1", "::1")
            if (
                not host
                or parsed.username is not None
                or parsed.query
                or parsed.fragment
                or not (
                    parsed.scheme == "https"
                    or parsed.scheme == "http"
                    and (
                        local or endpoint == self.issuer and host.endswith(".localhost")
                    )
                )
            ):
                raise ValueError("需要安全的 Cortex 服務網址。")
        if not self.url.endswith("/api/v1/mcp"):
            raise ValueError("請設定完整 Cortex MCP 端點。")
        async with self.client() as client:
            probe = await client.post(
                self.url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            path = "/.well-known/oauth-protected-resource"
            header = probe.headers.get("WWW-Authenticate", "")
            if (
                probe.status_code != 401
                or f'resource_metadata="{self.issuer}{path}"' not in header
            ):
                raise ValueError("此服務未提供預期的 MCP 授權資訊。")
            resource = (await client.get(self.backend + path)).raise_for_status().json()
            if resource.get(
                "resource"
            ) != self.issuer + "/api/v1/mcp" or self.issuer not in resource.get(
                "authorization_servers", []
            ):
                raise ValueError("Cortex 授權服務不符。")
            path = "/.well-known/oauth-authorization-server"
            metadata = (await client.get(self.backend + path)).raise_for_status().json()
            if (
                metadata.get("issuer") != self.issuer
                or metadata.get("authorization_endpoint")
                != self.issuer + "/oauth/authorize"
                or metadata.get("token_endpoint") != self.issuer + "/oauth/token"
                or "S256" not in metadata.get("code_challenge_methods_supported", [])
            ):
                raise ValueError("Cortex 授權端點或 PKCE 不符。")
            return set(resource["scopes_supported"])

    async def begin(
        self, session: str, user: dict[str, Any], role: str, origin: str
    ) -> str:
        policy = user["capabilities"]["cortex"]
        if not policy["enabled"] or not self.url:
            raise PermissionError
        if not isinstance(role, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", role):
            raise ValueError("無效的職位。")
        tools = await self.discover() & (
            _COMPANY if user["uid"] == ENTERPRISE else _PERSONAL
        )
        if not tools:
            raise ValueError("Cortex 未提供此工作區可用的工具。")
        now = monotonic()
        self.pending = {s: f for s, f in self.pending.items() if f.deadline > now}
        flow = Flow(
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(48),
            role,
            user["uid"],
            policy["revision"],
            now + 600,
            origin + CALLBACK,
        )
        self.pending[session] = flow
        challenge = hashlib.sha256(flow.verifier.encode()).digest()
        return (
            self.issuer
            + "/oauth/authorize?"
            + urlencode(
                {
                    "client_id": self.client_id,
                    "redirect_uri": flow.redirect,
                    "resource": self.issuer + "/api/v1/mcp",
                    "response_type": "code",
                    "state": flow.state,
                    "role": flow.role,
                    "scope": " ".join(sorted(tools)),
                    "code_challenge_method": "S256",
                    "code_challenge": base64.urlsafe_b64encode(challenge)
                    .rstrip(b"=")
                    .decode(),
                }
            )
        )

    async def finish(
        self, session: str, user: dict[str, Any], params: dict[str, str]
    ) -> tuple[str, str] | None:
        flow = self.pending.get(session)
        policy = user["capabilities"]["cortex"]
        if (
            not flow
            or not secrets.compare_digest(
                flow.state.encode(), params.get("state", "").encode()
            )
            or params.get("iss") != self.issuer
            or flow.deadline <= monotonic()
            or user["uid"] != flow.uid
            or not user["active"]
            or not policy["enabled"]
            or policy["revision"] != flow.revision
        ):
            raise ValueError("授權已失效。")
        del self.pending[session]
        if params.get("error") == "access_denied":
            return None
        if not params.get("code") or "error" in params:
            raise ValueError("授權未完成。")
        async with self.client() as client:
            response = await client.post(
                self.backend + "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": params["code"],
                    "client_id": self.client_id,
                    "code_verifier": flow.verifier,
                    "redirect_uri": flow.redirect,
                    "resource": self.issuer + "/api/v1/mcp",
                },
            )
            result = response.raise_for_status().json()
        if result.get("token_type") != "Bearer" or not isinstance(
            result.get("access_token"), str
        ):
            raise ValueError("授權未完成。")
        return flow.role, result["access_token"]
