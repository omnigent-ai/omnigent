"""Credential reuse and account/operation boundaries for the MCP registry."""

from __future__ import annotations

import asyncio
import json
import threading
import time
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
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.mcp_registry import (
    McpGrantRejectedError,
    McpRegistry,
    McpRegistryConfig,
    McpService,
    McpSignInExpiredError,
    McpUpstreamError,
)
from omnigent.server.routes.connections_base import ConnectionError
from omnigent.server.routes.mcp_registry import create_mcp_registry_router
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from tests._helpers.polling import poll_until_async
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
    app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "mcp_grant_status_check"})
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
    grant_ids = set()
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
        # Each refresh save is a new grant generation.
        assert saved.metadata["grant_id"] not in grant_ids
        grant_ids.add(saved.metadata["grant_id"])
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
            saved = registry.store.get("alice", "mcp:tracker", with_secret=True)
            assert saved.secret == {
                "access_token": "synthetic-token",
                "expires_in": 3600,
            }
            assert saved.metadata["grant_id"]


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


def _oauth_tracker():
    return service(
        auth="oauth",
        oauth={
            "authorize_url": "https://auth.example.test/authorize",
            "token_url": "https://auth.example.test/token",
            "client_id": "demo",
        },
    )


def _mock_token_endpoint(monkeypatch, response):
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(lambda request: response), **kwargs
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(401, json={"error": "invalid_grant"}),
    ],
)
async def test_rejected_refresh_marks_the_grant_signed_out(registry, monkeypatch, response):
    entry = _oauth_tracker()
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "revoked"},
        metadata={"expires_at": 0},
    )
    assert registry.connected(entry, "alice", SimpleNamespace())
    _mock_token_endpoint(monkeypatch, response)
    with pytest.raises(McpSignInExpiredError, match="reconnect this account"):
        await registry.token(entry, "alice", SimpleNamespace())
    # The row stays, marked signed out, so an older replica can still revive it.
    saved = registry.store.get("alice", "mcp:tracker")
    assert saved is not None and "signed_out_at" in saved.metadata
    assert "refresh_claim" not in saved.metadata
    assert not registry.connected(entry, "alice", SimpleNamespace())
    exchange = AsyncMock()
    monkeypatch.setattr(registry, "exchange", exchange)
    with pytest.raises(McpSignInExpiredError):
        await registry.token(entry, "alice", SimpleNamespace())
    exchange.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, text="down"),
        httpx.Response(401, json={"error": "invalid_client"}),
        httpx.Response(429, json={"error": "slow_down"}),
        # Only an explicit invalid_grant proves the grant is dead.
        httpx.Response(401, text="unauthorized"),
        httpx.Response(400, json={}),
        httpx.Response(401, text="<html><body>proxy sign-in</body></html>"),
    ],
)
async def test_refresh_failure_that_may_pass_keeps_the_grant(registry, monkeypatch, response):
    entry = _oauth_tracker()
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "refresh"},
        metadata={"expires_at": 0},
    )
    _mock_token_endpoint(monkeypatch, response)
    with pytest.raises(ConnectionError, match="authorization failed"):
        await registry.token(entry, "alice", SimpleNamespace())
    assert registry.connected(entry, "alice", SimpleNamespace())
    saved = registry.store.get("alice", "mcp:tracker")
    assert "signed_out_at" not in saved.metadata
    assert "refresh_claim" not in saved.metadata


@pytest.mark.asyncio
async def test_rejected_refresh_keeps_a_grant_a_reconnect_just_stored(registry, monkeypatch):
    entry = _oauth_tracker()
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "revoked"},
        metadata={"expires_at": 0},
    )

    async def reconnect_then_reject(*args):
        registry.store.upsert(
            "alice",
            "mcp:tracker",
            secret={"access_token": "new", "refresh_token": "new"},
            metadata={"expires_at": None},
        )
        raise McpGrantRejectedError("MCP authorization failed; reconnect the account")

    monkeypatch.setattr(registry, "exchange", reconnect_then_reject)
    with pytest.raises(ConnectionError):
        await registry.token(entry, "alice", SimpleNamespace())
    saved = registry.store.get("alice", "mcp:tracker", with_secret=True)
    assert saved.secret["refresh_token"] == "new"
    assert "signed_out_at" not in saved.metadata
    assert registry.connected(entry, "alice", SimpleNamespace())


