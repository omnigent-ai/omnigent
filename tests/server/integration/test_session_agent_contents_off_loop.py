"""
Integration test: ``GET /sessions/{id}/agent/contents`` reads the bundle off the event loop.

Runners call this route on every agent-cache miss, and the artifact store reads the bundle
synchronously, so a read on the event loop stalls every other request the server is handling.

Uses the shared ``auth_client`` / ``db_uri`` fixtures from ``tests/server/conftest.py``.
"""

from __future__ import annotations

import threading
from typing import Any

import httpx
import pytest

from omnigent.stores.artifact_store.local import LocalArtifactStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

OWNER = "owner@example.com"


async def test_agent_contents_bundle_read_runs_off_the_event_loop(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = await create_test_agent(auth_client, user=OWNER)
    resp = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"]},
        headers={"X-Forwarded-Email": OWNER},
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]

    read_threads: list[threading.Thread] = []
    real_get = LocalArtifactStore.get

    def recording_get(self: LocalArtifactStore, *args: Any, **kwargs: Any) -> Any:
        read_threads.append(threading.current_thread())
        return real_get(self, *args, **kwargs)

    monkeypatch.setattr(LocalArtifactStore, "get", recording_get)

    resp = await auth_client.get(
        f"/v1/sessions/{session_id}/agent/contents",
        headers={"X-Forwarded-Email": OWNER},
    )
    assert resp.status_code == 200, resp.text
    assert resp.content
    assert read_threads
    # The ASGI app runs on this test's event loop, i.e. this thread.
    assert threading.current_thread() not in read_threads
