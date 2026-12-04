"""Tests for the server's port-forward relay WebSocket route.

The route at
``/v1/sessions/{session_id}/resources/ports/{port}/connect``
authorizes the caller (owner or a direct EDIT / MANAGE grantee,
Bearer only, no browser Origin, no runner-minted token) and then
proxies raw bytes to the runner's matching endpoint through the
tunnel factory, mirroring the terminal-attach route.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.entities import Conversation, SessionPermission
from omnigent.runner.routing import RoutedRunner
from omnigent.runtime import _globals, set_runner_router, set_runner_ws_factory
from omnigent.server._runner_ws_tunnel import _RUNNER_PATH_RE
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    UnifiedAuthProvider,
)
from omnigent.server.oidc import mint_session_token
from omnigent.server.routes.port_forward import (
    PortForwardLimiter,
    create_port_forward_router,
)

_COOKIE_SECRET = b"test-cookie-secret"


class _StubPermissionStore:
    """Minimal in-memory permission store for port-forward auth tests."""

    def __init__(self) -> None:
        self._grants: dict[tuple[str, str], SessionPermission] = {}
        self._admins: set[str] = set()

    def get(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        return self._grants.get((user_id, conversation_id))

    def get_direct(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        return self.get(user_id, conversation_id)

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins

    def add_grant(self, user_id: str, conversation_id: str, level: int) -> None:
        self._grants[(user_id, conversation_id)] = SessionPermission(
            user_id=user_id,
            conversation_id=conversation_id,
            level=level,
        )


class _StubConversationStore:
    """Minimal in-memory conversation store for port-forward auth tests."""

    def __init__(self) -> None:
        self._conversations: dict[str, Conversation] = {}

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        return self._conversations.get(conversation_id)

    def add(self, conversation_id: str, **fields: Any) -> None:
        self._conversations[conversation_id] = Conversation(
            id=conversation_id,
            created_at=0,
            updated_at=0,
            root_conversation_id=conversation_id,
            **fields,
        )


def _accounts_provider() -> UnifiedAuthProvider:
    return UnifiedAuthProvider(
        source="accounts",
        accounts_config=AccountsConfig(
            cookie_secret=_COOKIE_SECRET,
            session_ttl_hours=8,
            base_url="https://a.test",
            init_admin_password="admin-password",
            invite_ttl_seconds=3600,
            magic_ttl_seconds=300,
        ),
    )


def _user_token(provider: UnifiedAuthProvider, user_id: str) -> str:
    """A plain user session JWT (no token_kind claim)."""
    return mint_session_token(user_id, _COOKIE_SECRET, 3600, "accounts")


def _runner_token(provider: UnifiedAuthProvider, user_id: str) -> str:
    """A runner-minted owner token (token_kind == "runner")."""
    token = provider.mint_runner_token(user_id, 1800)
    assert token is not None
    return token


class _FakeRunnerWSConn:
    """Stand-in for a tunneled runner WS connection."""

    def __init__(self, *, outgoing: list[bytes] | None = None) -> None:
        self.outgoing: list[bytes] = list(outgoing or [])
        self.received: list[bytes | str] = []

    async def send(self, data: bytes | str) -> None:
        self.received.append(data)

    async def recv(self) -> bytes | str:
        if self.outgoing:
            return self.outgoing.pop(0)
        from websockets.exceptions import ConnectionClosedOK
        from websockets.frames import Close

        raise ConnectionClosedOK(Close(1000, ""), None, None)


class _FakeRunnerWSFactory:
    """Callable matching the ``set_runner_ws_factory`` shape."""

    def __init__(self, conn: _FakeRunnerWSConn) -> None:
        self._conn = conn
        self.calls: list[str] = []

    def __call__(self, path: str):
        self.calls.append(path)

        class _CM:
            def __init__(self_inner, conn: _FakeRunnerWSConn) -> None:
                self_inner._conn = conn

            async def __aenter__(self_inner) -> _FakeRunnerWSConn:
                return self_inner._conn

            async def __aexit__(self_inner, exc_type, exc, tb) -> None:
                return None

        return _CM(self._conn)


@pytest.fixture
def runner_factory_reset() -> Iterator[None]:
    """Clear the runner WS factory at test start and restore it after."""
    prior = _globals._runner_ws_factory
    set_runner_ws_factory(None)
    yield
    set_runner_ws_factory(prior)


@pytest.fixture
def runner_router_reset() -> Iterator[None]:
    """Clear the runner router at test start and restore it after."""
    prior = _globals._runner_router
    set_runner_router(None)
    yield
    set_runner_router(prior)


class _FakeRunnerRouter:
    """Stand-in for RunnerRouter serving one canned HTTP client."""

    def __init__(self, handler) -> None:
        self._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="http://runner",
        )
        self.calls: list[tuple[str, Conversation | None]] = []

    def client_for_session_resources(
        self,
        conversation_id: str,
        *,
        conversation: Conversation | None = None,
    ) -> RoutedRunner:
        self.calls.append((conversation_id, conversation))
        return RoutedRunner(runner_id="runner_a", client=self._client)


def _make_app(
    *,
    provider: UnifiedAuthProvider,
    perm_store: _StubPermissionStore,
    conv_store: _StubConversationStore,
) -> FastAPI:
    app = FastAPI()
    app.include_router(
        create_port_forward_router(
            auth_provider=provider,
            permission_store=perm_store,  # type: ignore[arg-type]
            conversation_store=conv_store,  # type: ignore[arg-type]
            idle_timeout_s=3600,
            recheck_s=3600,
        ),
        prefix="/v1",
    )
    return app


def _seed(
    perm_store: _StubPermissionStore,
    conv_store: _StubConversationStore,
    *,
    session_id: str = "conv_alice",
    grants: dict[str, int] | None = None,
) -> None:
    conv_store.add(session_id)
    for user_id, level in (grants or {}).items():
        perm_store.add_grant(user_id, session_id, level)


def _connect(
    app: FastAPI,
    path: str,
    *,
    token: str | None,
    origin: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> None:
    """Open the relay WS; the caller asserts on the disconnect code."""
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if origin is not None:
        headers["Origin"] = origin
    if extra_headers:
        headers.update(extra_headers)
    with TestClient(app).websocket_connect(path, headers=headers):
        pass


# ── Auth: who may forward ────────────────────────────────────


def test_port_forward_owner_allowed(runner_factory_reset: None) -> None:
    """The session owner reaches the runner relay."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    conn = _FakeRunnerWSConn(outgoing=[b"hello"])
    factory = _FakeRunnerWSFactory(conn)
    set_runner_ws_factory(factory)

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_alice/resources/ports/3000/connect",
        headers={"Authorization": f"Bearer {_user_token(provider, 'alice@example.com')}"},
    ) as ws:
        assert ws.receive_bytes() == b"hello"

    assert factory.calls == ["/v1/sessions/conv_alice/resources/ports/3000/connect"]