async def _catalog_connected(app) -> bool:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        response = await browser.get("/v1/mcp-registry/services")
    assert response.status_code == 200
    return response.json()["data"][0]["connected"]


def _store_grant(registry, *, expires_at):
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "stored", "refresh_token": "refresh"},
        metadata={"expires_at": expires_at},
    )


@pytest.mark.asyncio
async def test_catalog_reports_a_refused_grant_as_signed_out(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _store_grant(registry, expires_at=0)
    refused = AsyncMock(side_effect=McpGrantRejectedError("refused"))
    monkeypatch.setattr(registry, "exchange", refused)
    assert await _catalog_connected(oauth_app) is False
    refused.assert_awaited_once()
    saved = registry.store.get("alice", "mcp:tracker")
    assert saved is not None and "signed_out_at" in saved.metadata
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        status = await browser.get("/v1/connections/mcp-tracker/status")
    assert status.json()["connected"] is False


@pytest.mark.asyncio
async def test_catalog_does_not_contact_the_provider_for_a_current_grant(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _store_grant(registry, expires_at=None)
    exchange = AsyncMock()
    monkeypatch.setattr(registry, "exchange", exchange)
    reads = _count_reads(registry, monkeypatch)
    assert await _catalog_connected(oauth_app) is True
    exchange.assert_not_awaited()
    assert True not in reads


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["unreachable", "slow"])
async def test_catalog_keeps_the_grant_when_the_refresh_cannot_finish(
    oauth_app, monkeypatch, outcome
):
    registry = oauth_app.state.mcp_registry
    _store_grant(registry, expires_at=0)
    monkeypatch.setattr("omnigent.server.mcp_registry.CONNECTION_CHECK_TIMEOUT_SECONDS", 0.05)
    release = asyncio.Event()

    async def exchange(*args):
        if outcome == "unreachable":
            raise ConnectionError("MCP authorization could not reach the provider; try again")
        await release.wait()
        return {"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}

    monkeypatch.setattr(registry, "exchange", exchange)
    assert await _catalog_connected(oauth_app) is True
    if outcome == "slow":
        # The timed-out read stops waiting but must not lose a rotated refresh token.
        release.set()
        await asyncio.gather(*registry._background_refreshes)
        saved = registry.store.get("alice", "mcp:tracker", with_secret=True)
        assert saved.secret["refresh_token"] == "rotated"


def _rejecting_gateway(monkeypatch):
    request = httpx.Request("POST", "https://mcp.example.test/mcp")
    rejection = httpx.HTTPStatusError(
        "unauthorized", request=request, response=httpx.Response(401, request=request)
    )

    @asynccontextmanager
    async def transport(*args, **kwargs):
        raise ExceptionGroup("transport", [rejection])
        yield  # pragma: no cover

    monkeypatch.setattr("omnigent.server.mcp_registry.streamable_http_client", transport)


@pytest.mark.asyncio
async def test_early_401_with_a_refused_grant_signs_the_user_out(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _store_grant(registry, expires_at=None)
    _rejecting_gateway(monkeypatch)
    monkeypatch.setattr(
        registry, "exchange", AsyncMock(side_effect=McpGrantRejectedError("refused"))
    )
    with pytest.raises(McpSignInExpiredError) as failure:
        await registry.execute("tracker", "alice", SimpleNamespace(), tool="read_ticket")
    assert failure.value.__suppress_context__
    saved = registry.store.get("alice", "mcp:tracker")
    assert saved is not None and "signed_out_at" in saved.metadata


@pytest.mark.asyncio
async def test_early_401_refreshes_once_without_retrying_the_call(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _store_grant(registry, expires_at=None)
    calls = []

    @asynccontextmanager
    async def rejecting_transport(*args, **kwargs):
        calls.append(True)
        request = httpx.Request("POST", "https://mcp.example.test/mcp")
        response = httpx.Response(401, request=request)
        raise ExceptionGroup(
            "transport", [httpx.HTTPStatusError("401", request=request, response=response)]
        )
        yield  # pragma: no cover

    monkeypatch.setattr("omnigent.server.mcp_registry.streamable_http_client", rejecting_transport)
    issued = iter(range(1, 10))
    exchange = AsyncMock(
        side_effect=lambda *args: {
            "access_token": f"fresh-{next(issued)}",
            "refresh_token": "rotated",
            "expires_in": 3600,
        }
    )
    monkeypatch.setattr(registry, "exchange", exchange)
    with pytest.raises(McpUpstreamError, match="HTTP 401"):
        await registry.execute("tracker", "alice", SimpleNamespace(), tool="read_ticket")
    assert len(calls) == 1
    assert exchange.await_count == 1
    entry = registry.services["tracker"]
    tokens = await asyncio.gather(
        *(
            registry.token(entry, "alice", SimpleNamespace(), rejected_access_token="fresh-1")
            for _ in range(3)
        )
    )
    assert tokens == ["fresh-2"] * 3
    assert exchange.await_count == 2


def _replicas(db_uri, monkeypatch, count=2):
    """Registries with their own in-process locks over one database, like server replicas."""
    monkeypatch.setattr("omnigent.server.mcp_registry.REFRESH_POLL_SECONDS", 0.01)
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "test-signing-key-32-characters-long")
    config = McpRegistryConfig(public_url="https://test", services=[_oauth_tracker()])
    return [McpRegistry(config, CredentialStore(db_uri, _FakeCipher())) for _ in range(count)]


def _count_reads(registry, monkeypatch):
    """Record each store read's ``with_secret`` flag, in order."""
    reads = []
    read = registry.store.get

    def counting_get(*args, **kwargs):
        reads.append(bool(kwargs.get("with_secret", False)))
        return read(*args, **kwargs)

    monkeypatch.setattr(registry.store, "get", counting_get)
    return reads


def _store_expired(store):
    store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "refresh"},
        metadata={"expires_at": 0},
    )


@pytest.mark.asyncio
async def test_replicas_share_one_refresh_of_an_expired_grant(db_uri, monkeypatch):
    first, second = _replicas(db_uri, monkeypatch)
    _store_expired(first.store)
    release = asyncio.Event()

    async def slow_exchange(*args):
        await release.wait()
        return {"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}

    first_exchange = AsyncMock(side_effect=slow_exchange)
    second_exchange = AsyncMock()
    monkeypatch.setattr(first, "exchange", first_exchange)
    monkeypatch.setattr(second, "exchange", second_exchange)
    entry = first.services["tracker"]
    refreshing = asyncio.create_task(first.token(entry, "alice", SimpleNamespace()))
    while not first_exchange.await_count:
        await asyncio.sleep(0)
    reads = _count_reads(second, monkeypatch)
    waiting = asyncio.create_task(second.token(entry, "alice", SimpleNamespace()))
    # A second read means it saw the claim and is polling for the result.
    await poll_until_async(lambda: len(reads) >= 2, timeout_s=5, interval_s=0.01)
    assert not waiting.done()
    release.set()
    assert await asyncio.gather(refreshing, waiting) == ["fresh", "fresh"]
    second_exchange.assert_not_awaited()
    # Polling the claim is metadata-only; only the final token read decrypts.
    assert reads.count(True) == 1
    saved = first.store.get("alice", "mcp:tracker", with_secret=True)
    assert saved.secret["refresh_token"] == "rotated"
    assert "refresh_claim" not in saved.metadata


@pytest.mark.asyncio
async def test_a_replica_waiting_on_a_refused_refresh_reports_sign_in_expired(db_uri, monkeypatch):
    first, second = _replicas(db_uri, monkeypatch)
    _store_expired(first.store)
    release = asyncio.Event()

    async def refused(*args):
        await release.wait()
        raise McpGrantRejectedError("refused")

    first_exchange = AsyncMock(side_effect=refused)
    monkeypatch.setattr(first, "exchange", first_exchange)
    monkeypatch.setattr(second, "exchange", AsyncMock())
    entry = first.services["tracker"]
    refreshing = asyncio.create_task(first.token(entry, "alice", SimpleNamespace()))
    while not first_exchange.await_count:
        await asyncio.sleep(0)
    reads = _count_reads(second, monkeypatch)
    waiting = asyncio.create_task(second.token(entry, "alice", SimpleNamespace()))
    await poll_until_async(lambda: len(reads) >= 2, timeout_s=5, interval_s=0.01)
    release.set()
    for task in (refreshing, waiting):
        with pytest.raises(McpSignInExpiredError):
            await task
    second.exchange.assert_not_awaited()
    saved = first.store.get("alice", "mcp:tracker")
    assert saved is not None and "signed_out_at" in saved.metadata


@pytest.mark.asyncio
async def test_a_failed_refresh_releases_its_claim_for_the_next_replica(db_uri, monkeypatch):
    first, second = _replicas(db_uri, monkeypatch)
    _store_expired(first.store)
    monkeypatch.setattr(
        first,
        "exchange",
        AsyncMock(side_effect=ConnectionError("MCP authorization could not reach the provider")),
    )
    monkeypatch.setattr(
        second,
        "exchange",
        AsyncMock(return_value={"access_token": "fresh", "expires_in": 3600}),
    )
    entry = first.services["tracker"]
    with pytest.raises(ConnectionError, match="could not reach"):
        await first.token(entry, "alice", SimpleNamespace())
    assert "refresh_claim" not in first.store.get("alice", "mcp:tracker").metadata
    assert await second.token(entry, "alice", SimpleNamespace()) == "fresh"


@pytest.mark.asyncio
async def test_a_crashed_replicas_claim_blocks_until_it_expires(db_uri, monkeypatch):
    (registry,) = _replicas(db_uri, monkeypatch, count=1)
    monkeypatch.setattr("omnigent.server.mcp_registry.REFRESH_WAIT_SECONDS", 0.05)
    claim = {"id": "crashed", "until": time.time() + 60}
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "refresh"},
        metadata={"expires_at": 0, "refresh_claim": claim},
    )
    exchange = AsyncMock(return_value={"access_token": "fresh", "expires_in": 3600})
    monkeypatch.setattr(registry, "exchange", exchange)
    entry = registry.services["tracker"]
    with pytest.raises(ConnectionError, match="being refreshed"):
        await registry.token(entry, "alice", SimpleNamespace())
    exchange.assert_not_awaited()
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "refresh"},
        metadata={"expires_at": 0, "refresh_claim": {**claim, "until": time.time() - 1}},
    )
    assert await registry.token(entry, "alice", SimpleNamespace()) == "fresh"


