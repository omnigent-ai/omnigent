"""The session stream's connect snapshot asks for a Files refresh only when a runner is there.

Every ``GET /v1/sessions/{id}/stream`` (re)open replays a snapshot; its
``session.changed_files.invalidated`` makes the web refetch the Files panel's reads.
With no runner those reads can only fail or repeat a host read, and a proxy that
recycles the stream every few minutes turned that into a read set per reopen.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from omnigent.server.routes.sessions import routes_events
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_permissions import (  # noqa: F401 - fixtures
    _create_session_as,
    _end_stream_via_close,
    local_auth_app,
    local_auth_client,
)


async def _snapshot_event_types(client: httpx.AsyncClient, session_id: str) -> list[str]:
    """Open the session stream, end it, and return the event types it carried."""
    task = asyncio.create_task(client.get(f"/v1/sessions/{session_id}/stream"))
    try:
        response = await _end_stream_via_close(session_id, task)
        assert response.status_code == 200, response.text
        return [
            json.loads(line[len("data: ") :]).get("type")
            for line in response.text.splitlines()
            if line.startswith("data: {")
        ]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("runner_connected", [True, False], ids=["runner", "no-runner"])
async def test_stream_snapshot_invalidates_changed_files_only_with_a_runner(
    local_auth_client: httpx.AsyncClient,  # noqa: F811 - the imported fixture
    monkeypatch: pytest.MonkeyPatch,
    runner_connected: bool,
) -> None:
    """With a runner the snapshot asks for a Files refresh; without one it doesn't."""
    agent = await create_test_agent(local_auth_client, user=None)
    session_id = (await _create_session_as(local_auth_client, agent["id"], None))["id"]
    runner_client = None
    if runner_connected:
        # A connected runner that has no terminals to replay.
        runner_client = MagicMock(get=AsyncMock(return_value=httpx.Response(404)))
    monkeypatch.setattr(routes_events, "_get_runner_client", AsyncMock(return_value=runner_client))

    types = await _snapshot_event_types(local_auth_client, session_id)

    assert "session.presence" in types, types
    assert ("session.changed_files.invalidated" in types) is runner_connected, types
