"""Tests for host access checks, scoped host lists, and request identity reuse."""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, HTTPException, Request
from fastapi.dependencies.models import Dependant
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.engine import ExecutionContext

from omnigent.config import global_config_path, load_global_config
from omnigent.db import current_query_name
from omnigent.db.account_authority import account_authority_scope, current_account_user
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    CAP_CHROME_PROFILE_SETUP_CONFIG,
    HostChromeProfileSetupConfigFrame,
    HostCreateDirFrame,
    HostHelloFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.identity import HostIdentity
from omnigent.planes.routes import iter_effective_routes
from omnigent.runner.pull_request_metadata import start_capability_check
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import AuthProvider, UnifiedAuthProvider
from omnigent.server.device_grant_store import DeviceGrantStore, hash_secret
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.oidc import OIDCConfig
from omnigent.server.routes._host_access import (
    HOST_LIST_SCOPE_MAX_IDS,
    HOST_LIST_SCOPE_MAX_INPUT_IDS,
    HostAccessCheck,
)
from omnigent.server.routes.device_auth import mint_delegated_token
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.budgets import budget
from tests.server.helpers import wait_for_tunnel_registration, websocket_scope

_OWNER = "owner@example.com"
_HOST_ID = "1234567890abcdef1234567890abcdef"
_SECOND_ID = "2234567890abcdef1234567890abcdef"
_OTHER_ID = "3234567890abcdef1234567890abcdef"
_OTHER_WORKSPACE_HOST_ID = "4234567890abcdef1234567890abcdef"
_DELETED_ID = "5234567890abcdef1234567890abcdef"
_HEADERS = {"x-forwarded-email": _OWNER}

_EXCLUSIONS = {
    # The host authenticates its own tunnel connection.
    ("WS", "/v1/hosts/{host_id}/tunnel"): "The host's own tunnel connection.",
    # Host-side helpers authenticate with the host launch token.
    ("GET", "/v1/hosts/{host_id}/credentials/{provider}"): "Host launch-token authentication.",
}


def _app(
    db_uri: str, root: Path, *, auth: bool = True, provider: AuthProvider | None = None
) -> FastAPI:
    artifacts = LocalArtifactStore(str(root / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=root / "cache"),
        host_store=HostStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        auth_provider=(
            provider
            if provider is not None
            else UnifiedAuthProvider(source="header", local_single_user=False)
            if auth
            else None
        ),
        permission_store=SqlAlchemyPermissionStore(db_uri) if provider is not None else None,
        feature_flags=FeatureFlags(frozenset({Feature.CHROME_BROWSER})),
    )


@pytest.fixture()
def host_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    return _app(db_uri, tmp_path)


def test_host_id_routes_carry_dependency_or_explicit_exclusion(host_app: FastAPI) -> None:
    def walk(dependant: Dependant) -> Iterator[Dependant]:
        yield dependant
        for child in dependant.dependencies:
            yield from walk(child)

    found_exclusions = set()
    inventory: dict[str, list[str]] = {}
    uncovered = []
    for route in iter_effective_routes(host_app.routes):
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        dependencies = list(walk(dependant))
        sources = {
            source
            for dependency in dependencies
            for source in ("path", "query")
            if any(param.alias == "host_id" for param in getattr(dependency, source + "_params"))
        }
        if not sources:
            continue
        protected = any(
            isinstance(dependency.call, HostAccessCheck)
            and ("path" in sources or dependency.call.check_query_host_id)
            for dependency in dependencies
        )
        for method in sorted(getattr(route, "methods", None) or {"WS"}):
            identity = (method, route.path)
            reason = _EXCLUSIONS.get(identity)
            if protected:
                assert method != "WS", "HostAccessCheck requires an HTTP request"
            inventory.setdefault(route.endpoint.__module__, []).append(
                f"{method} {route.path} [{','.join(sorted(sources))}]: "
                f"{'dependency' if protected else reason or 'UNCOVERED'}"
            )
            if reason is not None:
                assert not protected, identity
                found_exclusions.add(identity)
            elif not protected:
                uncovered.append(identity)
    for module, routes in sorted(inventory.items()):
        print(module + "\n  " + "\n  ".join(routes))
    assert inventory
    assert not uncovered, uncovered
    assert found_exclusions == _EXCLUSIONS.keys()