def test_conditional_writes_succeed_only_against_the_stored_metadata(registry):
    store = registry.store
    store.upsert("alice", "mcp:tracker", secret={"access_token": "a"}, metadata={"v": 1})
    assert store.replace_if_metadata(
        "alice", "mcp:tracker", expected_metadata={"v": 1}, metadata={"v": 2}
    )
    # A second writer that read the same metadata loses.
    assert not store.replace_if_metadata(
        "alice", "mcp:tracker", expected_metadata={"v": 1}, metadata={"v": 3}
    )
    assert not store.delete_if_metadata("alice", "mcp:tracker", expected_metadata={"v": 1})
    assert store.replace_if_metadata(
        "alice",
        "mcp:tracker",
        expected_metadata={"v": 2},
        metadata={"v": 4},
        secret={"access_token": "b"},
    )
    saved = store.get("alice", "mcp:tracker", with_secret=True)
    assert (saved.metadata, saved.secret) == ({"v": 4}, {"access_token": "b"})
    assert store.delete_if_metadata("alice", "mcp:tracker", expected_metadata={"v": 4})
    assert store.get("alice", "mcp:tracker") is None


def test_grant_metadata_carries_a_fresh_grant_id_each_save():
    first = McpRegistry.metadata({"expires_in": 3600})
    second = McpRegistry.metadata({"expires_in": 3600})
    assert first["grant_id"] and first["grant_id"] != second["grant_id"]
    assert McpRegistry.metadata({})["grant_id"]