def test_port_forward_edit_and_manage_grants_allowed(runner_factory_reset: None) -> None:
    """Direct EDIT and MANAGE grantees may forward; READ may not."""
    provider = _accounts_provider()
    for level, allowed in ((LEVEL_EDIT, True), (LEVEL_MANAGE, True), (LEVEL_READ, False)):
        perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
        _seed(perm_store, conv_store, grants={"bob@example.com": level})
        app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
        factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
        set_runner_ws_factory(factory)
        path = "/v1/sessions/conv_alice/resources/ports/3000/connect"
        token = _user_token(provider, "bob@example.com")
        if allowed:
            with TestClient(app).websocket_connect(
                path, headers={"Authorization": f"Bearer {token}"}
            ):
                pass
            assert factory.calls == [path]
        else:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                _connect(app, path, token=token)
            assert exc_info.value.code == 1008
            assert factory.calls == []


def test_port_forward_public_grant_refused(runner_factory_reset: None) -> None:
    """A public grant does not qualify, even at EDIT level."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(
        perm_store,
        conv_store,
        grants={RESERVED_USER_PUBLIC: LEVEL_EDIT},
    )
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        _connect(
            app,
            "/v1/sessions/conv_alice/resources/ports/3000/connect",
            token=_user_token(provider, "mallory@example.com"),
        )
    assert exc_info.value.code == 1008
    assert factory.calls == []


def test_port_forward_admin_bypass_refused(runner_factory_reset: None) -> None:
    """An admin without a direct grant may not forward."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store)
    perm_store._admins.add("admin@example.com")
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        _connect(
            app,
            "/v1/sessions/conv_alice/resources/ports/3000/connect",
            token=_user_token(provider, "admin@example.com"),
        )
    assert exc_info.value.code == 1008
    assert factory.calls == []


