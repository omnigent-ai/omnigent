"""The Smart Routing CLI's host lookups against the real hosts routes.

``known_host_id`` and ``_gateway_inference_for_host`` decide whether a routed
session binds to this machine and whether the gateway gate fires. These tests
drive them against the server's own ``create_hosts_router`` (not a mock of one
endpoint), so they pin what a caller sees no matter which hosts route the CLI
reads: its own host resolves with the gateway map it reported, and another
user's host, a missing or deleted host, an unauthenticated read and an
unreachable server all degrade to ``None`` without raising.
"""

from __future__ import annotations

import types
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from omnigent import smart_routing_cli
from omnigent.errors import OmnigentError
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.smart_routing_cli import _gateway_inference_for_host, known_host_id
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests._helpers.live_server import find_free_port

_BASE = "http://hosts.test"
_ALICE = "alice@test.com"
_BOB = "bob@test.com"


class _HeaderAuth:
    """Auth provider whose user is the ``x-test-user`` header (absent → 401)."""

    def get_user_id(self, request: object) -> str | None:
        return getattr(request, "headers", {}).get("x-test-user")


class _Server:
    """A multi-user hosts API plus the stores a test seeds it through."""

    def __init__(self, db_uri: str) -> None:
        self.registry = HostRegistry()
        self.hosts = HostStore(db_uri)
        self.app = FastAPI()
        self.app.include_router(
            create_hosts_router(
                self.registry,
                self.hosts,
                SqlAlchemyConversationStore(db_uri),
                auth_provider=_HeaderAuth(),
            ),
            prefix="/v1",
        )

        @self.app.exception_handler(OmnigentError)
        async def _as_json(request: Request, exc: OmnigentError) -> JSONResponse:
            # What the real server does with an application error, e.g. the
            # 401 for a read without a user.
            return JSONResponse(
                status_code=exc.http_status,
                content={"error": {"code": exc.code, "message": exc.message}},
            )

    def add_host(self, owner: str, gateway: dict[str, bool] | None = None) -> str:
        host_id = uuid.uuid4().hex
        self.hosts.upsert_on_connect(host_id, f"laptop-{host_id[:6]}", owner)
        if gateway is not None:
            self.registry.record_gateway_inference(host_id, gateway)
        return host_id


@pytest.fixture
def server(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    """Route the CLI's preflight client to the real hosts app, as *alice*.

    Only the transport is swapped: the CLI still builds its own client with its
    own base URL and headers, and every request goes through the real routes.
    """
    srv = _Server(db_uri)
    seen_headers: list[dict[str, str]] = []

    def client(*, base_url: str, headers: dict[str, str], timeout: Any) -> TestClient:
        seen_headers.append(dict(headers))
        return TestClient(srv.app, base_url=base_url, headers=headers)

    shim = types.SimpleNamespace(
        Client=client,
        HTTPError=httpx.HTTPError,
        Response=httpx.Response,
        Timeout=httpx.Timeout,
    )
    monkeypatch.setattr(smart_routing_cli, "httpx", shim)
    monkeypatch.setattr(
        smart_routing_cli, "_headers", lambda base_url, *, host_id: {"x-test-user": _ALICE}
    )
    yield srv


def test_own_host_resolves_with_the_gateway_map_it_reported(server: _Server) -> None:
    """Alice's machine binds, and the gate reads exactly what the host reported."""
    server.add_host(_ALICE)  # another of her hosts, so a scan has to match the id
    host_id = server.add_host(_ALICE, gateway={"claude-native": True, "codex": False})

    assert known_host_id(base_url=_BASE, host_id=host_id) == host_id
    assert _gateway_inference_for_host(base_url=_BASE, host_id=host_id) == {
        "claude-native": True,
        "codex": False,
    }


def test_own_host_without_a_gateway_report_is_unknown(server: _Server) -> None:
    """A registered host that never reported the map binds, but gates nothing."""
    host_id = server.add_host(_ALICE)

    assert known_host_id(base_url=_BASE, host_id=host_id) == host_id
    assert _gateway_inference_for_host(base_url=_BASE, host_id=host_id) is None


def test_another_users_host_is_never_resolved(server: _Server) -> None:
    """Bob's host id, even with a gateway report, tells alice's CLI nothing."""
    server.add_host(_ALICE)
    bobs = server.add_host(_BOB, gateway={"claude-native": False})

    assert known_host_id(base_url=_BASE, host_id=bobs) is None
    assert _gateway_inference_for_host(base_url=_BASE, host_id=bobs) is None


def test_unknown_and_deleted_hosts_are_not_resolved(server: _Server) -> None:
    """Neither a never-registered id nor a deleted host binds the session."""
    server.add_host(_ALICE)
    deleted = server.add_host(_ALICE, gateway={"claude-native": False})
    server.hosts.delete_host(deleted)

    for host_id in (uuid.uuid4().hex, deleted):
        assert known_host_id(base_url=_BASE, host_id=host_id) is None
        assert _gateway_inference_for_host(base_url=_BASE, host_id=host_id) is None


def test_other_spellings_of_the_own_host_id_are_not_resolved(server: _Server) -> None:
    """The match is on the id string the server returns, not on the uuid it parses to."""
    host_id = server.add_host(_ALICE, gateway={"claude-native": False})

    for spelling in (f"host_{host_id}", str(uuid.UUID(host_id)), host_id.upper()):
        assert known_host_id(base_url=_BASE, host_id=spelling) is None
        assert _gateway_inference_for_host(base_url=_BASE, host_id=spelling) is None


def test_an_unauthenticated_read_degrades_to_unknown(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 401 from the hosts API is "unknown", never an exception."""
    host_id = server.add_host(_ALICE, gateway={"claude-native": False})
    monkeypatch.setattr(smart_routing_cli, "_headers", lambda base_url, *, host_id: {})

    assert known_host_id(base_url=_BASE, host_id=host_id) is None
    assert _gateway_inference_for_host(base_url=_BASE, host_id=host_id) is None


def test_an_unreachable_server_degrades_to_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused connection is "unknown", never an exception (real httpx, no shim)."""
    base_url = f"http://127.0.0.1:{find_free_port()}"
    monkeypatch.setattr(smart_routing_cli, "_headers", lambda base_url, *, host_id: {})
    host_id = uuid.uuid4().hex

    assert known_host_id(base_url=base_url, host_id=host_id) is None
    assert _gateway_inference_for_host(base_url=base_url, host_id=host_id) is None