@pytest.mark.asyncio
async def test_a_reconnect_between_read_and_claim_is_not_signed_out(registry, monkeypatch):
    entry = _oauth_tracker()
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "stale", "refresh_token": "old-refresh"},
        metadata={"expires_at": None, "grant_id": "old"},
    )
    replace = registry.store.replace_if_metadata
    reconnected = False

    def reconnect_then_claim(*args, **kwargs):
        nonlocal reconnected
        if not reconnected:
            reconnected = True
            # Same expiry as the grant being refreshed; only the generation differs.
            registry.store.upsert(
                "alice",
                "mcp:tracker",
                secret={"access_token": "new", "refresh_token": "new-refresh"},
                metadata={"expires_at": None, "grant_id": "new"},
            )
        return replace(*args, **kwargs)

    monkeypatch.setattr(registry.store, "replace_if_metadata", reconnect_then_claim)
    exchange = AsyncMock(return_value={"access_token": "fresh", "expires_in": 3600})
    monkeypatch.setattr(registry, "exchange", exchange)
    token = await registry.token(entry, "alice", SimpleNamespace(), rejected_access_token="stale")
    assert token == "new"
    exchange.assert_not_awaited()
    saved = registry.store.get("alice", "mcp:tracker", with_secret=True)
    assert saved.secret["refresh_token"] == "new-refresh"
    assert saved.metadata == {"expires_at": None, "grant_id": "new"}
    assert registry.connected(entry, "alice", SimpleNamespace())


