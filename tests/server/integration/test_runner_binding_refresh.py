"""A concurrent binding change must not hide a genuinely unavailable runner."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.routes.sessions import routes_events
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("wrapper", ["claude-code-native-ui", "codex-native-ui"])
@pytest.mark.parametrize(
    ("original_runner_id", "replacement_runner_id"),
    [(None, "runner_new"), ("runner_old", "runner_new"), ("runner_old", None)],
    ids=["first_binding", "replacement", "unbind"],
)
async def test_binding_change_does_not_hide_offline_runner(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    wrapper: str,
    original_runner_id: str | None,
    replacement_runner_id: str | None,
) -> None:
    """Re-address a concurrent rebind once; a stable offline binding is never hidden."""
    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": {"omnigent.wrapper": wrapper}},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    if original_runner_id is not None:
        assert store.set_runner_id(session_id, original_runner_id)

    changed = False
    real_guard = routes_events._raise_if_runner_on_another_replica

    async def change_binding_after_miss(conv, app_state, conversation_store):
        nonlocal changed
        if conv.id == session_id and not changed:
            changed = True
            if replacement_runner_id is None:
                store.clear_runner_id(session_id)
            else:
                store.replace_runner_id(session_id, replacement_runner_id)
        await real_guard(conv, app_state, conversation_store)

    monkeypatch.setattr(
        routes_events, "_raise_if_runner_on_another_replica", change_binding_after_miss
    )
    body = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    }
    response = await client.post(f"/v1/sessions/{session_id}/events", json=body)
    assert changed
    if replacement_runner_id is not None:
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "wrong_replica", response.text
        items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        assert not [item for item in items if item["type"] in {"message", "error"}], items
        response = await client.post(f"/v1/sessions/{session_id}/events", json=body)

    if replacement_runner_id is not None:
        # A host-less runner that stays bound can't be relaunched: refused, nothing recorded.
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "runner_unavailable", response.text
        items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        assert not [item for item in items if item["type"] in {"message", "error"}], items
        return
    assert response.status_code == 202, response.text
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert len([item for item in items if item["type"] == "message"]) == 1, items
    errors = [item for item in items if item["type"] == "error"]
    assert len(errors) == 1, items
    assert errors[0]["code"] == "runner_failed_to_start"
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["status"] == "failed", snapshot


@pytest.mark.parametrize("recently_dropped", [False, True], ids=["long_gone", "reconnecting"])
async def test_hostless_send_waits_only_for_a_reconnecting_runner(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    recently_dropped: bool,
) -> None:
    """A send to a just-dropped host-less runner waits for it; a long-gone one fails at once."""
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, "runner_dropped")
    waits: list[tuple[str, float]] = []

    async def record_wait(*_args: object, runner_id: str, timeout_s: float, **_kwargs: object):
        waits.append((runner_id, timeout_s))

    monkeypatch.setattr(routes_events, "_wait_for_runner_client", record_wait)
    lease = (
        asyncio.create_task(
            app.state.tunnel_registry.wait_for_runner("runner_dropped", timeout_s=30)
        )
        if recently_dropped
        else None
    )
    await asyncio.sleep(0)
    body = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    }
    try:
        response = await client.post(f"/v1/sessions/{session_id}/events", json=body)
    finally:
        if lease is not None:
            lease.cancel()
    assert response.status_code == 503, response.text
    assert waits == (
        [("runner_dropped", routes_events._HOSTLESS_RUNNER_RECONNECT_WAIT_S)]
        if recently_dropped
        else []
    )