def test_port_forward_runner_minted_token_refused(runner_factory_reset: None) -> None:
    """A runner-minted owner token cannot open a forward by itself."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        _connect(
            app,
            "/v1/sessions/conv_alice/resources/ports/3000/connect",
            token=_runner_token(provider, "alice@example.com"),
        )
    assert exc_info.value.code == 1008
    assert factory.calls == []


def test_port_forward_runner_token_claim_is_distinguishable() -> None:
    """The runner token carries token_kind == "runner"; a user token does not."""
    provider = _accounts_provider()
    assert provider.is_runner_token(_BearerRequest(_runner_token(provider, "alice@example.com")))
    assert not provider.is_runner_token(_BearerRequest(_user_token(provider, "alice@example.com")))
    assert not provider.is_runner_token(_BearerRequest("not-a-token"))


class _BearerRequest:
    """Minimal HTTPConnection-shaped stub carrying one Bearer token."""

    def __init__(self, token: str) -> None:
        self.cookies: dict[str, str] = {}
        self.headers = {"Authorization": f"Bearer {token}"}
        self.scope: dict[str, Any] = {}


def test_port_forward_browser_origin_refused(runner_factory_reset: None) -> None:
    """A browser Origin header is rejected on the relay route."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        _connect(
            app,
            "/v1/sessions/conv_alice/resources/ports/3000/connect",
            token=_user_token(provider, "alice@example.com"),
            origin="https://evil.example.com",
        )
    assert exc_info.value.code == 4403
    assert factory.calls == []


def test_port_forward_requires_bearer(runner_factory_reset: None) -> None:
    """No Authorization header means no relay, even with a valid identity."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        _connect(
            app,
            "/v1/sessions/conv_alice/resources/ports/3000/connect",
            token=None,
        )
    assert exc_info.value.code == 1008
    assert factory.calls == []


def test_port_forward_denylisted_port_refused(runner_factory_reset: None) -> None:
    """A denylisted port is refused before the runner is dialled."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with TestClient(app).websocket_connect(
            "/v1/sessions/conv_alice/resources/ports/0/connect",
            headers={"Authorization": f"Bearer {_user_token(provider, 'alice@example.com')}"},
        ):
            pass
    assert exc_info.value.code == 1008
    assert factory.calls == []


# ── Routing: the tunnel factory accepts the new path ─────────


def test_runner_path_re_allows_port_forward_path() -> None:
    """The tunnel factory regex admits the ports route and still rejects others."""
    assert _RUNNER_PATH_RE.match("/v1/sessions/conv_1/resources/ports/3000/connect") is not None
    assert _RUNNER_PATH_RE.match("/v1/sessions/conv_1/resources/terminals/t1/attach") is not None
    assert _RUNNER_PATH_RE.match("/v1/sessions/conv_1/resources/ports/3000") is None
    assert _RUNNER_PATH_RE.match("/v1/sessions/conv_1/resources/files") is None
    # Like the terminal pattern, the regex is a prefix match so a
    # query string still routes; the runner route itself rejects
    # anything that is not exactly the connect path.


# ── Caps ─────────────────────────────────────────────────────


async def test_port_forward_limiter_caps_per_user_and_runner() -> None:
    """One user and one runner each have a finite number of slots."""
    limiter = PortForwardLimiter(max_per_user=1, max_per_runner=2)
    assert await limiter.acquire("alice@example.com", "runner_a")
    assert not await limiter.acquire("alice@example.com", "runner_b")
    assert await limiter.acquire("bob@example.com", "runner_a")
    assert not await limiter.acquire("carol@example.com", "runner_a")
    await limiter.release("alice@example.com", "runner_a")
    assert await limiter.acquire("carol@example.com", "runner_a")


async def test_port_forward_limiter_release_is_idempotent() -> None:
    """Releasing a slot never taken does not go negative."""
    limiter = PortForwardLimiter(max_per_user=1, max_per_runner=1)
    await limiter.release("alice@example.com", "runner_a")
    assert await limiter.acquire("alice@example.com", "runner_a")


