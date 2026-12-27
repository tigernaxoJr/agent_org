"""The OAuth handshake belongs to one browser session and one capability version."""

import asyncio
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from agent_org.cortex_oauth import CortexOAuth


def test_cortex_handshake(monkeypatch):
    monkeypatch.delenv("ORG_CORTEX_OAUTH_ISSUER", raising=False)
    monkeypatch.delenv("ORG_CORTEX_CLIENT_ID", raising=False)
    asyncio.run(handshake())


async def handshake():
    base = "https://cortex.example/cortex"
    resource = base + "/api/v1/mcp"
    origin = "https://org.example"
    user = {
        "uid": 20001,
        "active": True,
        "capabilities": {"cortex": {"revision": 1, "enabled": True}},
    }
    issuer = base
    auth = CortexOAuth(resource)

    def mock(request):
        path = request.url.path
        assert request.url.host == "cortex.example"
        if path.endswith("/mcp"):
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
                },
            )
        if path.endswith("protected-resource"):
            return httpx.Response(
                200,
                json={
                    "authorization_servers": [issuer],
                    "resource": resource,
                    "scopes_supported": ["list_my_tasks", "list_project_tasks"],
                },
            )
        if path.endswith("authorization-server"):
            return httpx.Response(
                200,
                json={
                    "issuer": issuer,
                    "authorization_endpoint": base + "/oauth/authorize",
                    "token_endpoint": base + "/oauth/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        assert path == "/cortex/oauth/token"
        data = parse_qs(request.content.decode())
        digest = hashlib.sha256(data["code_verifier"][0].encode()).digest()
        assert (
            base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            == query["code_challenge"][0]
        )
        return httpx.Response(
            200, json={"access_token": "mcp_mock", "token_type": "Bearer"}
        )

    auth.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(mock))

    async def begin():
        url = await auth.begin("session", user, "orchestrator", origin)
        params = parse_qs(urlsplit(url).query)
        assert params["scope"] == ["list_my_tasks"]
        assert params["redirect_uri"] == [origin + "/oauth/cortex/callback"]
        return params

    query = await begin()
    args = {"iss": base, "state": query["state"][0], "code": "test"}
    for key, change in (
        ("other", {}),
        ("session", {"state": "stale"}),
        ("session", {"iss": "https://bad.example"}),
    ):
        with pytest.raises(ValueError):
            await auth.finish(key, user, args | change)
    assert await auth.finish("session", user, args) == ("orchestrator", "mcp_mock")
    with pytest.raises(ValueError):
        await auth.finish("session", user, args)
    args["state"] = (await begin())["state"][0]
    user["capabilities"]["cortex"]["revision"] += 1
    with pytest.raises(ValueError):
        await auth.finish("session", user, args)
    issuer = "https://other.example"
    with pytest.raises(ValueError):
        await begin()
