"""Tests for the server's resource-addressed terminal-attach WS route.

The route at
``/v1/sessions/{session_id}/resources/terminals/{terminal_id}/attach``
proxies WS frames to the runner's matching endpoint when a runner
WS factory is configured (``set_runner_ws_factory``) and falls back
to running ``tmux attach`` against the server-side
:class:`TerminalRegistry` otherwise.

Two branches: proxy-to-runner-WS and local fallback. The local
fallback resolves the opaque terminal resource id back to a
``(terminal_name, session_key)`` pair via the registry and bridges
the PTY in-process.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from omnigent.entities import Conversation, SessionPermission
from omnigent.inner.terminal import TerminalInstance
from omnigent.runner.routing import RunnerRouter
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, WSFrame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry, WSChannelState
from omnigent.runtime import (
    _globals,
    set_runner_client,
    set_runner_router,
    set_runner_ws_factory,
)
from omnigent.server._runner_ws_tunnel import (
    TERMINAL_VIEWER_MAX_BACKLOG_BYTES,
    RunnerUnavailableWSError,
    _TunneledWSConn,
    make_tunnel_ws_factory,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    UnifiedAuthProvider,
    level_satisfies,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.terminal_attach import create_terminal_attach_router
from omnigent.terminals import TerminalRegistry
from omnigent.terminals.ws_common import WS_CLOSE_INTERNAL_ERROR, WS_CLOSE_WRONG_REPLICA
from omnigent.util.tunnel_limits import uvicorn_tunnel_kwargs
from tests._helpers.polling import poll_until_async
from tests._helpers.websocket import receive_json_before
from tests.budgets import budget
from tests.debug_log_helpers import capture_debug_rows
from tests.runner.helpers import make_test_terminal_instance


class _StubPermissionStore:
    """Minimal in-memory permission store for terminal attach auth tests."""

    def __init__(self) -> None:
        self._grants: dict[tuple[str, str], SessionPermission] = {}
        self._admins: set[str] = set()

    def get(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        return self._grants.get((user_id, conversation_id))

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins

    def add_grant(self, user_id: str, conversation_id: str, level: int) -> None:
        self._grants[(user_id, conversation_id)] = SessionPermission(
            user_id=user_id,
            conversation_id=conversation_id,
            level=level,
        )

    def check_access(self, user_id: str | None, conversation_id: str, required_level: int) -> bool:
        if user_id is None:
            return False
        grant = self.get(user_id, conversation_id)
        if grant is not None and level_satisfies(grant.level, required_level):
            return True
        public_grant = self.get(RESERVED_USER_PUBLIC, conversation_id)
        if public_grant is not None and level_satisfies(public_grant.level, required_level):
            return True
        return False

    def get_permission_level(self, user_id: str | None, conversation_id: str) -> int | None:
        if user_id is None:
            return None
        if self.is_admin(user_id):
            return LEVEL_OWNER
        grant = self.get(user_id, conversation_id)
        if grant is not None:
            return grant.level
        public_grant = self.get(RESERVED_USER_PUBLIC, conversation_id)
        if public_grant is not None:
            return public_grant.level
        return None


def _connected_attach_user_ids(rows: list[dict[str, Any]]) -> list[str | None]:
    """User ids on the terminal-attach connected rows, in emit order."""
    return [
        row["user_id"]
        for row in rows
        if row["event_name"] == "attach_terminal_by_resource_id"
        and row["attributes"].get("phase") == "connected"
    ]


class _StubConversationStore:
    """Minimal in-memory conversation store for terminal attach auth tests."""

    def __init__(self) -> None:
        self._conversations: dict[str, Conversation] = {}

    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        del label_keys  # Rows keep every label, as an unprojected read would.
        return self._conversations.get(conversation_id)

    def add(self, conversation_id: str, **fields: Any) -> None:
        self._conversations[conversation_id] = Conversation(
            id=conversation_id,
            created_at=0,
            updated_at=0,
            root_conversation_id=conversation_id,
            **fields,
        )


def _make_running_instance(name: str, session_key: str, tmp_path: Path) -> TerminalInstance:
    """
    Construct a :class:`TerminalInstance` with ``running=True``.

    The route only reads ``.running`` and the dict keys, so a stub
    instance is sufficient — no real tmux involvement.

    :param name: Terminal name, e.g. ``"bash"``.
    :param session_key: Session key, e.g. ``"s1"``.
    :param tmp_path: Pytest tmpdir for placeholder paths.
    :returns: A running :class:`TerminalInstance`.
    """
    return make_test_terminal_instance(name, session_key, tmp_path, running=True)


def _seed_registry(
    registry: TerminalRegistry,
    conversation_id: str,
    instances: list[TerminalInstance],
) -> None:
    """Insert *instances* into *registry* under *conversation_id*.

    Bypasses :meth:`TerminalRegistry.launch` (real tmux); mutates
    the private map directly because test infrastructure needs a
    deterministic state without exercising the launch path.

    :param registry: The registry to mutate.
    :param conversation_id: Owning conversation id.
    :param instances: Instances to register.
    """
    slot = registry._by_conversation.setdefault(conversation_id, {})
    for instance in instances:
        slot[(instance.name, instance.session_key)] = instance


@pytest.fixture
def server_registry(tmp_path: Path) -> Iterator[TerminalRegistry]:
    """
    Install a fresh :class:`TerminalRegistry` as the server's
    runtime singleton for the duration of the test.

    The route reads via :func:`omnigent.runtime.get_terminal_registry`,
    which dereferences the module-level singleton. Tests install
    their own registry and restore the prior value at teardown so
    they're isolated from each other and from any leftover state
    from earlier integration tests.

    :param tmp_path: Pytest tmpdir, unused here but kept so the
        fixture can yield a registry-typed value for downstream
        fixtures to seed.
    :yields: The installed :class:`TerminalRegistry`.
    """
    del tmp_path  # placeholder for shape consistency
    prior = _globals._terminal_registry
    registry = TerminalRegistry()
    _globals._terminal_registry = registry
    yield registry
    _globals._terminal_registry = prior


@pytest.fixture
def runner_client_reset() -> Iterator[None]:
    """
    Ensure runner globals are cleared at test start and restored at
    teardown.

    Without this, a prior test that called
    :func:`set_runner_client` or :func:`set_runner_ws_factory` would
    leak its client/factory into the fallback-path tests and silently
    change their behavior.
    """
    prior_client = _globals._runner_client
    prior_router = _globals._runner_router
    prior_factory = _globals._runner_ws_factory
    set_runner_client(None)
    set_runner_router(None)
    set_runner_ws_factory(None)
    yield
    set_runner_client(prior_client)
    set_runner_router(prior_router)
    set_runner_ws_factory(prior_factory)


@pytest.fixture
def app(server_registry: TerminalRegistry, runner_client_reset: None) -> FastAPI:
    """A minimal FastAPI app that mounts the terminal-attach router.

    Avoids ``create_app`` to keep the test focused on the route -
    we don't need stores, lifespan, or any other router for these
    assertions.

    :param server_registry: The runtime registry fixture.
    :param runner_client_reset: Runner-client reset fixture.
    :returns: A FastAPI app with the terminals router mounted under
        ``/v1``.
    """
    del server_registry, runner_client_reset
    app = FastAPI()
    app.include_router(create_terminal_attach_router(), prefix="/v1")
    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """httpx client routing through the test app via ASGI.

    :param app: The FastAPI app fixture.
    :yields: An async client targeted at the in-process app.
    """
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ── WS attach: proxy to runner WS ─────────────────────────


class _FakeRunnerWSConn:
    """
    Stand-in for a connected :mod:`websockets` client connection.

    Captures sends from the proxy side; lets the test script the
    runner's outgoing frames and the eventual close. Used in lieu of
    binding a real local server so the test stays in-process and
    deterministic.

    To avoid teardown races (the proxy tears down as soon as either
    direction finishes), recv waits for ``wait_close_after`` browser
    frames to land before raising ``ConnectionClosed``. The default
    of 0 preserves the existing close-immediately behaviour for
    tests that drive teardown from the runner side.
    """

    def __init__(
        self,
        *,
        outgoing: list[bytes | str] | None = None,
        close_code: int | None = None,
        close_reason: str = "",
        wait_close_after: int = 0,
    ) -> None:
        """
        :param outgoing: Frames the runner emits before closing.
        :param close_code: WS close code the runner sends; ``None``
            defaults to a clean 1000.
        :param close_reason: WS close reason string.
        :param wait_close_after: Number of browser-to-runner frames
            to wait for before allowing the close to fire. Prevents
            teardown races in tests that drive the browser side.
        """
        self.outgoing: list[bytes | str] = list(outgoing or [])
        self.received: list[bytes | str] = []
        self._close_code = close_code
        self._close_reason = close_reason
        self._wait_close_after = wait_close_after
        self._recv_progress = asyncio.Event()

    async def send(self, data: bytes | str) -> None:
        """Record an inbound frame; signal the close gate if reached.

        :param data: The frame the proxy is forwarding.
        """
        self.received.append(data)
        if len(self.received) >= self._wait_close_after:
            self._recv_progress.set()

    async def recv(self) -> bytes | str:
        """Pop the next outgoing frame or raise ``ConnectionClosed``.

        :returns: The next runner-side frame to send to the browser.
        :raises ConnectionClosedOK: When no outgoing frames remain
            (and any optional close gate has been reached).
        """
        # Drain queued outgoing frames first.
        if self.outgoing:
            return self.outgoing.pop(0)
        # Optionally wait for browser-side frames to land before
        # closing. Without this, a recv() that returns immediately
        # tears the proxy down before the browser-to-runner direction
        # has a chance to push frames through.
        if self._wait_close_after > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._recv_progress.wait(), timeout=5.0)
        from websockets.exceptions import ConnectionClosedOK
        from websockets.frames import Close

        close = Close(self._close_code or 1000, self._close_reason)
        raise ConnectionClosedOK(close, None, None)


class _FakeRunnerWSFactory:
    """
    Callable matching the ``set_runner_ws_factory`` shape.

    Records the path it was called with and returns an async context
    manager yielding a :class:`_FakeRunnerWSConn`.
    """

    def __init__(self, conn: _FakeRunnerWSConn) -> None:
        """
        :param conn: The fake connection to yield to the proxy.
        """
        self._conn = conn
        self.calls: list[str] = []

    def __call__(self, path: str):
        """Return a context manager yielding the stored fake conn.

        :param path: The runner-side path the proxy constructed.
        :returns: An async context manager.
        """
        self.calls.append(path)

        class _CM:
            def __init__(self_inner, conn: _FakeRunnerWSConn) -> None:
                self_inner._conn = conn

            async def __aenter__(self_inner) -> _FakeRunnerWSConn:
                return self_inner._conn

            async def __aexit__(self_inner, exc_type, exc, tb) -> None:
                return None

        return _CM(self._conn)


async def test_attach_terminal_rejects_unauthorized_user_before_runner_proxy() -> None:
    """A user without session access cannot attach to another user's terminal."""
    conv_store = _StubConversationStore()
    conv_store.add("conv_alice")
    perm_store = _StubPermissionStore()
    perm_store.add_grant("alice@example.com", "conv_alice", LEVEL_EDIT)
    app = FastAPI()
    app.include_router(
        create_terminal_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=perm_store,  # type: ignore[arg-type]
            conversation_store=conv_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with TestClient(app).websocket_connect(
            "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach",
            headers={"X-Forwarded-Email": "bob@example.com"},
        ):
            pass

    assert exc_info.value.code == 1008
    assert factory.calls == []


async def test_attach_terminal_rejects_missing_identity_before_runner_proxy() -> None:
    """Multi-user WebSocket attach requires an authenticated identity."""
    conv_store = _StubConversationStore()
    conv_store.add("conv_alice")
    perm_store = _StubPermissionStore()
    perm_store.add_grant("alice@example.com", "conv_alice", LEVEL_EDIT)
    app = FastAPI()
    app.include_router(
        create_terminal_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=perm_store,  # type: ignore[arg-type]
            conversation_store=conv_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with TestClient(app).websocket_connect(
            "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach",
        ):
            pass

    assert exc_info.value.code == 1008
    assert factory.calls == []


async def test_attach_terminal_allows_owner_for_interactive_proxy(
    debug_log_rows: list[dict[str, Any]],
) -> None:
    """The session owner may open an interactive (write) terminal attach."""
    conv_store = _StubConversationStore()
    conv_store.add("conv_alice")
    perm_store = _StubPermissionStore()
    perm_store.add_grant("alice@example.com", "conv_alice", LEVEL_OWNER)
    app = FastAPI()
    app.include_router(
        create_terminal_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=perm_store,  # type: ignore[arg-type]
            conversation_store=conv_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    conn = _FakeRunnerWSConn(wait_close_after=1)
    factory = _FakeRunnerWSFactory(conn)
    set_runner_ws_factory(factory)

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach",
        headers={"X-Forwarded-Email": "alice@example.com"},
    ) as ws:
        ws.send_bytes(b"whoami\n")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert factory.calls == [
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach?read_only=false"
    ]
    assert b"whoami\n" in conn.received
    assert _connected_attach_user_ids(debug_log_rows) == ["alice@example.com"]


class _CountingConversationStore(_StubConversationStore):
    """Counts session reads and keeps label writes, for the attach's provenance check."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[str] = []

    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        self.reads.append(conversation_id)
        return super().get_conversation(conversation_id, label_keys=label_keys)

    def set_labels(self, conversation_id: str, labels: dict[str, str]) -> None:
        conversation = self._conversations[conversation_id]
        conversation.labels = {**conversation.labels, **labels}


def _interactive_attach(conv_store: Any, perm_store: Any, user: str) -> None:
    app = FastAPI()
    app.include_router(
        create_terminal_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=perm_store,
            conversation_store=conv_store,
        ),
        prefix="/v1",
    )
    set_runner_ws_factory(_FakeRunnerWSFactory(_FakeRunnerWSConn(wait_close_after=1)))
    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach",
        headers={"X-Forwarded-Email": user},
    ) as ws:
        ws.send_bytes(b"whoami\n")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()


@pytest.mark.parametrize("tracked", [True, False])
async def test_an_interactive_attach_reads_its_session_once(tracked: bool) -> None:
    """The provenance check reuses the row the access check read."""
    from omnigent.chrome_browser_desktop_binding import PROVENANCE_TRACKED_LABEL_KEY

    conv_store = _CountingConversationStore()
    conv_store.add("conv_alice", labels={PROVENANCE_TRACKED_LABEL_KEY: "1"} if tracked else {})
    perm_store = _StubPermissionStore()
    perm_store.add_grant("alice@example.com", "conv_alice", LEVEL_OWNER)

    _interactive_attach(conv_store, perm_store, "alice@example.com")

    assert conv_store.reads == ["conv_alice"]


async def test_an_ownership_change_after_an_attach_is_authorized_still_marks_it() -> None:
    """The reused row carries no ownership: the provenance check reads the grant itself."""
    from omnigent.chrome_browser_desktop_binding import (
        FOREIGN_INPUT_LABEL_KEY,
        PROVENANCE_TRACKED_LABEL_KEY,
    )
    from omnigent.server.routes import terminal_attach

    conv_store = _CountingConversationStore()
    conv_store.add("conv_alice", labels={PROVENANCE_TRACKED_LABEL_KEY: "1"})
    perm_store = _StubPermissionStore()
    perm_store.add_grant("alice@example.com", "conv_alice", LEVEL_OWNER)
    require_access = terminal_attach.require_access

    async def then_moved(*args: Any, **kwargs: Any) -> Any:
        authorized = await require_access(*args, **kwargs)
        # The session changes hands between the access check and the provenance check.
        perm_store.add_grant("alice@example.com", "conv_alice", LEVEL_EDIT)
        return authorized

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(terminal_attach, "require_access", then_moved)
        _interactive_attach(conv_store, perm_store, "alice@example.com")

    conversation = conv_store.get_conversation("conv_alice")
    assert conversation is not None
    assert conversation.labels.get(FOREIGN_INPUT_LABEL_KEY) == "1"


async def test_attach_terminal_attributes_logs_with_permissions_disabled(
    debug_log_rows: list[dict[str, Any]], runner_client_reset: None
) -> None:
    """With no permission store, the attach still attributes its rows to the caller."""
    app = FastAPI()
    app.include_router(
        create_terminal_attach_router(auth_provider=UnifiedAuthProvider(source="header")),
        prefix="/v1",
    )
    set_runner_ws_factory(_FakeRunnerWSFactory(_FakeRunnerWSConn(wait_close_after=1)))

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach",
        headers={"X-Forwarded-Email": "alice@example.com"},
    ) as ws:
        ws.send_bytes(b"ls\n")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert _connected_attach_user_ids(debug_log_rows) == ["alice@example.com"]


async def test_attach_terminal_edit_grant_denied_write_allowed_read_only() -> None:
    """A non-owner edit collaborator cannot type but may observe.

    A terminal is a single shared PTY whose keystrokes carry no
    per-user identity, so input is acted on (and, for the agent's TUI,
    persisted into history) as the owner. Holding *edit* on someone
    else's session is therefore not enough to drive their terminal: an
    interactive attach by Bob (edit on Alice's session) is refused
    before the runner proxy is dialed, while a read-only attach is
    allowed so Bob can still watch.
    """
    conv_store = _StubConversationStore()
    conv_store.add("conv_alice")
    perm_store = _StubPermissionStore()
    perm_store.add_grant("alice@example.com", "conv_alice", LEVEL_OWNER)
    perm_store.add_grant("bob@example.com", "conv_alice", LEVEL_EDIT)
    app = FastAPI()
    app.include_router(
        create_terminal_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=perm_store,  # type: ignore[arg-type]
            conversation_store=conv_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )

    interactive_factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(interactive_factory)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with TestClient(app).websocket_connect(
            "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach",
            headers={"X-Forwarded-Email": "bob@example.com"},
        ):
            pass
    assert exc_info.value.code == 1008
    assert interactive_factory.calls == []

    readonly_conn = _FakeRunnerWSConn(outgoing=[b"output"])
    readonly_factory = _FakeRunnerWSFactory(readonly_conn)
    set_runner_ws_factory(readonly_factory)
    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach?read_only=true",
        headers={"X-Forwarded-Email": "bob@example.com"},
    ) as ws:
        assert ws.receive_bytes() == b"output"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()
    assert readonly_factory.calls == [
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach?read_only=true"
    ]


async def test_attach_terminal_read_grant_only_allows_read_only_proxy() -> None:
    """Read-level users may observe read-only terminals but cannot type."""
    conv_store = _StubConversationStore()
    conv_store.add("conv_alice")
    perm_store = _StubPermissionStore()
    perm_store.add_grant("viewer@example.com", "conv_alice", LEVEL_READ)
    app = FastAPI()
    app.include_router(
        create_terminal_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=perm_store,  # type: ignore[arg-type]
            conversation_store=conv_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )

    readonly_conn = _FakeRunnerWSConn(outgoing=[b"output"])
    readonly_factory = _FakeRunnerWSFactory(readonly_conn)
    set_runner_ws_factory(readonly_factory)
    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach?read_only=true",
        headers={"X-Forwarded-Email": "viewer@example.com"},
    ) as ws:
        assert ws.receive_bytes() == b"output"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert readonly_factory.calls == [
        "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach?read_only=true"
    ]

    interactive_factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(interactive_factory)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with TestClient(app).websocket_connect(
            "/v1/sessions/conv_alice/resources/terminals/terminal_bash_s1/attach",
            headers={"X-Forwarded-Email": "viewer@example.com"},
        ):
            pass

    assert exc_info.value.code == 1008
    assert interactive_factory.calls == []


@pytest.mark.parametrize(
    ("runner_id", "host_live_elsewhere", "expected_code", "runtime_failure"),
    [
        ("runner_reconnecting", True, WS_CLOSE_WRONG_REPLICA, None),
        ("runner_reconnecting", False, 1013, None),
        (None, False, WS_CLOSE_INTERNAL_ERROR, None),
        ("old_runner", False, WS_CLOSE_INTERNAL_ERROR, "capability"),
        ("old_runner", False, WS_CLOSE_INTERNAL_ERROR, "bundle"),
    ],
    ids=[
        "wrong_replica",
        "runner_tunnel_not_connected",
        "no_runner_pinned",
        "capability",
        "bundle",
    ],
)
async def test_attach_terminal_tunnel_factory_failure_close_code(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    runner_id: str | None,
    host_live_elsewhere: bool,
    expected_code: int,
    runtime_failure: str | None,
) -> None:
    """
    A tunnel-factory failure closes with a code matching its cause: 4400
    re-dials without the slice key when the host lives on another replica,
    1013 re-dials with backoff while the pinned runner reconnects, and any
    other failure, such as an unpinned session, keeps the internal error.

    :param app: The FastAPI app fixture.
    :param runner_id: The session's pinned runner, or ``None`` when unpinned.
    :param host_live_elsewhere: Whether the session's host is live on
        another replica.
    :param expected_code: The close code the browser must receive.
    """

    class _HostLiveness:
        def is_online(self, host_id: str) -> bool:
            return host_live_elsewhere

    conversations = _StubConversationStore()
    conversations.add("conv_ws", runner_id=runner_id, host_id="host_ws")
    tunnels = TunnelRegistry()
    router = RunnerRouter(
        registry=tunnels,
        conversation_store=conversations,
        host_registry=HostRegistry(),
        host_store=_HostLiveness(),
    )
    if runtime_failure:
        from unittest.mock import Mock

        from omnigent.errors import ErrorCode, OmnigentError
        from omnigent.server.runtime_compatibility import RuntimeSupportError

        failure = (
            RuntimeSupportError("Cannot load /example/agent.yaml", code=ErrorCode.CONFLICT)
            if runtime_failure == "bundle"
            else OmnigentError("TCP egress support", code=ErrorCode.RUNNER_CAPABILITY_MISMATCH)
        )
        monkeypatch.setattr(
            router,
            "client_for_existing_conversation",
            Mock(side_effect=failure),
        )
    set_runner_ws_factory(make_tunnel_ws_factory(router, tunnels))

    with (
        TestClient(app).websocket_connect(
            "/v1/sessions/conv_ws/resources/terminals/terminal_pi_main/attach"
        ) as ws,
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        ws.receive_bytes()

    assert exc_info.value.code == expected_code
    if runtime_failure:
        assert failure.code in exc_info.value.reason
        assert "upgrade host/runner" in exc_info.value.reason
        assert "/example/agent.yaml" not in exc_info.value.reason


async def test_attach_terminal_await_launch_waits_for_waking_runner(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``await_launch`` attach waits out a runner the shell create is waking.

    Without the flag the same miss closes 1013 at once and the browser re-dials
    on its backoff; with it, the relay retries until the runner's tunnel is up.
    """
    monkeypatch.setattr("omnigent.server.routes.terminal_attach._RUNNER_WS_RETRY_S", 0.01)
    pty_bytes = b"$ "
    connected = _FakeRunnerWSFactory(_FakeRunnerWSConn(outgoing=[pty_bytes]))
    attempts: list[str] = []

    def waking_factory(runner_path: str) -> object:
        attempts.append(runner_path)
        if len(attempts) < 3:
            raise RunnerUnavailableWSError("runner is offline")
        return connected(runner_path)

    set_runner_ws_factory(waking_factory)

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_ws/resources/terminals/terminal_zsh_u-ab12cd/attach?await_launch=true"
    ) as ws:
        assert ws.receive_bytes() == pty_bytes

    assert len(attempts) == 3


async def test_attach_terminal_await_launch_gives_up_on_a_runner_that_never_connects(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the launch wait, an unavailable runner still closes 1013 for a re-dial."""
    monkeypatch.setattr("omnigent.server.routes.terminal_attach._RUNNER_WS_RETRY_S", 0.01)
    monkeypatch.setattr("omnigent.entities.session_resources.TERMINAL_LAUNCH_ATTACH_WAIT_S", 0.1)
    attempts: list[str] = []

    def offline_factory(runner_path: str) -> object:
        attempts.append(runner_path)
        raise RunnerUnavailableWSError("runner is offline")

    set_runner_ws_factory(offline_factory)

    with (
        TestClient(app).websocket_connect(
            "/v1/sessions/conv_ws/resources/terminals/terminal_zsh_u-ab12cd/attach?await_launch=true"
        ) as ws,
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        ws.receive_bytes()

    assert exc_info.value.code == 1013
    assert len(attempts) > 1


async def test_attach_terminal_proxies_to_runner_ws_factory(app: FastAPI) -> None:
    """
    When a runner WS factory is set, the server proxies frames
    instead of running tmux locally.

    The proxy must forward the resource-addressed path (with the
    same ``terminal_id`` segment) to the runner and ferry binary
    frames from the runner back to the browser unmodified.

    :param app: The FastAPI app fixture.
    """
    control = '{"type": "tmux-replies", "replies": []}'
    pty_bytes = b"\x1b[31mhello\x1b[0m"
    more_bytes = b" world"
    conn = _FakeRunnerWSConn(outgoing=[control, pty_bytes, more_bytes])
    factory = _FakeRunnerWSFactory(conn)
    set_runner_ws_factory(factory)

    with (
        capture_debug_rows("server") as rows,
        TestClient(app).websocket_connect(
            "/v1/sessions/conv_ws/resources/terminals/terminal_bash_s1/attach?read_only=true"
        ) as ws,
    ):
        # Control JSON leads, then two output frames, then a clean close.
        assert ws.receive_text() == control
        assert ws.receive_bytes() == pty_bytes
        assert ws.receive_bytes() == more_bytes
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert factory.calls == [
        "/v1/sessions/conv_ws/resources/terminals/terminal_bash_s1/attach?read_only=true"
    ]
    # One timing row per attach, for terminal output rather than the control frame.
    (first_output,) = [row for row in rows if row["event_name"] == "terminal_attach_first_output"]
    assert first_output["session_id"] == "conv_ws"
    assert int(cast(dict[str, str], first_output["attributes"])["first_output_ms"]) >= 0


async def test_attach_terminal_control_only_attach_logs_no_first_output(app: FastAPI) -> None:
    """An attach that relays only control JSON reports no first-output timing."""
    control = '{"type": "tmux-replies", "replies": []}'
    set_runner_ws_factory(_FakeRunnerWSFactory(_FakeRunnerWSConn(outgoing=[control])))

    with (
        capture_debug_rows("server") as rows,
        TestClient(app).websocket_connect(
            "/v1/sessions/conv_ws/resources/terminals/terminal_bash_s1/attach"
        ) as ws,
    ):
        assert ws.receive_text() == control
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert [row for row in rows if row["event_name"] == "terminal_attach_first_output"] == []


async def test_attach_terminal_proxy_forwards_await_launch(app: FastAPI) -> None:
    """``?await_launch=true`` reaches the runner so it waits for the launch."""
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn())
    set_runner_ws_factory(factory)

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_ws/resources/terminals/terminal_zsh_u-ab12cd/attach?await_launch=true"
    ) as ws:
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert factory.calls == [
        "/v1/sessions/conv_ws/resources/terminals/terminal_zsh_u-ab12cd/attach"
        "?read_only=false&await_launch=true"
    ]


async def test_attach_terminal_proxy_forwards_browser_bytes_to_runner(
    app: FastAPI,
) -> None:
    """
    Binary frames the browser sends must reach the runner verbatim.

    Forwarding bytes is what makes keystrokes work; if the proxy
    accidentally text-encodes or buffers binary frames, xterm.js's
    ``onData`` stops functioning. This pins the byte-for-byte
    pass-through.

    :param app: The FastAPI app fixture.
    """
    # No outgoing frames from the runner; we send one frame from
    # the browser, then let the connection close once it arrives.
    conn = _FakeRunnerWSConn(wait_close_after=1)
    factory = _FakeRunnerWSFactory(conn)
    set_runner_ws_factory(factory)

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_ws/resources/terminals/terminal_bash_s1/attach"
    ) as ws:
        ws.send_bytes(b"ls\n")
        # Trigger the close path so the test exits.
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    # The runner-side fake should have observed exactly the bytes
    # the browser sent. If text is observed, the proxy is corrupting
    # the binary direction.
    assert b"ls\n" in conn.received, (
        f"Expected runner to receive b'ls\\n', got {conn.received!r}. "
        f"If text appears, the binary-direction translation is wrong."
    )


# ── WS attach: local fallback when no ws factory ─────────


async def test_attach_terminal_local_fallback_missing_closes_4404(
    app: FastAPI,
) -> None:
    """
    Without a runner WS factory, the route falls back to the local
    registry. A missing terminal id closes with 4404.

    :param app: The FastAPI app fixture.
    """
    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_local/resources/terminals/terminal_bash_nope/attach"
    ) as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_bytes()

    assert exc_info.value.code == 4404


async def test_attach_terminal_local_fallback_uses_control_mode(
    app: FastAPI,
    server_registry: TerminalRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local fallback always attaches through tmux control mode."""
    _seed_registry(
        server_registry,
        "conv_local_attach",
        [_make_running_instance("bash", "s1", tmp_path)],
    )
    calls: list[tuple[str, str, bool]] = []

    async def fake_control(
        websocket: object,
        *,
        socket_path: str,
        tmux_target: str,
        read_only: bool,
    ) -> None:
        del websocket
        calls.append((socket_path, tmux_target, read_only))

    monkeypatch.setattr(
        "omnigent.server.routes.terminal_attach.bridge_tmux_control_to_websocket",
        fake_control,
    )

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_local_attach/resources/terminals/terminal_bash_s1/attach"
        "?read_only=true&transport=pty"
    ):
        pass

    assert calls == [(str(tmp_path / "bash-s1.sock"), "main", True)]


async def test_attach_terminal_local_fallback_await_launch_waits_for_registration(
    app: FastAPI,
    server_registry: TerminalRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-process path also waits for an in-flight launch to register."""
    calls: list[str] = []

    async def fake_control(websocket: WebSocket, *, socket_path: str, **_: object) -> None:
        calls.append(socket_path)
        await websocket.close()

    monkeypatch.setattr(
        "omnigent.server.routes.terminal_attach.bridge_tmux_control_to_websocket",
        fake_control,
    )
    from omnigent.entities import session_resources

    real_lookup = session_resources.resolve_terminal_entry_by_resource_id
    lookups: list[str] = []

    def lookup(session_id: str, terminal_id: str, terminal_registry: object) -> object:
        # The route's own lookup misses and registers the terminal, as a
        # launch finishing just after the attach arrived would.
        lookups.append(terminal_id)
        if len(lookups) == 1:
            _seed_registry(
                server_registry, "conv_local_wait", [_make_running_instance("zsh", "u1", tmp_path)]
            )
            return None
        return real_lookup(session_id, terminal_id, terminal_registry)  # type: ignore[arg-type]

    monkeypatch.setattr(session_resources, "resolve_terminal_entry_by_resource_id", lookup)

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_local_wait/resources/terminals/terminal_zsh_u1/attach?await_launch=true"
    ) as ws:
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert calls == [str(tmp_path / "zsh-u1.sock")]
    assert len(lookups) == 2


@contextlib.contextmanager
def _served_on_loopback(app: FastAPI, **config: Any) -> Iterator[int]:
    """Serve *app* through real uvicorn on a free loopback port; yield the port.

    :param config: Extra ``uvicorn.Config`` settings, e.g. ``uvicorn_tunnel_kwargs()``.
    """
    import threading
    import time

    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="warning", lifespan="off", **config
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + budget(15.0)
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    try:
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.parametrize(
    ("runner_code", "browser_code"),
    [(1006, 1011), (1005, 1011), (4404, 4404)],
)
async def test_a_runner_close_ends_the_live_attach_with_a_code_it_can_send(
    app: FastAPI, runner_code: int, browser_code: int
) -> None:
    """A runner close ends the live attach with a close frame a client can receive."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    conn = _FakeRunnerWSConn(
        close_code=runner_code, close_reason="tunnel aborted", wait_close_after=1
    )
    set_runner_ws_factory(_FakeRunnerWSFactory(conn))

    with _served_on_loopback(app) as port:
        url = f"ws://127.0.0.1:{port}/v1/sessions/conv_ws/resources/terminals/terminal_bash_s1/attach"
        async with connect(url) as ws:
            await ws.send(b"whoami\n")
            with pytest.raises(ConnectionClosed) as closed:
                await asyncio.wait_for(ws.recv(), timeout=budget(5.0))

    assert closed.value.rcvd is not None, "the attach ended without a close frame"
    assert closed.value.rcvd.code == browser_code


def test_a_runner_send_failure_closes_the_live_attach(app: FastAPI) -> None:
    """A send failure closes the client even while the runner's receive side waits."""
    from websockets.exceptions import ConnectionClosed

    class _SendClosedRunnerWSConn(_FakeRunnerWSConn):
        async def send(self, data: str | bytes) -> None:
            raise ConnectionClosed(rcvd=None, sent=None)

        async def recv(self) -> str | bytes:
            return await asyncio.Future()

    set_runner_ws_factory(_FakeRunnerWSFactory(_SendClosedRunnerWSConn()))

    with TestClient(app).websocket_connect(
        "/v1/sessions/conv_ws/resources/terminals/terminal_bash_s1/attach"
    ) as ws:
        ws.send_bytes(b"whoami\n")
        with pytest.raises(WebSocketDisconnect) as closed:
            receive_json_before(ws, time.monotonic() + budget(5.0))

    assert closed.value.code == 1011


class _SilentRunnerWS:
    """The runner side of a registered tunnel session, with nothing to say."""

    async def send_text(self, data: str) -> None:
        pass

    async def receive_text(self) -> str:
        return await asyncio.Future()


class _TunnelRunner:
    """A runner whose terminal attach runs on a real bounded tunnel channel.

    Calling the instance opens the same :class:`_TunneledWSConn` the server opens for a
    terminal attach, bounded to the server's per-viewer limit. :meth:`pour` routes the
    runner's pane output into that channel as the tunnel reader does.
    """

    def __init__(self) -> None:
        self.registry = TunnelRegistry()
        self.session = self.registry.register(
            "r1",
            _SilentRunnerWS(),
            HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[]),
        )
        self._conns: list[_TunneledWSConn] = []

    def __call__(self, runner_path: str) -> _TunneledWSConn:
        conn = _TunneledWSConn(
            registry=self.registry,
            session=self.session,
            runner_path=runner_path,
            max_buffered_bytes=TERMINAL_VIEWER_MAX_BACKLOG_BYTES,
        )
        self._conns.append(conn)
        return conn

    async def wait_for_attach(self) -> None:
        """Return once the viewer's channel is open on the runner."""
        deadline = time.monotonic() + budget(10.0)
        while not self._conns or self._conns[-1]._state is None:
            assert time.monotonic() < deadline, "the terminal attach never reached the runner"
            await asyncio.sleep(0.01)

    @property
    def channel(self) -> WSChannelState:
        state = self._conns[-1]._state
        assert state is not None
        return state

    def pour(self, total_bytes: int, frame_bytes: int = 64 * 1024) -> None:
        """Route *total_bytes* of incompressible pane output into the open channel.

        Incompressible, so the viewer's socket can't absorb it the way it absorbs
        repetitive output: the backlog builds on the server.
        """
        conn = self._conns[-1]
        frame = WSFrame(
            ch_id=conn._ch_id,
            data=base64.b64encode(os.urandom(frame_bytes)).decode(),
            encoding="base64",
        )
        for _ in range(total_bytes // frame_bytes):
            self.registry.route_ws_inbound("r1", frame, session=self.session)


_FALL_BEHIND_BYTES = 48 * 1024 * 1024  # Past the bound plus what the kernel buffers hold.
_TERMINAL_URL_PATH = "/v1/sessions/conv_ws/resources/terminals/terminal_bash_s1/attach"


async def test_a_frozen_viewer_that_fell_behind_is_reset_not_closed_behind_its_backlog(
    app: FastAPI,
) -> None:
    """The relay resets a frozen viewer at once, discarding output already buffered for it.

    A close frame would queue behind everything the kernel and the deflate stream
    still hold for the viewer, so a viewer coming back would replay all of it first.
    """
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    runner = _TunnelRunner()
    set_runner_ws_factory(runner)

    with _served_on_loopback(app, **uvicorn_tunnel_kwargs()) as port:
        url = f"ws://127.0.0.1:{port}{_TERMINAL_URL_PATH}"
        async with connect(url, max_size=None, max_queue=1) as ws:
            await runner.wait_for_attach()
            # The relay is sending: one frame reaches the viewer before it freezes.
            runner.pour(64 * 1024)
            await asyncio.wait_for(ws.recv(), timeout=budget(10.0))
            # Then the viewer takes nothing while the pane floods, as a frozen tab does.
            runner.pour(_FALL_BEHIND_BYTES)
            await poll_until_async(runner.channel.overflowed.is_set, timeout_s=budget(10.0))
            # Resume without typing anything: only reading, as a woken laptop's tab does.
            resumed = time.monotonic()
            with pytest.raises(ConnectionClosed) as closed:
                while True:
                    await asyncio.wait_for(ws.recv(), timeout=budget(10.0))
            ended_after = time.monotonic() - resumed

    # A reset: no close frame, so the client reports 1006 and re-dials at once.
    assert closed.value.rcvd is None, f"got a close frame {closed.value.rcvd} behind the backlog"
    # And a TCP reset, not a FIN after the server's kernel flushed what it still held: the
    # viewer gets only what had already reached its own socket, not the server's backlog.
    assert isinstance(closed.value.__cause__, ConnectionResetError), (
        f"the connection ended with {closed.value.__cause__!r}, not a reset"
    )
    assert ended_after < budget(2.0), (
        f"the reset reached the viewer only after {ended_after:.1f} s"
    )


async def test_without_the_reset_hook_a_viewer_that_fell_behind_gets_a_1013_close(
    app: FastAPI,
) -> None:
    """A server without the reset hook ends the attach with 1013, which clients re-dial on."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    runner = _TunnelRunner()
    set_runner_ws_factory(runner)

    # Uvicorn's default protocol: no reset hook is offered.
    with _served_on_loopback(app) as port:
        url = f"ws://127.0.0.1:{port}{_TERMINAL_URL_PATH}"
        async with connect(url, max_size=None, max_queue=1) as ws:
            await runner.wait_for_attach()
            # The relay is sending: one frame reaches the viewer before it freezes.
            runner.pour(64 * 1024)
            await asyncio.wait_for(ws.recv(), timeout=budget(10.0))
            runner.pour(_FALL_BEHIND_BYTES)
            await poll_until_async(runner.channel.overflowed.is_set, timeout_s=budget(10.0))
            # The viewer reads on: the buffered output drains, then the 1013 close arrives.
            with pytest.raises(ConnectionClosed) as closed:
                while True:
                    await asyncio.wait_for(ws.recv(), timeout=budget(10.0))

    assert closed.value.rcvd is not None
    assert closed.value.rcvd.code == 1013
