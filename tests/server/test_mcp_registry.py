"""Credential reuse and account/operation boundaries for the MCP registry."""

from __future__ import annotations

import asyncio
import json
import threading
from builtins import ExceptionGroup
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from omnigent.server.auth import AuthProvider
from omnigent.server.mcp_registry import (
    McpRegistry,
    McpRegistryConfig,
    McpService,
    McpUpstreamError,
)
from omnigent.server.routes.connections_base import ConnectionError
from omnigent.server.routes.mcp_registry import create_mcp_registry_router
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from tests.budgets import budget
from tests.server.test_credential_store import _FakeCipher


def service(**kwargs) -> McpService:
    return McpService.model_validate(
        {
            "id": "tracker",
            "title": "Tracker",
            "url": "https://mcp.example.test/mcp",
            "tools": ["read_ticket"],
            **kwargs,
        }
    )


@pytest.fixture
def registry(db_uri):
    return McpRegistry(
        McpRegistryConfig(services=[service()]), CredentialStore(db_uri, _FakeCipher())
    )


class TestIdentity(AuthProvider):
    __test__ = False

    def get_user_id(self, request):
        return request.headers.get("x-test-user")


@pytest.fixture
def oauth_app(db_uri, monkeypatch):
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "test-signing-key-32-characters-long")
    entry = service(
        auth="oauth",
        oauth={
            "authorize_url": "https://auth.example.test/authorize",
            "token_url": "https://auth.example.test/token",
            "client_id": "demo",
        },
    )
    store = CredentialStore(db_uri, _FakeCipher())
    registry = McpRegistry(McpRegistryConfig(public_url="https://test", services=[entry]), store)
    app = FastAPI()
    app.state.mcp_registry = registry
    app.state.mcp_registry_auth = TestIdentity()
    app.include_router(create_mcp_registry_router(registry, TestIdentity()), prefix="/v1")
    return app


@pytest.mark.asyncio
async def test_account_connection_is_reusable_and_private(registry):
    app = FastAPI()
    app.include_router(create_mcp_registry_router(registry, TestIdentity()), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as client:
        saved = await client.put(
            "/v1/mcp-registry/services/tracker/connection", json={"token": "private-test-token"}
        )
        assert saved.status_code == 200
        catalog = await client.get("/v1/mcp-registry/services")
        assert catalog.json()["data"][0]["connected"] is True
        assert "private-test-token" not in catalog.text
        other = await client.get("/v1/mcp-registry/services", headers={"x-test-user": "bob"})
        assert other.json()["data"][0]["connected"] is False
        assert await registry.token(service(), "alice", app.state) == "private-test-token"
        with pytest.raises(ConnectionError, match="Connect"):
            await registry.token(service(), "bob", app.state)
        await client.delete("/v1/mcp-registry/services/tracker/connection")
        with pytest.raises(ConnectionError, match="Connect"):
            await registry.token(service(), "alice", app.state)


@pytest.mark.asyncio
async def test_tool_and_service_rules_are_checked_before_credential_resolution(
    registry, monkeypatch
):
    resolve = AsyncMock()
    monkeypatch.setattr(registry, "token", resolve)
    with pytest.raises(ConnectionError, match="not allowed"):
        await registry.execute("tracker", "alice", SimpleNamespace(), tool="delete_ticket")
    registry.services["tracker"] = service(allowed_users=["alice"])
    with pytest.raises(ConnectionError, match="unavailable"):
        await registry.execute("tracker", "bob", SimpleNamespace(), tool="read_ticket")
    resolve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refresh_response", [{}, {"refresh_token": None}, {"refresh_token": "rotated"}]
)
async def test_refresh_is_reused_and_does_not_restore_disconnected_account(
    registry, monkeypatch, refresh_response
):
    entry = service(
        auth="oauth",
        oauth={
            "authorize_url": "https://auth.example.test/authorize",
            "token_url": "https://auth.example.test/token",
            "client_id": "demo",
        },
    )
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "refresh"},
        metadata={"expires_at": 0},
    )
    refresh = AsyncMock(
        side_effect=[
            {"access_token": "fresh-1", "expires_in": 3600, **refresh_response},
            {"access_token": "fresh-2", "expires_in": 3600},
        ]
    )
    monkeypatch.setattr(registry, "exchange", refresh)
    expected_refresh = refresh_response.get("refresh_token") or "refresh"
    for cycle in (1, 2):
        tokens = await asyncio.gather(
            *(registry.token(entry, "alice", SimpleNamespace()) for _ in range(5))
        )
        assert tokens == [f"fresh-{cycle}"] * 5
        assert refresh.await_count == cycle
        assert refresh.await_args.args[1]["refresh_token"] == (
            "refresh" if cycle == 1 else expected_refresh
        )
        saved = registry.store.get("alice", "mcp:tracker", with_secret=True)
        assert saved.secret["refresh_token"] == expected_refresh
        registry.store.update_secret(
            "alice", "mcp:tracker", secret=saved.secret, metadata={"expires_at": 0}
        )

    async def disconnect_during_refresh(*args):
        registry.store.delete("alice", "mcp:tracker")
        return {"access_token": "too-late", "expires_in": 3600}

    monkeypatch.setattr(registry, "exchange", disconnect_during_refresh)
    with pytest.raises(ConnectionError, match="disconnected"):
        await registry.token(entry, "alice", SimpleNamespace())
    assert registry.store.get("alice", "mcp:tracker") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
