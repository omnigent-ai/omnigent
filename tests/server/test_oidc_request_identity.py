"""Guard bounded HTTP identity sharing, worker routing, and live stream revalidation."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text
from starlette.requests import Request

from omnigent.db.account_authority import account_generation, current_account_user
from omnigent.db.utils import get_or_create_engine
from omnigent.debug_logging import current_user_id
from omnigent.planes.routes import iter_effective_routes, original_route
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime import init as init_runtime
from omnigent.runtime import telemetry
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.caps import RuntimeCaps
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.device_grant_store import DeviceGrantStore, hash_secret
from omnigent.server.oidc import OIDCConfig, mint_session_token
from omnigent.server.routes.device_auth import DELEGATED_SCOPE, mint_delegated_token
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.session import post_session_bundle
from tests._helpers.websocket import receive_json_before
from tests.server.helpers import build_agent_bundle

_KEY = b"t" * 32
_USER = "reader@example.test"


@dataclass
class Observation:
    path: str
    active: bool = True
    started: bool = False
    stage: str = "before"
    reads: list[tuple[str, int]] = field(default_factory=list)
    submits: list[list[int]] = field(default_factory=list)
    attribution: str | None = None
    account_user: str | None = None
    generation: str | None = None


_observation: ContextVar[Observation | None] = ContextVar("identity_observation", default=None)


class CountingExecutor(ThreadPoolExecutor):
    def submit(self, fn, /, *args, **kwargs):
        observation = _observation.get()
        worker: list[int] = []
        if observation is not None and observation.active:
            observation.submits.append(worker)

        def run():
            worker.append(threading.get_ident())
            return fn(*args, **kwargs)

        return super().submit(run)


@dataclass
class IdentityApp:
    app: Any
    provider: UnifiedAuthProvider
    grants: DeviceGrantStore
    conversations: SqlAlchemyConversationStore
    permissions: SqlAlchemyPermissionStore
    db_uri: str
    mode: str
    generation: str | None
    observations: list[Observation] = field(default_factory=list)
    loop_thread: int = 0
    client: TestClient = field(init=False)
    session_id: str = ""
    agent_id: str = ""
    grant_id: str = ""
    grant_token: str = ""

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        observation = Observation(f"{scope['type']} {scope['path']}")
        self.observations.append(observation)
        token = _observation.set(observation)

        async def observe_send(message):
            if message["type"] == "http.response.start":
                observation.started = True
                observation.stage = "after"
                observation.attribution = current_user_id()
                observation.account_user = current_account_user()
                if observation.account_user is not None:
                    observation.generation = account_generation(observation.account_user)
            elif message["type"] == "websocket.accept":
                observation.stage = "accepted"
            await send(message)

        try:
            await self.app(scope, receive, observe_send)
        finally:
            observation.active = False
            _observation.reset(token)

    def plain(self, user: str = _USER) -> str:
        return mint_session_token(user, _KEY, 3600, self.mode, account_generation=self.generation)

    def grant(self, user: str = _USER, *, scope: str | None = None) -> tuple[str, str]:
        grant_id = uuid.uuid4().hex
        self.permissions.ensure_user(user)
        self.grants.create_redeemed_grant(
            grant_id,
            user_id=user,
            client_id="sample-client",
            refresh_token_hash=hash_secret(uuid.uuid4().hex, _KEY),
            created_at=int(time.time()),
        )
        return grant_id, mint_delegated_token(
            user,
            _KEY,
            3600,
            self.mode,
            grant_id=grant_id,
            client_id="sample-client",
            jti=uuid.uuid4().hex,
            scope=scope,
            account_generation=self.generation,
        )

    @property
    def headers(self) -> dict[str, str]:
        if self.mode == "header":
            return {"X-Forwarded-Email": _USER}
        return {"Authorization": f"Bearer {self.grant_token}"}

    @property
    def mcp_path(self) -> str:
        return f"/v1/sessions/{self.session_id}/agent/mcp-servers"

    def agent_headers(self) -> dict[str, str]:
        source = self.conversations.create_conversation(
            agent_id=self.agent_id, runner_id="sample-runner"
        )
        self.permissions.grant(_USER, source.id, LEVEL_OWNER)
        return {**self.headers, ORCHESTRATION_SOURCE_HEADER: source.id}


@pytest.fixture
def identity_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
) -> Iterator[IdentityApp]:
    mode = getattr(request, "param", "oidc")
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", mode)
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    monkeypatch.setenv("OMNIGENT_DEVICE_GRANT_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "0")
    monkeypatch.setenv("OMNIGENT_FEATURES", "factory,serving_capacity")
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-creds"))
    db_uri = f"sqlite:///{tmp_path / 'identity.db'}"
    telemetry.init()
    permissions = SqlAlchemyPermissionStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    files = SqlAlchemyFileStore(db_uri)
    comments = SqlAlchemyCommentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
    init_runtime(
        agent_cache=cache,
        caps=RuntimeCaps(),
        agent_store=agents,
        file_store=files,
        conversation_store=conversations,
        artifact_store=artifacts,
        comment_store=comments,
    )
    accounts = None
    generation = None
    if mode == "accounts":
        config = AccountsConfig(_KEY, 8, "http://testserver", None, 3600, 3600)
        provider = UnifiedAuthProvider(source=mode, accounts_config=config)
        accounts = SqlAlchemyAccountStore(db_uri)
        account = accounts.create_user_with_password(_USER, "unused-password-hash")
        generation = account.account_generation
    elif mode == "header":
        provider = UnifiedAuthProvider(source=mode, local_single_user=False)
    else:
        config = OIDCConfig(
            issuer="https://idp.example.test",
            client_id="sample-client",
            client_secret="sample-secret",
            redirect_uri="http://testserver/auth/callback",
            cookie_secret=_KEY,
            scopes="openid email profile",
            session_ttl_hours=8,
            logout_redirect_uri=None,
            allowed_domains=None,
            provider_type="oidc",
            authorization_endpoint="https://idp.example.test/authorize",
            token_endpoint="https://idp.example.test/token",
            jwks_uri="https://idp.example.test/jwks",
            userinfo_endpoint=None,
            allow_invites=False,
        )
        provider = UnifiedAuthProvider(source=mode, oidc_config=config)
    app = create_app(
        agent_store=agents,
        file_store=files,
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=cache,
        comment_store=comments,
        permission_store=permissions,
        host_store=HostStore(db_uri),
        auth_provider=provider,
        account_store=accounts,
    )
    observed = IdentityApp(
        app,
        provider,
        DeviceGrantStore(db_uri),
        conversations,
        permissions,
        db_uri,
        mode,
        generation,
    )

    def capture(connection, cursor, statement, parameters, context, executemany):
        observation = _observation.get()
        if (
            observation is not None
            and observation.active
            and "device_grants" in statement
            and statement.lstrip().upper().startswith("SELECT")
        ):
            observation.reads.append((observation.stage, threading.get_ident()))

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        with TestClient(
            observed, raise_server_exceptions=False, client=("127.0.0.1", 50000)
        ) as client:
            observed.client = client

            async def install_executor():
                asyncio.get_running_loop().set_default_executor(CountingExecutor(max_workers=4))
                observed.loop_thread = threading.get_ident()

            client.portal.call(install_executor)
            observed.grant_id, observed.grant_token = observed.grant()
            headers = (
                {"X-Forwarded-Email": _USER}
                if mode == "header"
                else {"Authorization": f"Bearer {observed.plain()}"}
            )
            response = post_session_bundle(
                client.post, "/v1/sessions", build_agent_bundle("sample-agent"), headers=headers
            )
            assert response.status_code == 201, response.text
            observed.session_id = response.json()["session_id"]
            observed.agent_id = response.json()["agent_id"]
            observed.observations.clear()
            yield observed
            request.node.user_properties.append(
                (
                    "observations",
                    json.dumps(
                        [
                            {
                                "path": o.path,
                                "reads": len(o.reads),
                                "loop_reads": sum(t == observed.loop_thread for _, t in o.reads),
                                "stages": [s for s, _ in o.reads],
                                "submits": len(o.submits),
                                "user": o.attribution,
                            }
                            for o in observed.observations
                        ]
                    ),
                )
            )
    finally:
        event.remove(Engine, "before_cursor_execute", capture)


def test_mcp_server_read_is_shared_off_loop(identity_app: IdentityApp):
    app = identity_app
    response = app.client.get(app.mcp_path, headers=app.headers)
    assert response.status_code == 200, response.text
    observation = app.observations[-1]
    assert observation.reads
    assert len(observation.reads) == 1
    assert all(thread != app.loop_thread for _, thread in observation.reads)


def test_session_list_read_is_shared_off_loop(identity_app: IdentityApp):
    app = identity_app
    response = app.client.get("/v1/sessions", headers=app.headers)
    assert response.status_code == 200, response.text
    assert app.session_id in {row["id"] for row in response.json()["data"]}
    observation = app.observations[-1]
    assert len(observation.reads) == 1
    assert observation.reads[0][1] != app.loop_thread


@pytest.mark.parametrize("credential", ["anonymous", "cookie", "grant"])
def test_only_store_backed_lookup_adds_executor_submit(identity_app: IdentityApp, credential: str):
    app = identity_app
    headers = app.headers if credential == "grant" else {}
    if credential == "cookie":
        app.client.cookies.set(app.provider.session_cookie_name, app.plain())
    assert app.client.get("/health", headers=headers).status_code == 200
    observation = app.observations[-1]
    expected = int(credential == "grant")
    assert len(observation.submits) == expected
    assert len(observation.reads) == expected
    if expected:
        assert observation.submits[0] == [observation.reads[0][1]]
        assert observation.reads[0][1] != app.loop_thread


def test_agent_sse_first_post_start_check_and_revocation(identity_app: IdentityApp):
    app = identity_app
    headers = app.agent_headers()
    source_id = headers[ORCHESTRATION_SOURCE_HEADER]
    child = app.conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=app.session_id, agent_id=app.agent_id
    )
    path = f"/v1/sessions/{app.session_id}/stream"
    route = original_route(
        next(
            r
            for r in iter_effective_routes(app.app.routes)
            if r.path == "/v1/sessions/{session_id}/stream"
        )
    )
    original = route.handle
    origins = []

    async def first_check(scope, receive, send):
        connection = Request(dict(scope))

        async def check_at_start(message):
            await send(message)
            if message["type"] == "http.response.start":
                # Run before the response's body iterator can yield or do other work.
                observation = _observation.get()
                observation.stage = "first"
                origins.append(
                    app.app.state.agent_session_scope.source(
                        connection, fresh=True, include_unfiled=True
                    )
                )
                token = _observation.set(None)
                try:
                    assert app.grants.revoke(app.grant_id)
                finally:
                    _observation.reset(token)
                observation.stage = "revoked"
                origins.append(
                    app.app.state.agent_session_scope.source(
                        connection, fresh=True, include_unfiled=True
                    )
                )
                observation.stage = "stream"

        await original(scope, receive, check_at_start)

    route.handle = first_check

    async def consume():
        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "scheme": "http",
            "http_version": "1.1",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 50000),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "asgi": {"version": "3.0", "spec_version": "2.0"},
        }
        comm = ApplicationCommunicator(app, scope)
        await comm.send_input({"type": "http.request", "body": b"", "more_body": False})
        messages = []
        try:
            for _ in range(12):
                message = await comm.receive_output(timeout=10)
                messages.append(message)
                if b"session.changed_files.invalidated" in message.get("body", b""):
                    break
        finally:
            await comm.send_input({"type": "http.disconnect"})
            await comm.wait(timeout=10)
        return messages

    messages = app.client.portal.call(consume)
    assert messages[0]["status"] == 200
    assert origins[0].sessions == ((source_id, None),)
    assert origins[1].sessions == ()
    observation = app.observations[-1]
    assert [stage for stage, _ in observation.reads].count("first") == 1
    assert [stage for stage, _ in observation.reads].count("revoked") == 1
    assert [stage for stage, _ in observation.reads].count("stream") == 2
    body = b"".join(m.get("body", b"") for m in messages)
    assert b"session.changed_files.invalidated" in body
    assert child.id.encode() not in body


@pytest.mark.parametrize("agent", [False, True])
def test_websocket_watch_after_revocation(identity_app: IdentityApp, agent: bool):
    app = identity_app
    headers = app.agent_headers() if agent else app.headers
    reads = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if "device_grants" in statement and statement.lstrip().upper().startswith("SELECT"):
            reads.append(threading.get_ident())

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        with app.client.websocket_connect("/v1/sessions/updates", headers=headers) as ws:
            observation = app.observations[-1]
            observation.stage = "watch_before"
            reads.clear()
            ws.send_json({"type": "watch", "session_ids": [app.session_id]})
            before = receive_json_before(ws, time.monotonic() + 10)
            before_reads = len(reads)
            assert app.grants.revoke(app.grant_id)
            reads.clear()
            observation.stage = "watch_after"
            ws.send_json({"type": "watch", "session_ids": [app.session_id]})
            after = receive_json_before(ws, time.monotonic() + 10)
            assert len(reads) == before_reads == int(agent)
            assert before["type"] == after["type"] == "snapshot"
            assert app.session_id in json.dumps(before)
            # Transport trace IDs vary independently of the watched snapshot.
            assert {k: v for k, v in before.items() if k != "traceparent"} == {
                k: v for k, v in after.items() if k != "traceparent"
            }
    finally:
        event.remove(Engine, "before_cursor_execute", capture)


def test_buffered_response_ends_identity_share(identity_app: IdentityApp):
    app = identity_app
    route = original_route(
        next(
            r
            for r in iter_effective_routes(app.app.routes)
            if r.path == "/v1/sessions" and "GET" in r.methods
        )
    )
    original = route.handle
    users = []

    async def after_start(scope, receive, send):
        connection = Request(dict(scope))

        async def probe(message):
            await send(message)
            if message["type"] == "http.response.start":
                observation = _observation.get()
                assert not observation.started
                observation.stage = "route_started"
                users.append(app.provider.get_user_id(connection))

        await original(scope, receive, probe)

    route.handle = after_start
    assert app.client.get("/v1/sessions", headers=app.headers).status_code == 200
    assert users == [_USER]
    assert sum(stage == "route_started" for stage, _ in app.observations[-1].reads) == 1


@pytest.mark.parametrize(
    "path",
    ["/health", "/auth/login", "/auth/callback", "/.well-known/omnigent.json", "/v1/sessions"],
)
def test_failed_store_read_preserves_route_error_boundary(identity_app: IdentityApp, path: str):
    app = identity_app
    anonymous = app.client.get(path, follow_redirects=False)
    with get_or_create_engine(app.db_uri).begin() as db:
        db.execute(text("ALTER TABLE device_grants RENAME TO unavailable_grants"))
    response = app.client.get(path, headers=app.headers, follow_redirects=False)
    expected_reads = 2 if path == "/v1/sessions" else 1
    assert len(app.observations[-1].reads) == expected_reads
    assert "x-request-id" in response.headers
    assert "connection" not in response.headers
    if path == "/v1/sessions":
        assert response.status_code == 500
        assert response.json() == {
            "error": {"code": "internal_error", "message": "An internal error occurred."}
        }
    else:
        assert response.status_code == anonymous.status_code
        assert response.content == anonymous.content


def test_scoped_token_keeps_path_restriction(identity_app: IdentityApp):
    app = identity_app
    _, token = app.grant(scope=DELEGATED_SCOPE)
    headers = {"Authorization": f"Bearer {token}"}
    assert app.client.get("/v1/sessions", headers=headers).status_code == 200
    response = app.client.get("/v1/me", headers=headers)
    assert response.status_code == 401
    assert app.observations[-1].attribution is None


def test_cookie_precedes_different_grant_bearer(identity_app: IdentityApp):
    app = identity_app
    _, token = app.grant("other@example.test")
    app.client.cookies.set(app.provider.session_cookie_name, app.plain())
    response = app.client.get("/v1/sessions", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert app.session_id in {row["id"] for row in response.json()["data"]}
    assert app.observations[-1].attribution == _USER
    assert app.observations[-1].reads == []


@pytest.mark.parametrize(
    "path,status,body",
    [
        ("/health", 200, b'{"status":"ok"}'),
        ("/auth/login", 302, b""),
        ("/auth/callback", 400, b'{"error":"Missing code or state parameter"}'),
    ],
)
def test_anonymous_public_routes(identity_app: IdentityApp, path: str, status: int, body: bytes):
    response = identity_app.client.get(path, follow_redirects=False)
    assert response.status_code == status
    assert response.content == body
    assert "x-request-id" in response.headers
    assert "connection" not in response.headers
    expected_headers = {"content-length", "x-request-id"}
    if path == "/auth/login":
        expected_headers.update({"location", "set-cookie"})
        assert response.headers["location"].startswith("https://idp.example.test/authorize?")
        cookie = response.headers["set-cookie"]
        assert cookie.startswith("ap_auth_state=")
        assert "; HttpOnly; Max-Age=300; Path=/; SameSite=lax" in cookie
    else:
        expected_headers.add("content-type")
        assert response.headers["content-type"] == "application/json"
    assert set(response.headers) == expected_headers
    assert response.headers["content-length"] == str(len(body))
    assert identity_app.observations[-1].reads == []


def test_revoked_grant_has_no_attribution(identity_app: IdentityApp):
    app = identity_app
    assert app.grants.revoke(app.grant_id)
    response = app.client.get("/v1/sessions", headers=app.headers)
    assert response.status_code == 401
    assert response.json() == {
        "error": {"code": "unauthorized", "message": "Authentication required"}
    }
    assert app.observations[-1].attribution is None


def test_grant_hint_still_requires_full_token_validation(identity_app: IdentityApp):
    """Guard verification when an unverified grant hint chooses the worker."""
    app = identity_app
    token = mint_delegated_token(
        _USER,
        b"x" * 32,
        3600,
        "oidc",
        grant_id=app.grant_id,
        client_id="sample-client",
        jti=uuid.uuid4().hex,
        scope=None,
    )
    response = app.client.get("/v1/sessions", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    observation = app.observations[-1]
    assert observation.attribution is None
    assert observation.reads == []


def test_grant_attributes_user_on_serving_task(identity_app: IdentityApp):
    app = identity_app
    response = app.client.get("/v1/sessions", headers=app.headers)
    assert response.status_code == 200
    assert app.observations[-1].attribution == _USER


def test_account_check_restores_authority_on_serving_task(identity_app: IdentityApp):
    """Guard context restoration when an OIDC provider also validates account generations."""
    app = identity_app
    accounts = SqlAlchemyAccountStore(app.db_uri)
    user = "account-reader"
    account = accounts.create_user_with_password(user, "unused-password-hash")
    app.provider.set_account_check(accounts.accepts_generation)
    app.generation = account.account_generation
    _, token = app.grant(user)
    response = app.client.get("/health", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    observation = app.observations[-1]
    assert observation.attribution == observation.account_user == user
    assert observation.generation == account.account_generation


def test_scope_copy_with_different_path_resolves_fresh(identity_app: IdentityApp):
    """Guard path-dependent validation when an internal caller constructs another connection."""
    app = identity_app
    _, token = app.grant(scope=DELEGATED_SCOPE)
    route = original_route(
        next(
            r
            for r in iter_effective_routes(app.app.routes)
            if r.path == "/v1/sessions" and "GET" in r.methods
        )
    )
    original = route.handle
    identities = []

    async def different_path(scope, receive, send):
        connection = Request({**scope, "path": "/v1/me", "raw_path": b"/v1/me"})
        identities.append(app.provider.get_user_id(connection))
        await original(scope, receive, send)

    route.handle = different_path
    response = app.client.get("/v1/sessions", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert identities == [None]


@pytest.mark.parametrize("identity_app", ["accounts", "header"], indirect=True)
def test_other_auth_modes_keep_reads_and_users(identity_app: IdentityApp):
    app = identity_app
    for path in ("/v1/sessions", app.mcp_path):
        response = app.client.get(path, headers=app.headers)
        assert response.status_code == 200, response.text
        observation = app.observations[-1]
        assert observation.attribution == _USER
        expected = int(app.mode == "accounts")
        assert len(observation.reads) == expected
        assert all(thread != app.loop_thread for _, thread in observation.reads)