@pytest.mark.parametrize("route", ["directories", "chrome_browser/profile_setup"])
@pytest.mark.parametrize("allow", [False, True])
async def test_host_access_extension_point(
    host_app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, allow: bool
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    thread = start_capability_check()
    if thread is not None:
        await asyncio.to_thread(thread.join, 10)
    host = HostProcess(
        HostIdentity(_HOST_ID, "test-host"), "http://test", interactive_shells=["bash"]
    )
    scope = websocket_scope(f"/v1/hosts/{_HOST_ID}/tunnel")
    scope["headers"] = [(b"x-forwarded-email", _OWNER.encode())]
    tunnel = ApplicationCommunicator(host_app, scope)
    await tunnel.send_input({"type": "websocket.connect"})
    assert (await tunnel.receive_output(timeout=budget(5)))["type"] == "websocket.accept"
    await tunnel.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostHelloFrame(
                    version="test",
                    frame_protocol_version=1,
                    name="test-host",
                    capabilities=[CAP_CHROME_PROFILE_SETUP_CONFIG],
                )
            ),
        }
    )
    await wait_for_tunnel_registration(tunnel, host_app.state.host_registry, _HOST_ID)

    async def check(request: Request, user_id: str, host_id: str) -> None:
        assert user_id == _OWNER
        assert host_id == request.path_params["host_id"] == _HOST_ID
        if not allow:
            raise HTTPException(status_code=451, detail="Host unavailable")

    async def serve_host() -> None:
        while True:
            frame = decode_host_frame((await tunnel.receive_output(timeout=budget(15)))["text"])
            if isinstance(frame, HostCreateDirFrame):
                result = host._handle_create_dir(frame)
            elif isinstance(frame, HostChromeProfileSetupConfigFrame):
                result = await host._handle_chrome_profile_setup_config(frame)
            else:
                continue
            await tunnel.send_input(
                {"type": "websocket.receive", "text": encode_host_frame(result)}
            )

    peer = asyncio.create_task(serve_host())
    host_app.state.host_access_check = check
    directory = tmp_path / "new-directory"
    body = (
        {"path": str(directory)}
        if route == "directories"
        else {"profile_setup": {"copy_sign_in_domains": ["example.com"]}}
    )
    method = "POST" if route == "directories" else "PUT"
    try:
        async with AsyncClient(
            transport=ASGITransport(app=host_app), base_url="http://test", headers=_HEADERS
        ) as client:
            request = asyncio.create_task(
                client.request(method, f"/v1/hosts/{_HOST_ID}/{route}", json=body)
            )
            response = await asyncio.wait_for(request, timeout=budget(5))
            assert response.status_code == (200 if allow else 451), response.text
            if route == "directories":
                assert directory.is_dir() == allow
                if allow:
                    assert response.json() == {"object": "directory", "path": str(directory)}
            else:
                config = load_global_config(global_config_path())
                assert bool(config.get("host", {}).get("chrome_browser_profile_setup")) == allow
                if allow:
                    assert response.json()["saved"]["copy_sign_in_domains"] == ["example.com"]
    finally:
        peer.cancel()
        with suppress(asyncio.CancelledError):
            await peer
        await tunnel.send_input({"type": "websocket.disconnect", "code": 1000})
        await tunnel.wait(timeout=budget(5))