async def test_oauth_exchange_requests_json(registry, monkeypatch, grant_type):
    entry = service(
        auth="oauth",
        oauth={
            "authorize_url": "https://auth.example.test/authorize",
            "token_url": "https://auth.example.test/token",
            "client_id": "demo",
        },
    )

    def exchange(request):
        assert request.headers["accept"] == "application/json"
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        assert f"grant_type={grant_type}" in request.content.decode()
        return httpx.Response(200, json={"access_token": "test-token", "token_type": "bearer"})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(exchange), **kwargs),
    )
    tokens = await registry.exchange(entry, {"grant_type": grant_type})
    assert tokens["access_token"] == "test-token"


@pytest.mark.parametrize(
    "override",
    [
        {"url": "http://example.test/mcp"},
        {"tools": []},
        {"auth": "oauth"},
        {"unknown": "typo"},
        {"id": "ambiguous__namespace"},
    ],
)
def test_invalid_operator_configuration_fails_early(override):
    with pytest.raises(ValidationError):
        service(**override)


@pytest.mark.parametrize("url", ["http://public.example.test", "https://user:pass@example.test"])
def test_invalid_public_callback_url_is_rejected(url):
    with pytest.raises(ValidationError, match="public_url"):
        McpRegistryConfig(public_url=url, services=[])


def test_env_catalog_uses_the_credential_cipher(db_uri, tmp_path, monkeypatch):
    from omnigent.server import mcp_registry

    monkeypatch.delenv("OMNIGENT_MCP_REGISTRY", raising=False)
    assert mcp_registry.build_mcp_registry_from_env(db_uri) is None

    catalog = tmp_path / "mcp-registry.yaml"
    catalog.write_text(json.dumps({"services": [service().model_dump()]}))
    monkeypatch.setenv("OMNIGENT_MCP_REGISTRY", str(catalog))
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", lambda: None)
    with pytest.raises(ValueError, match="cipher"):
        mcp_registry.build_mcp_registry_from_env(db_uri)

    monkeypatch.setattr(mcp_registry, "build_secret_cipher", _FakeCipher)
    registry = mcp_registry.build_mcp_registry_from_env(db_uri)
    assert isinstance(registry.store, CredentialStore)
    assert list(registry.services) == ["tracker"]


@pytest.mark.asyncio
async def test_existing_provider_resolver_is_reused(registry):
    from omnigent.connections.github import GithubConnectionStore
    from omnigent.server.github_app import GitHubTokenSet

    store = GithubConnectionStore(registry.store.storage_location, _FakeCipher())
    store.upsert(
        "alice",
        github_login="alice-gh",
        github_user_id=1,
        tokens=GitHubTokenSet("github-token", None, None, None, "repo"),
    )
    assert (
        await registry.token(
            service(auth="github"),
            "alice",
            SimpleNamespace(github_store=store, github_client=None),
        )
        == "github-token"
    )


@pytest.mark.asyncio
async def test_http_permission_failure_after_successful_discovery(registry, monkeypatch):
    registry.store.upsert(
        "alice", "mcp:tracker", secret={"access_token": "private-test-token"}, metadata={}
    )
    calls = []

    def upstream(request):
        assert request.headers["authorization"] == "Bearer private-test-token"
        if request.method == "GET":
            return httpx.Response(405)
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        calls.append(message["method"])
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "tools/call":
            return httpx.Response(403, text="insufficient scopes: private-test-token")
        result = (
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "permission-test", "version": "1"},
            }
            if message["method"] == "initialize"
            else {"tools": [{"name": "read_ticket", "inputSchema": {"type": "object"}}]}
        )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(upstream), **kwargs),
    )
    tools = await registry.execute("tracker", "alice", SimpleNamespace())
    assert [tool.name for tool in tools] == ["read_ticket"]
    with pytest.raises(ConnectionError, match="HTTP 403") as failure:
        await registry.execute("tracker", "alice", SimpleNamespace(), tool="read_ticket")
    assert "private-test-token" not in str(failure.value)
    assert calls.count("tools/call") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_count", [32, 256])