# ── List: GET /sessions/{id}/resources/ports ────────────────


def _list_ports(
    app: FastAPI,
    path: str,
    *,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
):
    """GET the listening-ports list; the caller asserts on the response."""
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    return TestClient(app).get(path, headers=headers)


def test_list_listening_ports_requires_bearer(runner_router_reset: None) -> None:
    """No Authorization header means no list, even for the owner."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)

    assert _list_ports(app, "/v1/sessions/conv_alice/resources/ports").status_code == 403


def test_list_listening_ports_read_grant_refused(runner_router_reset: None) -> None:
    """A READ grantee may not list listening ports."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"bob@example.com": LEVEL_READ})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    set_runner_router(_FakeRunnerRouter(lambda request: httpx.Response(200, json={"ports": []})))

    resp = _list_ports(
        app,
        "/v1/sessions/conv_alice/resources/ports",
        token=_user_token(provider, "bob@example.com"),
    )
    assert resp.status_code == 403


def test_list_listening_ports_runner_token_refused(runner_router_reset: None) -> None:
    """A runner-minted owner token cannot list listening ports."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    set_runner_router(_FakeRunnerRouter(lambda request: httpx.Response(200, json={"ports": []})))

    resp = _list_ports(
        app,
        "/v1/sessions/conv_alice/resources/ports",
        token=_runner_token(provider, "alice@example.com"),
    )
    assert resp.status_code == 403


def test_list_listening_ports_unknown_session_is_404(runner_router_reset: None) -> None:
    """A session with no conversation row is 404, not 403."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)

    resp = _list_ports(
        app,
        "/v1/sessions/conv_missing/resources/ports",
        token=_user_token(provider, "alice@example.com"),
    )
    assert resp.status_code == 404


def test_list_listening_ports_owner_gets_proxied_list(runner_router_reset: None) -> None:
    """The owner receives the runner's list, via the session's runner."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ports": [3000, 8080]})

    router = _FakeRunnerRouter(_handler)
    set_runner_router(router)

    resp = _list_ports(
        app,
        "/v1/sessions/conv_alice/resources/ports",
        token=_user_token(provider, "alice@example.com"),
    )
    assert resp.status_code == 200
    assert resp.json() == {"ports": [3000, 8080]}
    assert [request.url.path for request in seen] == ["/v1/sessions/conv_alice/resources/ports"]
    assert router.calls[0][0] == "conv_alice"
    assert router.calls[0][1] is not None and router.calls[0][1].id == "conv_alice"


def test_list_listening_ports_runner_failure_is_502(runner_router_reset: None) -> None:
    """A failing runner endpoint is a 502, not a leaked runner error."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    set_runner_router(
        _FakeRunnerRouter(lambda request: httpx.Response(500, json={"detail": "boom"}))
    )

    resp = _list_ports(
        app,
        "/v1/sessions/conv_alice/resources/ports",
        token=_user_token(provider, "alice@example.com"),
    )
    assert resp.status_code == 502


def test_list_listening_ports_malformed_runner_body_is_502(
    runner_router_reset: None,
) -> None:
    """A runner body that is not {"ports": [ints]} is a 502."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    set_runner_router(
        _FakeRunnerRouter(lambda request: httpx.Response(200, json={"ports": ["3000"]}))
    )

    resp = _list_ports(
        app,
        "/v1/sessions/conv_alice/resources/ports",
        token=_user_token(provider, "alice@example.com"),
    )
    assert resp.status_code == 502


def test_list_listening_ports_without_router_lists_locally(
    runner_router_reset: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no runner router, in-process setups list this host's ports."""
    provider = _accounts_provider()
    perm_store, conv_store = _StubPermissionStore(), _StubConversationStore()
    _seed(perm_store, conv_store, grants={"alice@example.com": LEVEL_OWNER})
    app = _make_app(provider=provider, perm_store=perm_store, conv_store=conv_store)
    monkeypatch.setattr(
        "omnigent.server.routes.port_forward.list_loopback_listening_ports",
        lambda: [5173],
    )

    resp = _list_ports(
        app,
        "/v1/sessions/conv_alice/resources/ports",
        token=_user_token(provider, "alice@example.com"),
    )
    assert resp.status_code == 200
    assert resp.json() == {"ports": [5173]}