@pytest.mark.asyncio
async def test_signed_out_marker_yields_to_an_old_replica_and_a_reconnect(registry, monkeypatch):
    entry = _oauth_tracker()
    _store_expired(registry.store)
    monkeypatch.setattr(
        registry, "exchange", AsyncMock(side_effect=McpGrantRejectedError("refused"))
    )
    with pytest.raises(McpSignInExpiredError):
        await registry.token(entry, "alice", SimpleNamespace())
    assert not registry.connected(entry, "alice", SimpleNamespace())

    # An older replica refreshes unconditionally, overwriting the metadata and
    # with it the marker; the account is connected again.
    registry.store.update_secret(
        "alice",
        "mcp:tracker",
        secret={"access_token": "fresh", "refresh_token": "rotated"},
        metadata={"expires_at": time.time() + 3600},
    )
    assert registry.connected(entry, "alice", SimpleNamespace())
    assert await registry.token(entry, "alice", SimpleNamespace()) == "fresh"

    # A reconnect upsert clears the marker the same way.
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "dead", "refresh_token": "dead"},
        metadata={"expires_at": 0, "signed_out_at": time.time()},
    )
    assert not registry.connected(entry, "alice", SimpleNamespace())
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "reconnected", "refresh_token": "new"},
        metadata={"expires_at": None, "grant_id": "new"},
    )
    assert registry.connected(entry, "alice", SimpleNamespace())
    assert await registry.token(entry, "alice", SimpleNamespace()) == "reconnected"