async def test_catalog_allowlist_filtering_has_linear_comparison_cost(monkeypatch, tool_count):
    comparisons = 0

    class CountedName(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__eq__(other)

    names = [f"tool_{index}" for index in range(tool_count)]
    entry = service(auth="none", tools=list(reversed(names)))
    # Preserve string equality and hashing while counting the filtering work.
    entry.tools = [CountedName(name) for name in [*entry.tools, names[0], "missing"]]
    registry = McpRegistry(McpRegistryConfig(services=[entry]), None)
    pages = {
        None: {"tools": [], "nextCursor": "first"},
        "first": {
            "tools": [
                {"name": name, "inputSchema": {"type": "object"}}
                for name in [*names[: tool_count // 2], "blocked_first"]
            ],
            "nextCursor": "last",
        },
        "last": {
            "tools": [
                {"name": name, "inputSchema": {"type": "object"}}
                for name in ["blocked_last", *names[tool_count // 2 :], names[0]]
            ]
        },
    }
    cursors = []

    def upstream(request):
        if request.method == "GET":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "initialize":
            result = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "catalog-test", "version": "1"},
            }
        else:
            cursor = message.get("params", {}).get("cursor")
            cursors.append(cursor)
            result = pages[cursor]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    client_type = httpx.AsyncClient
    # Keep the real registry and MCP client, replacing only the upstream HTTP service.
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(upstream), **kwargs),
    )
    tools = await registry.execute("tracker", "alice", SimpleNamespace())
    assert [tool.name for tool in tools] == [*names, names[0]]
    assert cursors == [None, "first", "last"]
    assert 0 < comparisons <= 3 * tool_count + 10, comparisons

    # A subsequent discovery must use the current allowlist, not a stale index.
    entry.tools = ["blocked_last"]
    updated = await registry.execute("tracker", "alice", SimpleNamespace())
    assert [tool.name for tool in updated] == ["blocked_last"]


@pytest.mark.parametrize(
    "selected,expected",
    [
        (None, {"read_ticket", "delete_ticket"}),
        ([], set()),
        (["read_ticket"], {"read_ticket"}),
        (["read_ticket", "read_ticket", "unlisted"], {"read_ticket"}),
        (["unlisted"], set()),
        (["READ_TICKET"], set()),
    ],
)
def test_allowed_tool_names_preserves_session_restrictions(selected, expected):
    entry = service(tools=["read_ticket", "delete_ticket", "read_ticket"])
    assert entry.allowed_tool_names(selected) == expected
    assert entry.tools == ["read_ticket", "delete_ticket", "read_ticket"]
    entry.tools.append("added")
    assert entry.allowed_tool_names() == {"read_ticket", "delete_ticket", "added"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
@pytest.mark.parametrize("nested", [False, True])
async def test_upstream_http_failures_are_classified_without_secrets(
    registry, monkeypatch, caplog, status, nested
):
    request = httpx.Request(
        "POST", "https://example.test/private-url-secret", headers={"Authorization": "secret"}
    )
    error = httpx.HTTPStatusError(
        "private-exception-secret",
        request=request,
        response=httpx.Response(status, request=request, text="private-response-secret"),
    )
    if nested:
        error = ExceptionGroup("private-group-secret", [ExceptionGroup("nested", [error])])
    attempts = []

    @asynccontextmanager
    async def denied_transport(*args, **kwargs):
        attempts.append(True)
        raise error
        yield  # pragma: no cover

    monkeypatch.setattr("omnigent.server.mcp_registry.streamable_http_client", denied_transport)
    monkeypatch.setattr(registry, "token", AsyncMock(return_value="private-token-secret"))
    with pytest.raises(McpUpstreamError, match=f"HTTP {status}") as failure:
        await registry.execute("tracker", "alice", SimpleNamespace(), tool="read_ticket")
    assert failure.value.kind == "http"
    assert failure.value.status_code == status
    assert "not retried" in str(failure.value)
    assert len(attempts) == 1
    assert f"http_status={status}" in caplog.text
    assert "service=tracker tool=read_ticket" in caplog.text
    assert "private-" not in caplog.text + str(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (TimeoutError("private-secret"), "timeout"),
        (httpx.ReadTimeout("private-secret"), "timeout"),
        (httpx.ConnectError("private-secret"), "transport"),
        (RuntimeError("private-secret"), "unexpected"),
    ],
)
async def test_non_http_failures_are_safe(registry, monkeypatch, caplog, error, kind):
    @asynccontextmanager
    async def failed_transport(*args, **kwargs):
        raise ExceptionGroup("private-group-secret", [error])
        yield  # pragma: no cover

    monkeypatch.setattr("omnigent.server.mcp_registry.streamable_http_client", failed_transport)
    monkeypatch.setattr(registry, "token", AsyncMock(return_value="private-token-secret"))
    with pytest.raises(McpUpstreamError) as failure:
        await registry.execute("tracker", "alice", SimpleNamespace(), tool="read_ticket")
    assert failure.value.kind == kind
    assert failure.value.status_code is None
    assert "private-" not in caplog.text + str(failure.value)


@pytest.mark.asyncio
async def test_connection_test_preserves_safe_upstream_diagnosis(registry, monkeypatch):
    app = FastAPI()
    app.include_router(create_mcp_registry_router(registry, TestIdentity()), prefix="/v1")
    monkeypatch.setattr(
        registry,
        "execute",
        AsyncMock(
            side_effect=McpUpstreamError(
                "MCP service denied access (HTTP 403).", kind="http", status_code=403
            )
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as client:
        response = await client.post("/v1/mcp-registry/services/tracker/test")
    assert response.status_code == 502
    assert "HTTP 403" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("token", "envelope_writes"), [("é" * 1000, True), ("a" * 4080, False)])
async def test_kms_oversized_serialized_bearer_follows_envelope_gate(
    db_uri, token, envelope_writes
):
    import os
    from unittest.mock import Mock

    from omnigent.stores.credential_store.secret_cipher import KmsSecretCipher

    data_key = os.urandom(32)
    kms = Mock()
    kms.generate_data_key.return_value = {"Plaintext": data_key, "CiphertextBlob": b"dk"}
    kms.decrypt.return_value = {"Plaintext": data_key}
    cipher = KmsSecretCipher(
        "test-key", client=kms, envelope_writes_enabled=lambda: envelope_writes
    )
    store = CredentialStore(db_uri, cipher)
    registry = McpRegistry(McpRegistryConfig(services=[service()]), store)
    app = FastAPI()
    app.include_router(create_mcp_registry_router(registry, TestIdentity()), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.put(
            "/v1/mcp-registry/services/tracker/connection",
            headers={"x-test-user": "alice"},
            json={"token": token},
        )
    assert token not in response.text
    kms.encrypt.assert_not_called()
    if not envelope_writes:
        # Gate off (the default): refused before any KMS request, as before envelopes.
        assert response.status_code == 400, response.text
        assert "4096 serialized bytes" in response.text and "Vault" in response.text
        kms.generate_data_key.assert_not_called()
        assert store.get("alice", "mcp:tracker") is None
        return
    # Over the 4096-byte direct limit: stored via a KMS data key, not refused.
    assert response.status_code == 200, response.text
    kms.generate_data_key.assert_called_once()
    assert kms.generate_data_key.call_args.kwargs["EncryptionContext"]["user_id"] == "alice"
    saved = store.get("alice", "mcp:tracker", with_secret=True)
    assert saved is not None and saved.secret["access_token"] == token


@pytest.mark.asyncio
async def test_bearer_rejects_oversized_ciphertext_after_expansion(registry, monkeypatch):
    monkeypatch.setattr(registry.store._engine.dialect, "name", "mysql")
    token = "é" * 9000
    assert len(json.dumps({"access_token": token}).encode("utf-8")) < 65_535
    app = FastAPI()
    app.include_router(create_mcp_registry_router(registry, TestIdentity()), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.put(
            "/v1/mcp-registry/services/tracker/connection",
            headers={"x-test-user": "alice"},
            json={"token": token},
        )
    assert response.status_code == 400, response.text
    assert "65535 bytes" in response.json()["detail"]
    assert "smaller credential" in response.json()["detail"]
    assert token not in response.text
    assert registry.store.get("alice", "mcp:tracker") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("envelope_writes", "size", "error"),
    [(False, 5200, "4096 serialized bytes"), (True, 5200, None), (True, 60000, "65535 bytes")],
)
async def test_oauth_kms_grant_size(db_uri, monkeypatch, envelope_writes, size, error):
    from unittest.mock import Mock

    from omnigent.server.mcp_registry import McpOAuthHooks
    from omnigent.stores.credential_store.secret_cipher import KmsSecretCipher

    kms = Mock()
    kms.encrypt.return_value = {"CiphertextBlob": b"test-cipher"}
    kms.decrypt.return_value = {"Plaintext": b'{"nonce": "nonce", "verifier": "verifier"}'}
    kms.generate_data_key.return_value = {"Plaintext": b"k" * 32, "CiphertextBlob": b"dk"}
    cipher = KmsSecretCipher(
        "test-key", client=kms, envelope_writes_enabled=lambda: envelope_writes
    )
    store = CredentialStore(db_uri, cipher)
    store.upsert(
        "alice",
        "mcp-pending:tracker",
        secret={"nonce": "nonce", "verifier": "verifier"},
        metadata={},
    )
    kms.encrypt.reset_mock()
    monkeypatch.setattr(store._engine.dialect, "name", "mysql")
    entry = service(
        auth="oauth",
        oauth={
            "authorize_url": "https://auth.example.test/authorize",
            "token_url": "https://auth.example.test/token",
            "client_id": "demo",
        },
    )
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "test-signing-key-32-characters-long")
    registry = McpRegistry(
        McpRegistryConfig(public_url="http://localhost", services=[entry]), store
    )
    tokens = {"access_token": "short", "refresh_token": "x" * size}
    monkeypatch.setattr(registry, "exchange", AsyncMock(return_value=tokens))
    hooks = McpOAuthHooks(registry, entry)
    claims = {"nonce": "nonce", "service": "tracker"}
    if error:
        with pytest.raises(ConnectionError, match=error):
            await hooks.complete("alice", "code", claims)
        assert store.get("alice", "mcp:tracker") is None
    else:
        await hooks.complete("alice", "code", claims)
        kms.decrypt.return_value = {"Plaintext": b"k" * 32}
        saved = store.get("alice", "mcp:tracker", with_secret=True)
        assert saved is not None and saved.secret == tokens
    kms.encrypt.assert_not_called()
    assert kms.generate_data_key.call_count == int(envelope_writes)


@pytest.mark.asyncio
async def test_oversized_refresh_preserves_current_grant(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "old", "refresh_token": "refresh"},
        metadata={"expires_at": 0},
    )
    before = registry.store.get("alice", "mcp:tracker", with_secret=True)
    monkeypatch.setattr(registry.store._engine.dialect, "name", "mysql")
    monkeypatch.setattr(
        registry,
        "exchange",
        AsyncMock(return_value={"access_token": "short", "refresh_token": "é" * 9000}),
    )
    with pytest.raises(ConnectionError, match="65535 bytes"):
        await registry.token(registry.services["tracker"], "alice", oauth_app.state)
    assert registry.store.get("alice", "mcp:tracker", with_secret=True) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["bearer", "start", "callback", "refresh"])
