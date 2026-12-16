"""The permission-policy route: owner-only, and an unknown policy greys out nothing.

The New Chat picker greys out the modes it returns; any failure to learn the policy (an older
host, a failed probe, a timeout, a dropped connection) answers an empty map, so the picker
shows every mode and the runner's own narrowing still applies.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_PERMISSION_POLICY,
    HostHelloFrame,
    HostPermissionPolicyFrame,
    HostPermissionPolicyResultFrame,
)
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes.permission_policy import (
    create_permission_policy_router,
    request_host_permission_policy,
)
from omnigent.stores.host_store import HostStore
from tests.server.helpers import sent_to_host

_HOST_ID = "a828988dc0b441fb8d04dad3761773b9"
_URL = f"/v1/hosts/{_HOST_ID}/harnesses/genie/permission-policy"
_FORBIDDEN = {"full-access": "Your Genie admin policy doesn't allow full access"}


class _Auth:
    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("x-test-user")


def _register(registry: HostRegistry, *capabilities: str) -> HostConnection:
    return registry.register(
        _HOST_ID,
        AsyncMock(),
        HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="laptop",
            capabilities=list(capabilities),
        ),
        owner="owner",
    )


@pytest.fixture
def policy_app(db_uri: str) -> tuple[FastAPI, HostRegistry, HostStore]:
    registry = HostRegistry()
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_HOST_ID, "laptop", "owner")
    app = FastAPI()
    app.include_router(
        create_permission_policy_router(registry, hosts, auth_provider=_Auth()), prefix="/v1"
    )

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    return app, registry, hosts


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize(
    "result,expected",
    [
        (HostPermissionPolicyResultFrame("", "ok", forbidden_modes=_FORBIDDEN), _FORBIDDEN),
        (HostPermissionPolicyResultFrame("", "ok"), {}),
        # An unread policy greys out nothing.
        (HostPermissionPolicyResultFrame("", "failed", error="probe failed"), {}),
    ],
)
async def test_the_owner_gets_the_forbidden_modes(
    policy_app, result: HostPermissionPolicyResultFrame, expected: dict[str, str]
) -> None:
    app, registry, _ = policy_app
    conn = _register(registry, CAP_PERMISSION_POLICY)
    async with _client(app) as client:
        task = asyncio.create_task(client.get(_URL, headers={"x-test-user": "owner"}))
        frame = await sent_to_host(conn, task)
        assert isinstance(frame, HostPermissionPolicyFrame)
        assert frame.harness == "genie"
        result.request_id = frame.request_id
        conn.pending_permission_policy[frame.request_id].set_result(result)
        response = await task
    assert response.status_code == 200
    assert response.json() == {"forbidden_modes": expected}
    assert not conn.pending_permission_policy


@pytest.mark.parametrize("user,status", [("stranger", 403), (None, 401)])
async def test_a_non_owner_does_not_reach_the_host(
    policy_app, user: str | None, status: int
) -> None:
    app, registry, _ = policy_app
    conn = _register(registry, CAP_PERMISSION_POLICY)
    async with _client(app) as client:
        response = await client.get(_URL, headers={"x-test-user": user} if user else {})
    assert response.status_code == status
    assert conn.outbound_queue.empty()


async def test_an_older_host_greys_out_nothing_without_a_frame(policy_app) -> None:
    app, registry, _ = policy_app
    conn = _register(registry)
    async with _client(app) as client:
        response = await client.get(_URL, headers={"x-test-user": "owner"})
    assert response.status_code == 200
    assert response.json() == {"forbidden_modes": {}}
    assert conn.outbound_queue.empty()


async def test_a_malformed_harness_does_not_reach_the_host(policy_app) -> None:
    app, registry, _ = policy_app
    conn = _register(registry, CAP_PERMISSION_POLICY)
    async with _client(app) as client:
        response = await client.get(
            f"/v1/hosts/{_HOST_ID}/harnesses/Not%20A%20Harness/permission-policy",
            headers={"x-test-user": "owner"},
        )
    assert response.status_code == 422
    assert conn.outbound_queue.empty()


async def test_an_offline_host_is_a_conflict(policy_app) -> None:
    app, _, hosts = policy_app
    hosts.set_offline(_HOST_ID)
    async with _client(app) as client:
        response = await client.get(_URL, headers={"x-test-user": "owner"})
    assert response.status_code == 409


@pytest.mark.parametrize("outcome", ["timeout", "disconnect"])
async def test_an_unanswered_request_greys_out_nothing_and_is_cleaned_up(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    registry = HostRegistry()
    conn = _register(registry, CAP_PERMISSION_POLICY)
    monkeypatch.setattr(
        "omnigent.server.routes.permission_policy._PERMISSION_POLICY_TIMEOUT_S", 0.05
    )
    task = asyncio.create_task(
        request_host_permission_policy(host_registry=registry, host_conn=conn, harness="genie")
    )
    await asyncio.wait_for(conn.outbound_queue.get(), 2)  # the request went out
    if outcome == "disconnect":
        registry.deregister(conn.host_id)
    assert await asyncio.wait_for(task, 2) == {}
    assert conn.pending_permission_policy == {}