@contextmanager
def _record_host_queries(db_uri: str) -> Iterator[list[str]]:
    queries: list[str] = []

    def record(
        _connection: object,
        _cursor: object,
        _statement: str,
        _parameters: object,
        context: ExecutionContext,
        _executemany: bool,
    ) -> None:
        name = current_query_name()
        if (
            name is not None
            and name.startswith("omnigent.host_store.")
            and context.compiled is not None
            and context.compiled.statement.is_select
        ):
            queries.append(name)

    engine = get_or_create_engine(db_uri)
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize(
    "ids,expected,d1",
    [
        ([_HOST_ID] * HOST_LIST_SCOPE_MAX_INPUT_IDS, [_HOST_ID], False),
        ([_SECOND_ID, f"host_{_HOST_ID}", _HOST_ID, _SECOND_ID], [_SECOND_ID, _HOST_ID], False),
        (
            [
                _HOST_ID,
                f"host_{_HOST_ID}",
                *[f"{index:032x}" for index in range(HOST_LIST_SCOPE_MAX_IDS - 1)],
            ],
            [_HOST_ID],
            False,
        ),
        ([], [], False),
        ([_OTHER_ID, _OTHER_WORKSPACE_HOST_ID, _DELETED_ID], [], False),
        (
            [
                spelling
                for index in range(51)
                for spelling in (f"{index:032x}", f"host_{index:032x}")
            ],
            [f"{index:032x}" for index in range(51)],
            False,
        ),
        pytest.param(
            [_HOST_ID, *[f"{index:032x}" for index in range(HOST_LIST_SCOPE_MAX_IDS - 1)]],
            [_HOST_ID],
            True,
            id="d1-cap",
        ),
    ],
)
async def test_host_list_scope_extension_point(
    host_app: FastAPI,
    db_uri: str,
    ids: list[str],
    expected: list[str],
    d1: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts = host_app.state.host_store
    for host_id in dict.fromkeys([_HOST_ID, _SECOND_ID, *expected]):
        hosts.upsert_on_connect(host_id, host_id, _OWNER)
    for host_id, owner in (
        (_OTHER_ID, "other@example.com"),
        (_DELETED_ID, _OWNER),
    ):
        hosts.upsert_on_connect(host_id, host_id, owner)
    hosts.delete_host(_DELETED_ID)
    with workspace_scope(current_workspace_id() + 1):
        hosts.upsert_on_connect(_OTHER_WORKSPACE_HOST_ID, "other-workspace", _OWNER)
    async with AsyncClient(
        transport=ASGITransport(app=host_app), base_url="http://test", headers=_HEADERS
    ) as client:
        baseline = (await client.get("/v1/hosts")).json()

        async def scope(request: Request, user_id: str) -> list[str] | None:
            assert request.url.path == "/v1/hosts"
            assert user_id == _OWNER
            return ids

        host_app.state.host_list_scope = scope
        if d1 and hosts._engine.dialect.name == "sqlite":
            monkeypatch.setattr(hosts._engine.dialect, "name", "cloudflare_d1")
        with _record_host_queries(db_uri) as queries:
            response = await client.get("/v1/hosts")
        assert response.status_code == 200
        assert [host["host_id"] for host in response.json()["hosts"]] == expected
        by_id = {host["host_id"]: host for host in baseline["hosts"]}
        assert response.json() == {"hosts": [by_id[host_id] for host_id in expected]}
        query_count = 2 if d1 and hosts._engine.dialect.name == "cloudflare_d1" else int(bool(ids))
        assert len(queries) == query_count, queries


@pytest.mark.parametrize(
    "case,status",
    [("auth_off", 200), ("chrome_off", 404)],
)
async def test_host_access_extension_point_boundaries(
    host_app: FastAPI, db_uri: str, tmp_path: Path, case: str, status: int
) -> None:
    if case == "auth_off":
        host_app = _app(db_uri, tmp_path, auth=False)
    host_app.state.host_store.upsert_on_connect(
        _HOST_ID, "test-host", "local" if case == "auth_off" else _OWNER
    )

    async def refuse(request: Request, user_id: str, host_id: str | None = None) -> None:
        raise HTTPException(status_code=451)

    host_app.state.host_access_check = refuse
    if case == "auth_off":
        host_app.state.host_list_scope = refuse
    if case == "chrome_off":
        host_app.state.feature_flags = FeatureFlags(frozenset())
    path = f"/v1/hosts/{_HOST_ID}"
    if case == "chrome_off":
        path += "/chrome_browser/profile_setup"
    async with AsyncClient(
        transport=ASGITransport(app=host_app), base_url="http://test"
    ) as client:
        response = await client.get(path, headers=_HEADERS)
        assert response.status_code == status, response.text
        if case == "auth_off":
            assert (await client.get("/v1/hosts")).json()["hosts"][0]["host_id"] == _HOST_ID


async def test_host_access_query_values_validation_and_path_precedence(host_app: FastAPI) -> None:
    received: list[str] = []

    async def refuse(request: Request, user_id: str, host_id: str) -> None:
        assert user_id == _OWNER
        received.append(host_id)
        if host_id == _HOST_ID:
            raise HTTPException(status_code=451)

    async with AsyncClient(
        transport=ASGITransport(app=host_app), base_url="http://test", headers=_HEADERS
    ) as client:
        hosts_baseline = await client.get("/v1/hosts")
        host_app.state.host_access_check = refuse
        for values, status in (
            ([_HOST_ID], 451),
            ([_OTHER_ID, _HOST_ID], 451),
            ([""], 422),
            ([_HOST_ID, ""], 422),
        ):
            params = [("harness", "claude-native"), ("path", "/workspace")]
            params.extend(("host_id", value) for value in values)
            response = await client.get("/v1/skills", params=params)
            assert response.status_code == status, response.text
        for params in ({}, {"host_id": _HOST_ID}):
            hosts_response = await client.get("/v1/hosts", params=params)
            assert hosts_response.status_code == hosts_baseline.status_code == 200
            assert hosts_response.json() == hosts_baseline.json()
        response = await client.get(f"/v1/hosts/{_HOST_ID}", params={"host_id": ""})
        assert response.status_code == 451
        received.clear()
        for spelling in (_HOST_ID, str(uuid.UUID(_HOST_ID)), _HOST_ID.upper(), f"host_{_HOST_ID}"):
            response = await client.get(f"/v1/hosts/{spelling}")
            assert response.status_code == 451, response.text
            response = await client.get(
                "/v1/skills",
                params={"host_id": spelling, "harness": "claude-native", "path": "/workspace"},
            )
            assert response.status_code == 451, response.text
            assert received == [_HOST_ID, _HOST_ID]
            received.clear()


@pytest.mark.parametrize(
    "failure",
    ["oversized", "input_generator", "str", "bytes"],
)
async def test_host_list_scope_errors_before_host_reads(
    host_app: FastAPI, db_uri: str, failure: str
) -> None:
    host_app.state.host_store.upsert_on_connect(_HOST_ID, "host", _OWNER)

    consumed = 0

    def ids() -> Iterator[str]:
        nonlocal consumed
        for _ in range(HOST_LIST_SCOPE_MAX_INPUT_IDS * 2):
            consumed += 1
            yield _HOST_ID

    async def scope(request: Request, user_id: str) -> list[str] | Iterator[str] | str | bytes:
        if failure == "oversized":
            return [f"{index + 1:032x}" for index in range(HOST_LIST_SCOPE_MAX_IDS + 1)]
        if failure == "input_generator":
            return ids()
        if failure == "str":
            return _HOST_ID
        if failure == "bytes":
            return _HOST_ID.encode()
        raise AssertionError(failure)

    host_app.state.host_list_scope = scope
    async with AsyncClient(
        transport=ASGITransport(app=host_app), base_url="http://test", headers=_HEADERS
    ) as client:
        with _record_host_queries(db_uri) as queries:
            response = await client.get("/v1/hosts")
    assert response.status_code == 500
    assert not queries
    if failure == "oversized":
        assert response.json()["detail"] == (
            f"host list scope exceeds {HOST_LIST_SCOPE_MAX_IDS} distinct host ids"
        )
    elif failure == "input_generator":
        assert response.json()["detail"] == (
            f"host list scope exceeds {HOST_LIST_SCOPE_MAX_INPUT_IDS} input host ids"
        )
        assert consumed == HOST_LIST_SCOPE_MAX_INPUT_IDS + 1
    else:
        assert (
            response.json()["detail"]
            == "host list scope must return an iterable of host id strings"
        )


@pytest.mark.parametrize("revoked", [False, True])
async def test_host_access_device_grant_identity(
    runtime_init: None, db_uri: str, tmp_path: Path, revoked: bool
) -> None:
    """Guard host admission's caller and authority while sharing the HTTP lookup."""
    secret = secrets.token_bytes(32)
    config = OIDCConfig(
        issuer="https://identity.example",
        client_id="host-access",
        client_secret="unused",
        redirect_uri="https://app.example/auth/callback",
        cookie_secret=secret,
        scopes="openid email profile",
        session_ttl_hours=1,
        logout_redirect_uri=None,
        allowed_domains=None,
        provider_type="oidc",
        authorization_endpoint="https://identity.example/authorize",
        token_endpoint="https://identity.example/token",
        jwks_uri=None,
        userinfo_endpoint=None,
        allow_invites=False,
    )
    provider = UnifiedAuthProvider(source="oidc", oidc_config=config)
    app = _app(db_uri, tmp_path, provider=provider)
    app.state.host_store.upsert_on_connect(_HOST_ID, "host", _OWNER)
    grants = DeviceGrantStore(db_uri)
    grant = grants.create_redeemed_grant(
        secrets.token_hex(16),
        user_id=_OWNER,
        client_id="omnigent-cli",
        refresh_token_hash=hash_secret(secrets.token_urlsafe(32), secret),
        created_at=int(time.time()),
    )
    token = mint_delegated_token(
        _OWNER,
        secret,
        3600,
        "oidc",
        grant_id=grant.id,
        client_id="omnigent-cli",
        jti=secrets.token_hex(16),
        scope=None,
    )
    if revoked:
        grants.revoke(grant.id)

    async def check(request: Request, user_id: str, host_id: str | None = None) -> None:
        assert user_id == _OWNER
        assert current_account_user() is None
        if revoked:
            raise HTTPException(status_code=418)

    engine = get_or_create_engine(db_uri)
    loop_thread = threading.get_ident()
    reads: list[int] = []

    def record(_connection, _cursor, statement, _parameters, _context, _many) -> None:
        if "FROM device_grants" in statement:
            reads.append(threading.get_ident())

    event.listen(engine, "before_cursor_execute", record)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"authorization": f"Bearer {token}"},
        ) as client:
            for installed in (False, True):
                if installed:
                    app.state.host_access_check = check
                for _ in range(2):
                    reads.clear()
                    with account_authority_scope("earlier@example.com", "earlier-generation"):
                        response = await client.get(f"/v1/hosts/{_HOST_ID}")
                    assert response.status_code == (401 if revoked else 200), response.text
                    if not revoked:
                        assert response.json()["host_id"] == _HOST_ID
                        assert response.json()["owner"] == _OWNER
                    loop_reads = sum(thread == loop_thread for thread in reads)
                    # Admission reuses the identity resolved for attribution.
                    assert (len(reads), loop_reads) == (1, 0)
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def test_host_access_other_provider_resolves_in_worker(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    loop_thread = threading.get_ident()

    class HeaderProvider(AuthProvider):
        def get_user_id(self, request: Request) -> str | None:
            request.state.identity_thread = threading.get_ident()
            return request.headers.get("x-forwarded-email")

    app = _app(db_uri, tmp_path, provider=HeaderProvider())
    app.state.host_store.upsert_on_connect(_HOST_ID, "host", _OWNER)

    async def check(request: Request, user_id: str, host_id: str) -> None:
        assert request.state.identity_thread != loop_thread
        assert (user_id, host_id) == (_OWNER, _HOST_ID)

    app.state.host_access_check = check
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=_HEADERS
    ) as client:
        response = await client.get(f"/v1/hosts/{_HOST_ID}")
    assert response.status_code == 200, response.text
    assert response.json()["owner"] == _OWNER