@pytest.mark.asyncio
async def test_catalog_without_the_flag_never_decrypts_or_calls_the_provider(
    oauth_app, monkeypatch
):
    registry = oauth_app.state.mcp_registry
    _store_grant(registry, expires_at=0)
    exchange = AsyncMock()
    monkeypatch.setattr(registry, "exchange", exchange)
    reads = _count_reads(registry, monkeypatch)
    # No flags object at all is the flag's default: off.
    entry = registry.services["tracker"]
    assert await registry.check_connection(entry, "alice", SimpleNamespace()) is True
    oauth_app.state.feature_flags = resolve_feature_flags({})
    assert await _catalog_connected(oauth_app) is True
    exchange.assert_not_awaited()
    assert True not in reads
    # The signed-out marker is metadata, so it is honored with the flag off too.
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "dead", "refresh_token": "dead"},
        metadata={"expires_at": 0, "signed_out_at": time.time()},
    )
    assert await _catalog_connected(oauth_app) is False
    exchange.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_survives_a_cipher_failure_on_one_grant(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _store_grant(registry, expires_at=0)
    exchange = AsyncMock()
    monkeypatch.setattr(registry, "exchange", exchange)
    read = registry.store.get

    def failing_get(*args, **kwargs):
        if kwargs.get("with_secret"):
            raise RuntimeError("cipher unavailable")
        return read(*args, **kwargs)

    monkeypatch.setattr(registry.store, "get", failing_get)
    assert await _catalog_connected(oauth_app) is True
    exchange.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_leaves_a_grant_another_replica_is_refreshing(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "expired", "refresh_token": "refresh"},
        metadata={
            "expires_at": 0,
            "refresh_claim": {"id": "other", "until": time.time() + 60},
        },
    )
    exchange = AsyncMock()
    monkeypatch.setattr(registry, "exchange", exchange)
    reads = _count_reads(registry, monkeypatch)
    assert await _catalog_connected(oauth_app) is True
    exchange.assert_not_awaited()
    assert True not in reads


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["rotated", "unreachable"])
async def test_cancelling_a_refresh_still_saves_or_releases(registry, monkeypatch, outcome):
    entry = _oauth_tracker()
    _store_expired(registry.store)
    started, release = asyncio.Event(), asyncio.Event()

    async def exchange(*args):
        started.set()
        await release.wait()
        if outcome == "unreachable":
            raise ConnectionError("MCP authorization could not reach the provider; try again")
        return {"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}

    monkeypatch.setattr(registry, "exchange", exchange)
    refreshing = asyncio.create_task(registry.token(entry, "alice", SimpleNamespace()))
    await started.wait()
    refreshing.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await refreshing
    saved = registry.store.get("alice", "mcp:tracker", with_secret=True)
    assert "refresh_claim" not in saved.metadata
    if outcome == "rotated":
        assert saved.secret["refresh_token"] == "rotated"
    else:
        assert saved.metadata == {"expires_at": 0}
        assert registry.connected(entry, "alice", SimpleNamespace())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["save", "expiry"])
async def test_a_failed_save_releases_the_refresh_claim(registry, monkeypatch, failure):
    entry = _oauth_tracker()
    _store_expired(registry.store)
    if failure == "save":
        monkeypatch.setattr(
            registry,
            "exchange",
            AsyncMock(return_value={"access_token": "fresh", "expires_in": 3600}),
        )
        replace = registry.store.replace_if_metadata
        calls = 0

        def failing_replace(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:  # the save, after the claim
                raise RuntimeError("database unavailable")
            return replace(*args, **kwargs)

        monkeypatch.setattr(registry.store, "replace_if_metadata", failing_replace)
        with pytest.raises(RuntimeError, match="database unavailable"):
            await registry.token(entry, "alice", SimpleNamespace())
    else:
        monkeypatch.setattr(
            registry,
            "exchange",
            AsyncMock(return_value={"access_token": "fresh", "expires_in": "bogus"}),
        )
        with pytest.raises(ConnectionError, match="invalid token expiry"):
            await registry.token(entry, "alice", SimpleNamespace())
    assert registry.store.get("alice", "mcp:tracker").metadata == {"expires_at": 0}
    assert registry.connected(entry, "alice", SimpleNamespace())


@pytest.mark.asyncio
async def test_a_slow_exchange_hits_the_overall_deadline_and_keeps_the_grant(
    registry, monkeypatch
):
    entry = _oauth_tracker()
    _store_expired(registry.store)
    monkeypatch.setattr("omnigent.server.mcp_registry.EXCHANGE_TIMEOUT_SECONDS", 0.05)

    class SlowClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            await asyncio.sleep(1)

    monkeypatch.setattr(httpx, "AsyncClient", SlowClient)
    started = time.monotonic()
    with pytest.raises(ConnectionError, match="could not reach the provider"):
        await registry.token(entry, "alice", SimpleNamespace())
    assert time.monotonic() - started < 0.5
    assert registry.store.get("alice", "mcp:tracker").metadata == {"expires_at": 0}
    assert registry.connected(entry, "alice", SimpleNamespace())


def _working_transport(monkeypatch):
    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield (object(), object(), None)

    class Session:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def initialize(self):
            return None

        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[], nextCursor=None)

    monkeypatch.setattr("omnigent.server.mcp_registry.streamable_http_client", transport)
    monkeypatch.setattr("omnigent.server.mcp_registry.ClientSession", Session)


