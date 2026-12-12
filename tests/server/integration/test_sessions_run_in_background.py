"""Integration tests for the ``run_in_background`` control event.

The web's Ctrl+B and Run in background command POST
``{"type": "run_in_background"}`` to ``POST /v1/sessions/{id}/events``. The
server forwards it to the bound runner, which types the harness's own
background key into the session terminal (200), no-ops for harnesses without
one (204), or reports a failed injection (5xx).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

import omnigent.runtime
from omnigent.server.routes import sessions as sessions_module
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_HOST_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def _fake_runner_returning(status: int) -> tuple[httpx.AsyncClient, list[dict[str, Any]]]:
    """
    Build a mock runner client that answers ``run_in_background`` with *status*.

    :param status: HTTP status for the forwarded control, e.g. ``200``.
    :returns: The mock client and the list capturing forwarded bodies.
    """
    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Record run_in_background POSTs and return the configured status."""
        body = (
            json.loads(request.content) if request.method == "POST" and request.content else None
        )
        if isinstance(body, dict) and body.get("type") == "run_in_background":
            captured.append(body)
            return httpx.Response(status)
        return httpx.Response(204)

    return httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), base_url="http://runner"
    ), captured


@pytest.mark.parametrize(
    ("runner_status", "expected_status", "expected_text"),
    [
        (200, 202, "queued"),
        (204, 400, "not available for this session"),
        (503, 503, "runner returned 503"),
    ],
)
async def test_run_in_background_reports_the_runner_outcome(
    client: httpx.AsyncClient,
    db_uri: str,
    runner_status: int,
    expected_status: int,
    expected_text: str,
) -> None:
    """The control reaches the runner once, and its answer decides the response."""
    from omnigent.runtime import set_runner_client

    runner, captured = _fake_runner_returning(runner_status)
    set_runner_client(runner)
    try:
        agent = await create_test_agent(client)
        created = await client.post(
            "/v1/sessions", json={"agent_id": agent["id"], "initial_items": []}
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "run_in_background", "data": {}},
        )
        items = await client.get(f"/v1/sessions/{session_id}/items")
    finally:
        await runner.aclose()
        set_runner_client(None)

    assert resp.status_code == expected_status, resp.text
    assert expected_text in resp.text
    if runner_status == 200:
        assert resp.json() == {"queued": False}
    assert captured == [{"type": "run_in_background"}]
    # A control, not input: nothing joins the transcript or the input queue.
    assert items.json()["data"] == []
    assert SqlAlchemyConversationStore(db_uri).list_pending_inputs(session_id) == []


@pytest.mark.parametrize("target", ["host-bound", "sub-agent-child"])
@pytest.mark.parametrize("host_live", [True, False], ids=["on-another-replica", "offline"])
async def test_run_in_background_re_addresses_a_runner_on_another_replica(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    host_live: bool,
) -> None:
    """A runner unreachable here whose host is live elsewhere is re-addressed, not reported gone.

    A sub-agent child routes through its parent's host. Neither case wakes or
    relaunches a runner.
    """
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    parent_id = created.json()["id"]
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(host_id=_HOST_ID, name="laptop", user_id="local")
    if not host_live:
        host_store.set_offline(_HOST_ID)
    store.set_host_id(parent_id, _HOST_ID, "/work/repo", None)
    session_id = parent_id
    if target == "sub-agent-child":
        session_id = store.create_conversation(
            agent_id=agent["id"], kind="sub_agent", parent_conversation_id=parent_id
        ).id
    monkeypatch.setattr(app.state, "host_store", host_store)
    monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=None))
    monkeypatch.setattr(omnigent.runtime, "get_runner_client", lambda: None)
    launch = AsyncMock()
    monkeypatch.setattr(sessions_module, "_launch_runner_on_host", launch)

    resp = await client.post(
        f"/v1/sessions/{session_id}/events", json={"type": "run_in_background", "data": {}}
    )

    if host_live:
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "wrong_replica"
        assert _HOST_ID in resp.text
    else:
        assert resp.status_code == 503, resp.text
        assert "Couldn't reach this session's runner" in resp.text
    launch.assert_not_awaited()