async def test_backend_value_errors_do_not_expose_details(oauth_app, monkeypatch, caplog, phase):
    registry = oauth_app.state.mcp_registry
    if phase == "bearer":
        registry.services["tracker"] = service()
    if phase == "refresh":
        registry.store.upsert(
            "alice",
            "mcp:tracker",
            secret={"access_token": "expired", "refresh_token": "refresh"},
            metadata={"expires_at": 0},
        )
    monkeypatch.setattr(
        registry, "exchange", AsyncMock(return_value={"access_token": "synthetic-token"})
    )
    marker = "synthetic-private-backend-detail"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        if phase == "callback":
            start = await browser.get("/v1/connections/mcp-tracker/connect")
            assert start.status_code == 302
            state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        monkeypatch.setattr(
            registry.store._cipher, "encrypt", Mock(side_effect=ValueError(marker))
        )
        if phase == "bearer":
            response = await browser.put(
                "/v1/mcp-registry/services/tracker/connection", json={"token": "synthetic-token"}
            )
        elif phase == "start":
            response = await browser.get("/v1/connections/mcp-tracker/connect")
        elif phase == "callback":
            response = await browser.get(
                "/v1/connections/mcp-tracker/callback",
                params={"code": "synthetic-code", "state": state},
            )
        else:
            response = await browser.post("/v1/mcp-registry/services/tracker/test")
    assert response.status_code == (502 if phase == "refresh" else 500)
    assert marker not in response.text + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["disallowed", "ciphertext-size"])
