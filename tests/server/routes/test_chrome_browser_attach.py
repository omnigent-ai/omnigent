"""Tests for the server's Chrome browser attach relay route."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.planes.routes import iter_effective_routes
from omnigent.runner.chrome_browser import WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED
from omnigent.runtime import _globals, set_runner_ws_factory
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server._runner_ws_tunnel import (
    RunnerUnavailableWSError,
    WrongReplicaWSError,
    make_tunnel_ws_factory,
)
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes.chrome_browser_attach import (
    WS_CLOSE_CHROME_BROWSER_OWNER_ONLY,
    WS_CLOSE_CHROME_BROWSER_RUNNER_OFFLINE,
    create_chrome_browser_attach_router,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.terminals.ws_common import WS_CLOSE_WRONG_REPLICA
from tests.server.routes.test_terminal_attach import (
    _FakeRunnerWSConn,
    _FakeRunnerWSFactory,
    _StubConversationStore,
    _StubPermissionStore,
)

_ATTACH_PATH = "/v1/sessions/conv_alice/resources/chrome_browser/attach"
_OWNER = {"X-Forwarded-Email": "owner@example.com"}
_READER = {"X-Forwarded-Email": "reader@example.com"}
_STRANGER = {"X-Forwarded-Email": "stranger@example.com"}
_ADMIN = {"X-Forwarded-Email": "admin@example.com"}


@pytest.fixture(autouse=True)
def restore_runner_ws_factory() -> Iterator[None]:
    prior_factory = _globals._runner_ws_factory
    yield
    set_runner_ws_factory(prior_factory)


def _app_with_permissions() -> FastAPI:
    conversation_store = _StubConversationStore()
    conversation_store.add("conv_alice")
    permission_store = _StubPermissionStore()
    permission_store.add_grant("owner@example.com", "conv_alice", LEVEL_OWNER)
    permission_store.add_grant("reader@example.com", "conv_alice", LEVEL_READ)
    # An administrator holding no grant on the session.
    permission_store._admins.add("admin@example.com")
    app = FastAPI()
    app.include_router(
        create_chrome_browser_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permission_store,  # type: ignore[arg-type]
            conversation_store=conversation_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    return app


@pytest.mark.parametrize(("query", "runner_query"), [("", "false"), ("?read_only=true", "true")])
def test_owner_attach_relays_frames_both_ways(query: str, runner_query: str) -> None:
    conn = _FakeRunnerWSConn(outgoing=[b"frame", '{"type":"ready"}'], wait_close_after=1)
    factory = _FakeRunnerWSFactory(conn)
    set_runner_ws_factory(factory)

    with TestClient(_app_with_permissions()).websocket_connect(
        f"{_ATTACH_PATH}{query}", headers=_OWNER
    ) as ws:
        assert ws.receive_bytes() == b"frame"
        assert ws.receive_text() == '{"type":"ready"}'
        ws.send_text('{"type":"reload"}')
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    # The server relays; the runner is what drops a read-only viewer's input.
    assert factory.calls == [f"{_ATTACH_PATH}?read_only={runner_query}"]
    assert conn.received == ['{"type":"reload"}']


@pytest.mark.parametrize("headers", [_READER, _ADMIN])
@pytest.mark.parametrize("query", ["", "?read_only=true"])
def test_a_non_owner_is_told_the_browser_is_owner_only(
    query: str, headers: dict[str, str]
) -> None:
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn(outgoing=[b"frame"]))
    set_runner_ws_factory(factory)

    with TestClient(_app_with_permissions()).websocket_connect(
        f"{_ATTACH_PATH}{query}", headers=headers
    ) as ws:
        with pytest.raises(WebSocketDisconnect) as refused:
            ws.receive_bytes()

    assert refused.value.code == WS_CLOSE_CHROME_BROWSER_OWNER_ONLY
    assert refused.value.reason == "only the session owner can see this browser"
    assert factory.calls == []


@pytest.mark.parametrize("headers", [_STRANGER, {}])
def test_no_access_or_no_sign_in_keeps_the_policy_refusal(headers: dict[str, str]) -> None:
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn(outgoing=[b"frame"]))
    set_runner_ws_factory(factory)

    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(_app_with_permissions()).websocket_connect(_ATTACH_PATH, headers=headers):
            pass

    assert refused.value.code == 1008
    assert factory.calls == []


def test_a_runner_on_another_replica_closes_with_the_wrong_replica_code() -> None:
    def wrong_replica_factory(path: str) -> None:
        raise WrongReplicaWSError("host on another replica")

    set_runner_ws_factory(wrong_replica_factory)

    with TestClient(_app_with_permissions()).websocket_connect(_ATTACH_PATH, headers=_OWNER) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_bytes()

    # The pane redials once without the routing key on this code.
    assert closed.value.code == WS_CLOSE_WRONG_REPLICA


@pytest.mark.parametrize("enabled", [False, True])
def test_the_route_is_mounted_only_with_the_feature_on(
    runtime_init: None, db_uri: str, tmp_path: Path, enabled: bool
) -> None:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=FeatureFlags(
            enabled_features=frozenset({Feature.CHROME_BROWSER}) if enabled else frozenset()
        ),
    )

    paths = {route.path for route in iter_effective_routes(app.routes)}
    assert ("/v1/sessions/{session_id}/resources/chrome_browser/attach" in paths) is enabled


def test_an_offline_runner_closes_with_its_own_code() -> None:
    def offline_factory(path: str) -> None:
        raise RunnerUnavailableWSError("runner is offline")

    set_runner_ws_factory(offline_factory)

    with TestClient(_app_with_permissions()).websocket_connect(_ATTACH_PATH, headers=_OWNER) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_bytes()

    assert closed.value.code == WS_CLOSE_CHROME_BROWSER_RUNNER_OFFLINE
    assert closed.value.reason == "session runner is not connected"


def test_runner_close_code_reaches_the_viewer() -> None:
    conn = _FakeRunnerWSConn(
        close_code=WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED, close_reason="not configured"
    )
    set_runner_ws_factory(_FakeRunnerWSFactory(conn))

    with TestClient(_app_with_permissions()).websocket_connect(_ATTACH_PATH, headers=_OWNER) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_bytes()

    assert closed.value.code == WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED
    assert closed.value.reason == "not configured"


def test_tunnel_factory_accepts_the_chrome_browser_path() -> None:
    class _NoRunnerRouter:
        def client_for_existing_conversation(self, conversation_id: str) -> None:
            self.conversation_id = conversation_id

    router = _NoRunnerRouter()
    factory = make_tunnel_ws_factory(router, registry=None)  # type: ignore[arg-type]

    # Reaching the router proves the path was recognized and its session id parsed.
    with pytest.raises(RuntimeError, match="no runner pinned"):
        factory(f"{_ATTACH_PATH}?read_only=false")
    assert router.conversation_id == "conv_alice"