@pytest.mark.asyncio
async def test_execute_stamps_last_use_at_most_hourly(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _working_transport(monkeypatch)
    now = time.time()
    stamps = {"alice": None, "bob": now - 60, "carol": now - 7200}
    for user_id, last_used in stamps.items():
        metadata = {"expires_at": None, "grant_id": user_id}
        if last_used is not None:
            metadata["last_used_at"] = last_used
        registry.store.upsert(
            user_id,
            "mcp:tracker",
            secret={"access_token": "token", "refresh_token": "refresh"},
            metadata=metadata,
        )

    for user_id in stamps:
        assert await registry.execute("tracker", user_id, SimpleNamespace()) == []

    saved = {user: registry.store.get(user, "mcp:tracker").metadata for user in stamps}
    assert saved["alice"]["last_used_at"] >= now
    assert saved["alice"]["grant_id"] == "alice"  # other metadata is preserved
    assert saved["bob"]["last_used_at"] == stamps["bob"]  # fresh stamp left alone
    assert saved["carol"]["last_used_at"] >= now  # stale stamp refreshed


@pytest.mark.asyncio
async def test_probes_and_catalog_checks_do_not_stamp_last_use(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _working_transport(monkeypatch)
    _store_grant(registry, expires_at=None)
    await registry.execute("tracker", "alice", SimpleNamespace(), initialize_only=True)
    assert "last_used_at" not in registry.store.get("alice", "mcp:tracker").metadata

    # A catalog check that refreshes an expired grant is not real use either.
    _store_grant(registry, expires_at=0)
    monkeypatch.setattr(
        registry,
        "exchange",
        AsyncMock(
            return_value={"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}
        ),
    )
    entry = registry.services["tracker"]
    assert await registry.check_connection(entry, "alice", oauth_app.state) is True
    assert "last_used_at" not in registry.store.get("alice", "mcp:tracker").metadata


@pytest.mark.asyncio
async def test_connect_stamps_last_use(oauth_app, monkeypatch):
    from omnigent.server.mcp_registry import McpOAuthHooks

    registry = oauth_app.state.mcp_registry
    registry.store.upsert(
        "alice",
        "mcp-pending:tracker",
        secret={"nonce": "nonce", "verifier": "verifier"},
        metadata={},
    )
    monkeypatch.setattr(
        registry,
        "exchange",
        AsyncMock(
            return_value={"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}
        ),
    )
    before = time.time()
    await McpOAuthHooks(registry, registry.services["tracker"]).complete(
        "alice", "code", {"nonce": "nonce", "service": "tracker"}
    )
    saved = registry.store.get("alice", "mcp:tracker")
    assert saved.metadata["last_used_at"] >= before
    assert "grant_id" in saved.metadata


@pytest.mark.asyncio
async def test_a_failed_last_use_stamp_never_fails_execute(oauth_app, monkeypatch):
    registry = oauth_app.state.mcp_registry
    _working_transport(monkeypatch)
    _store_grant(registry, expires_at=None)

    def failing_replace(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(registry.store, "replace_if_metadata", failing_replace)
    assert await registry.execute("tracker", "alice", SimpleNamespace()) == []
    assert "last_used_at" not in registry.store.get("alice", "mcp:tracker").metadata

    # Nor does a stamp touch metadata another replica is refreshing under a claim.
    monkeypatch.undo()
    _working_transport(monkeypatch)
    claim = {"id": "other", "until": time.time() + 60}
    registry.store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "token", "refresh_token": "refresh"},
        metadata={"expires_at": None, "refresh_claim": claim},
    )
    assert await registry.execute("tracker", "alice", SimpleNamespace()) == []
    saved = registry.store.get("alice", "mcp:tracker").metadata
    assert saved["refresh_claim"] == claim
    assert "last_used_at" not in saved
