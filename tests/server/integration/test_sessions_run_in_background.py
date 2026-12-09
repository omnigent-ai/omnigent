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

import httpx
import pytest

from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio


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
        resp = await client.post(
            f"/v1/sessions/{created.json()['id']}/events",
            json={"type": "run_in_background", "data": {}},
        )
    finally:
        await runner.aclose()
        set_runner_client(None)

    assert resp.status_code == expected_status, resp.text
    assert expected_text in resp.text
    if runner_status == 200:
        assert resp.json() == {"queued": False}
    assert captured == [{"type": "run_in_background"}]