async def test_oauth_start_errors_redirect_without_pending_grant(oauth_app, monkeypatch, failure):
    registry = oauth_app.state.mcp_registry
    if failure == "disallowed":
        registry.services["tracker"].allowed_users = ["bob"]
    else:
        monkeypatch.setattr(registry.store._engine.dialect, "name", "mysql")
        monkeypatch.setattr(registry.store._cipher, "encrypt", Mock(return_value="x" * 65_536))
    upsert = Mock(wraps=registry.store.upsert)
    monkeypatch.setattr(registry.store, "upsert", upsert)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        response = await browser.get("/v1/connections/mcp-tracker/connect?return_to=/settings/mcp")
    assert response.status_code == 302
    assert response.headers["location"] == "/settings/mcp?mcp-tracker=error"
    assert upsert.call_count == (0 if failure == "disallowed" else 1)
    assert registry.store.get("alice", "mcp-pending:tracker") is None


@pytest.mark.asyncio
async def test_oauth_connect_keeps_event_loop_responsive(oauth_app, monkeypatch):
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def blocked_upsert(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(budget(5)), "OAuth begin blocked the event loop"

    monkeypatch.setattr(oauth_app.state.mcp_registry.store, "upsert", blocked_upsert)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        pending = asyncio.create_task(browser.get("/v1/connections/mcp-tracker/connect"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=budget(5))
            catalog = await asyncio.wait_for(
                browser.get("/v1/mcp-registry/services"), timeout=budget(1)
            )
            assert catalog.status_code == 200
            assert not pending.done()
        finally:
            release.set()
            response = await asyncio.wait_for(pending, timeout=budget(5))
    assert response.status_code == 302
    assert response.headers["location"].startswith("https://auth.example.test/authorize?")


@pytest.mark.asyncio
async def test_oauth_rejects_superseded_nonce_and_completed_callback(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    exchange = AsyncMock(return_value={"access_token": "synthetic-token", "expires_in": 3600})
    monkeypatch.setattr(registry, "exchange", exchange)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        states = []
        for _ in range(2):
            start = await browser.get(
                "/v1/connections/mcp-tracker/connect?return_to=/settings/mcp"
            )
            assert start.status_code == 302
            states.append(parse_qs(urlsplit(start.headers["location"]).query)["state"][0])
        stale = await browser.get(
            "/v1/connections/mcp-tracker/callback",
            params={"code": "synthetic-code", "state": states[0]},
        )
        assert stale.status_code == 302
        assert stale.headers["location"] == "/settings/mcp?mcp-tracker=error"
        exchange.assert_not_awaited()
        assert registry.store.get("alice", "mcp:tracker") is None
        assert registry.store.get("alice", "mcp-pending:tracker") is not None

        for status in ("connected", "error"):
            callback = await browser.get(
                "/v1/connections/mcp-tracker/callback",
                params={"code": "synthetic-code", "state": states[1]},
            )
            assert callback.status_code == 302
            assert callback.headers["location"] == f"/settings/mcp?mcp-tracker={status}"
            exchange.assert_awaited_once()
            assert registry.store.get("alice", "mcp-pending:tracker") is None
            assert registry.store.get("alice", "mcp:tracker", with_secret=True).secret == {
                "access_token": "synthetic-token",
                "expires_in": 3600,
            }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["timeout", "non-json", "array", "expiry", "infinite", "token-type", "empty-token"]
)
async def test_oauth_callback_errors_redirect_without_provider_secrets(
    oauth_app, monkeypatch, caplog, failure
):
    store = oauth_app.state.mcp_registry.store
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        start = await browser.get("/v1/connections/mcp-tracker/connect?return_to=/settings/mcp")
        assert start.status_code == 302
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        marker = "private-provider-response-do-not-log"

        def exchange(request):
            if failure == "timeout":
                raise httpx.ReadTimeout(marker, request=request)
            if failure == "non-json":
                return httpx.Response(200, text=marker)
            if failure == "array":
                return httpx.Response(200, json=[marker])
            response = {"access_token": marker, "token_type": "Bearer", "expires_in": 3600}
            if failure == "expiry":
                response["expires_in"] = marker
            if failure == "infinite":
                response["expires_in"] = "Infinity"
            if failure == "token-type":
                response["token_type"] = 123
            if failure == "empty-token":
                response["access_token"] = ""
            return httpx.Response(200, json=response)

        client_type = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: client_type(transport=httpx.MockTransport(exchange), **kwargs),
        )
        callback = await browser.get(
            "/v1/connections/mcp-tracker/callback",
            params={"code": "synthetic-code", "state": state},
        )
        assert callback.status_code == 302
        assert callback.headers["location"] == "/settings/mcp?mcp-tracker=error"
        assert marker not in caplog.text + callback.text + callback.headers["location"]
        assert store.get("alice", "mcp:tracker") is None
        assert store.get("alice", "mcp-pending:tracker") is None


@pytest.mark.asyncio
async def test_catalog_cursor_bounds_credential_reads_and_filters_services(db_uri, monkeypatch):
    from unittest.mock import Mock

    entries = [service(id=f"service-{i:03}") for i in range(105)]
    entries.append(service(id="private-service", allowed_users=["bob"]))
    registry = McpRegistry(
        McpRegistryConfig(services=list(reversed(entries))), CredentialStore(db_uri, _FakeCipher())
    )
    lookup = Mock(return_value=None)
    monkeypatch.setattr(registry.store, "get", lookup)
    app = FastAPI()
    app.include_router(create_mcp_registry_router(registry, TestIdentity()), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        seen = []
        cursor = ""
        for size in (50, 50, 5):
            lookup.reset_mock()
            response = await browser.get("/v1/mcp-registry/services", params={"after": cursor})
            assert response.status_code == 200
            assert "private-service" not in response.text
            assert response.headers["cache-control"] == "no-store"
            data = response.json()
            assert len(data["data"]) == lookup.call_count == size
            seen.extend(s["id"] for s in data["data"])
            cursor = data["next_cursor"]
        assert cursor is None
        assert seen == [f"service-{i:03}" for i in range(105)]
        for limit in (0, 101):
            lookup.reset_mock()
            response = await browser.get("/v1/mcp-registry/services", params={"limit": limit})
            assert response.status_code == 422
            lookup.assert_not_called()
        # A removed continuation key still resumes lexicographically.
        del registry.services["service-049"]
        response = await browser.get(
            "/v1/mcp-registry/services", params={"after": "service-049", "limit": 1}
        )
        assert response.json()["data"][0]["id"] == "service-050"


@pytest.mark.asyncio
async def test_refresh_locks_release_after_waiters_finish_or_cancel(registry, monkeypatch):
    import gc

    entry = service(
        auth="oauth",
        oauth={
            "authorize_url": "https://auth.example.test/authorize",
            "token_url": "https://auth.example.test/token",
            "client_id": "demo",
        },
    )
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "refresh"},
        metadata={"expires_at": 0},
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def exchange(*args):
        started.set()
        await release.wait()
        return {"access_token": "fresh", "expires_in": 3600}

    refresh = AsyncMock(side_effect=exchange)
    monkeypatch.setattr(registry, "exchange", refresh)
    leader = asyncio.create_task(registry.token(entry, "alice", SimpleNamespace()))
    await started.wait()
    cancelled = asyncio.create_task(registry.token(entry, "alice", SimpleNamespace()))
    waiter = asyncio.create_task(registry.token(entry, "alice", SimpleNamespace()))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert len(registry._locks) == 1
    release.set()
    assert await asyncio.gather(leader, waiter) == ["fresh", "fresh"]
    refresh.assert_awaited_once()
    del leader, waiter, cancelled
    await asyncio.sleep(0)
    gc.collect()
    assert not registry._locks


async def test_tls_context_reuses_the_bundle_and_rereads_an_operator_ca(monkeypatch):
    from omnigent.server import mcp_registry

    built: list[object] = []

    def build(**_kwargs):
        built.append(object())
        return built[-1]

    monkeypatch.setattr(mcp_registry.httpx, "create_ssl_context", build)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    mcp_registry._bundled_tls_context.cache_clear()
    try:
        assert await mcp_registry._tls_context() is await mcp_registry._tls_context()
        assert len(built) == 1
        monkeypatch.setenv("SSL_CERT_DIR", "/opt/work/operator-ca")
        first, second = await mcp_registry._tls_context(), await mcp_registry._tls_context()
        assert first is not second
        assert len(built) == 3
    finally:
        mcp_registry._bundled_tls_context.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rpc_code", "headers", "expected_snippet"),
    [
        (-32020, {}, "JSON-RPC -32020"),
        (-32021, {}, "JSON-RPC -32021"),
        (-32021, {"x-goog-mcp-hitl-required": "true"}, "form elicitation"),
        (-32022, {}, "JSON-RPC -32022"),
        (-32602, {}, "JSON-RPC -32602"),
    ],
)
async def test_http_400_jsonrpc_errors_are_classified_without_secrets(
    registry, monkeypatch, caplog, rpc_code, headers, expected_snippet
):
    request = httpx.Request(
        "POST", "https://example.test/private-url-secret", headers={"Authorization": "secret"}
    )
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {
            "code": rpc_code,
            "message": "private-upstream-error-detail",
            # Deliberately request an unsupported capability so -32021 does not trigger
            # form-elicitation fallback when headers lack x-goog-mcp-hitl-required.
            "data": {"requiredCapabilities": {"sampling": {}}},
        },
    }
    error = httpx.HTTPStatusError(
        "private-exception-secret",
        request=request,
        response=httpx.Response(400, request=request, headers=headers, json=body),
    )

    @asynccontextmanager
    async def failing_transport(*args, **kwargs):
        raise ExceptionGroup("private-group", [error])
        yield  # pragma: no cover

    monkeypatch.setattr("omnigent.server.mcp_registry.streamable_http_client", failing_transport)
    monkeypatch.setattr(registry, "token", AsyncMock(return_value="private-token-secret"))
    # When x-goog-mcp-hitl-required is set, the stateless fallback also fails
    # with the same 400 so error reporting is exercised end-to-end.
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(400, headers=headers, json=body)
            ),
            **kwargs,
        ),
    )
    with pytest.raises(McpUpstreamError) as failure:
        await registry.execute("tracker", "alice", SimpleNamespace(), tool="read_ticket")
    assert failure.value.kind == "http"
    assert failure.value.status_code == 400
    assert failure.value.rpc_code == rpc_code
    assert expected_snippet in str(failure.value)
    assert f"rpc_code={rpc_code}" in caplog.text
    assert "private-" not in caplog.text + str(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("sse_response", [False, True])
async def test_stateless_mrtr_fallback_on_hitl_required_and_retry(
    registry, monkeypatch, sse_response
):
    registry.store.upsert(
        "alice", "mcp:tracker", secret={"access_token": "private-test-token"}, metadata={}
    )
    seen_calls: list[dict[str, object]] = []
    request_state = '{"elicitationId":"elicitations/123","requestBinding":"sig"}'

    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer private-test-token"
        if request.method == "GET":
            return httpx.Response(405)
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "StatelessServer", "version": "ESF"},
                    },
                },
            )
        assert message["method"] == "tools/call"
        params = message["params"]
        pv = request.headers.get("mcp-protocol-version")
        seen_calls.append({"pv": pv, "headers": dict(request.headers), "params": params})
        # Legacy call without 2026-07-28 clientCapabilities fails with HTTP 400 -32021.
        if pv != "2026-07-28":
            return httpx.Response(
                400,
                headers={"x-goog-mcp-hitl-required": "true"},
                json={
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {
                        "code": -32021,
                        "data": {"requiredCapabilities": {"elicitation": {"form": {}}}},
                        "message": "Requires form elicitation",
                    },
                },
            )
        assert request.headers["mcp-method"] == "tools/call"
        assert request.headers["mcp-name"] == "read_ticket"
        meta = params["_meta"]
        assert meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
        assert meta["io.modelcontextprotocol/clientCapabilities"] == {"elicitation": {"form": {}}}
        if "inputResponses" not in params:
            rpc_body = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {
                    "resultType": "input_required",
                    "requestState": request_state,
                    "inputRequests": {
                        "approval_choice": {
                            "method": "elicitation/create",
                            "params": {
                                "mode": "form",
                                "message": "**Confirm action**",
                                "requestedSchema": {
                                    "type": "object",
                                    "required": ["approval_choice"],
                                    "properties": {
                                        "approval_choice": {
                                            "type": "string",
                                            "title": "Allow Omnigent?",
                                            "enum": ["ALLOW_ONCE", "DENY_ONCE"],
                                            "enumNames": ["Allow once", "Don't allow"],
                                        }
                                    },
                                },
                            },
                        }
                    },
                },
            }
        else:
            assert params["requestState"] == request_state
            assert params["inputResponses"] == {
                "approval_choice": {
                    "action": "accept",
                    "content": {"approval_choice": "ALLOW_ONCE"},
                }
            }
            rpc_body = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {
                    "resultType": "complete",
                    "content": [{"type": "text", "text": "event created"}],
                    "isError": False,
                },
            }
        if sse_response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"event: message\ndata: {json.dumps(rpc_body)}\n\n",
            )
        return httpx.Response(200, json=rpc_body)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(upstream), **kwargs),
    )
    first = await registry.execute(
        "tracker", "alice", SimpleNamespace(), tool="read_ticket", arguments={"id": "1"}
    )
    assert first.model_extra["resultType"] == "input_required"
    assert first.model_extra["requestState"] == request_state
    assert getattr(first, "_mrtr_protocol", None) == "stateless_2026_07_28"

    second = await registry.execute(
        "tracker",
        "alice",
        SimpleNamespace(),
        tool="read_ticket",
        arguments={"id": "1"},
        input_responses={
            "approval_choice": {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}}
        },
        request_state=request_state,
        mrtr_protocol="stateless_2026_07_28",
    )
    assert second.content[0].text == "event created"
    assert second.isError is False
    # Call 1: legacy 2025-06-18 (400 -32021), Call 2: 2026-07-28 MRTR round 1, Call 3: MRTR retry.
    assert [c["pv"] for c in seen_calls] == ["2025-06-18", "2026-07-28", "2026-07-28"]
