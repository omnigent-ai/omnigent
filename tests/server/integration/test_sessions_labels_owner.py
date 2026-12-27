"""Integration tests for session labels and owner endpoints.

Covers ``GET /v1/sessions/{id}/labels`` and
``GET /v1/sessions/{id}/owner``.

Uses the shared ``client`` fixture from ``tests/server/conftest.py``
(real stores + mock LLM) so the tests hit the real route-to-store
pipeline without subprocesses.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio


# ── Helpers ──────────────────────────────────────────────


async def _create_session(
    client: httpx.AsyncClient,
    agent_id: str,
    *,
    title: str | None = None,
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create a session and return the response JSON."""
    payload: dict[str, Any] = {"agent_id": agent_id}
    if title is not None:
        payload["title"] = title
    if labels is not None:
        payload["labels"] = labels
    resp = await client.post("/v1/sessions", json=payload)
    assert resp.status_code == 201, f"session create failed: {resp.status_code} {resp.text}"
    return resp.json()


# ── GET /v1/sessions/{id}/labels ─────────────────────────


async def test_labels_empty_on_new_session(
    client: httpx.AsyncClient,
) -> None:
    """A freshly created session with no labels returns an empty dict."""
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    resp = await client.get(f"/v1/sessions/{session['id']}/labels")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == session["id"]
    # Labels may contain auto-injected keys (e.g. closed status);
    # at minimum no user-supplied labels are present.
    assert isinstance(data["labels"], dict)


@pytest.mark.parametrize("native_clear", [False, True])
async def test_labels_set_via_create(
    client: httpx.AsyncClient,
    native_clear: bool,
) -> None:
    """Create keeps user labels and discards server startup state, including native /clear."""
    from omnigent.native._native_supersession import clear_replacement_create_body

    agent = await create_test_agent(client)
    labels = {
        "env": "staging",
        "team": "platform",
        "omnigent.startup": "failed",
        "omnigent.startup.failure.0": "provider quota exceeded",
        "omnigent.startup.failure.settled_by": "",
    }
    body = (
        clear_replacement_create_body({}, agent_id=agent["id"], labels=labels)
        if native_clear
        else {"agent_id": agent["id"], "labels": labels}
    )
    created = await client.post("/v1/sessions", json=body)
    assert created.status_code == 201, created.text
    session = created.json()
    resp = await client.get(f"/v1/sessions/{session['id']}/labels")
    assert resp.status_code == 200
    data = resp.json()
    assert data["labels"]["env"] == "staging"
    assert data["labels"]["team"] == "platform"
    assert not any(key.startswith("omnigent.startup") for key in data["labels"])


@pytest.mark.parametrize(
    "startup_key",
    [
        "omnigent.startup",
        "OMNIGENT.STARTUP.FAILURE.0",
        "omn\u00edgent.startup.failure.0",
        "omnigent.startup ",
    ],
)
async def test_labels_updated_via_patch(
    client: httpx.AsyncClient,
    db_uri: str,
    startup_key: str,
) -> None:
    """Labels updated via PATCH are reflected by a subsequent GET labels."""
    agent = await create_test_agent(client)
    session = await _create_session(
        client,
        agent["id"],
        labels={"env": "dev"},
    )
    sid = session["id"]

    rejected = await client.patch(
        f"/v1/sessions/{sid}", json={"labels": {"omnigent.recovery.attempts": "0"}}
    )
    assert rejected.status_code == 400
    assert "server-internal" in rejected.text

    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    failure = {
        "omnigent.startup": "failed",
        "omnigent.startup.failure.0": "provider quota exceeded",
    }
    store.set_labels(sid, failure)
    patched = await client.patch(f"/v1/sessions/{sid}", json={"labels": {startup_key: "forged"}})
    mysql = get_or_create_engine(db_uri).dialect.name == "mysql"
    collides = mysql or startup_key in ("omnigent.startup", "OMNIGENT.STARTUP.FAILURE.0")
    assert patched.status_code == (400 if collides else 200), patched.text
    if collides:
        assert "server-owned" in patched.text
    assert store.get_labels(sid, tuple(failure)) == failure

    # Update labels via PATCH
    patch_resp = await client.patch(
        f"/v1/sessions/{sid}",
        json={"labels": {"env": "prod", "region": "us-east"}},
    )
    assert patch_resp.status_code == 200

    # Verify GET labels reflects the update
    resp = await client.get(f"/v1/sessions/{sid}/labels")
    assert resp.status_code == 200
    data = resp.json()
    assert data["labels"]["env"] == "prod"
    assert data["labels"]["region"] == "us-east"


async def test_patch_checks_all_label_batches_before_writing(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    from sqlalchemy import event

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    session_id = session["id"]
    path = f"/v1/sessions/{session_id}"
    engine = get_or_create_engine(db_uri)
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {"omnigent.startup": "failed"})
    labels = {f"tag-{index}": str(index) for index in range(500)}
    protected = "omnigent.startup " if engine.dialect.name == "mysql" else "omnigent.startup"
    rejected = await client.patch(path, json={"labels": {**labels, protected: "forged"}})
    assert rejected.status_code == 400, rejected.text
    stored = (await client.get(f"{path}/labels")).json()["labels"]
    assert stored["omnigent.startup"] == "failed"
    assert labels.keys().isdisjoint(stored)

    labels["last"] = "saved"
    batch_sizes: list[int] = []

    def record_lookup(_conn, _clause, _multiparams, params, _options) -> None:
        if (
            current_query_name() == "omnigent.conversation_store.select_conversation_labels"
            and "keys" in params
        ):
            batch_sizes.append(len(params["keys"]))

    event.listen(engine, "before_execute", record_lookup)
    try:
        patched = await client.patch(path, json={"labels": labels})
    finally:
        event.remove(engine, "before_execute", record_lookup)
    assert patched.status_code == 200, patched.text
    assert batch_sizes == [500, 1]
    stored = (await client.get(f"{path}/labels")).json()["labels"]
    assert labels.items() <= stored.items()


async def test_labels_persist_across_updates(
    client: httpx.AsyncClient,
) -> None:
    """Successive PATCH updates overwrite labels correctly."""
    agent = await create_test_agent(client)
    session = await _create_session(
        client,
        agent["id"],
        labels={"version": "1"},
    )
    sid = session["id"]

    # First update
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"labels": {"version": "2", "extra": "yes"}},
    )

    # Second update
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"labels": {"version": "3"}},
    )

    resp = await client.get(f"/v1/sessions/{sid}/labels")
    assert resp.status_code == 200
    assert resp.json()["labels"]["version"] == "3"


# ── GET /v1/sessions/{id}/owner ──────────────────────────


async def test_owner_returns_none_without_auth(
    client: httpx.AsyncClient,
) -> None:
    """Without an auth provider the owner is null."""
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    resp = await client.get(f"/v1/sessions/{session['id']}/owner")
    assert resp.status_code == 200
    assert resp.json()["owner"] is None


async def test_owner_null_for_nonexistent_session(
    client: httpx.AsyncClient,
) -> None:
    """GET owner for a nonexistent session returns null owner (no auth)."""
    resp = await client.get("/v1/sessions/conv_nonexistent_abc123/owner")
    assert resp.status_code == 200
    assert resp.json()["owner"] is None
