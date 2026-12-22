"""Integration tests for ``GET /v1/sessions/{id}/child_sessions``.

The endpoint exposes sub-agent (child) sessions spawned from a parent
session so debug surfaces can enumerate sub-agent calls without parsing
parent ``function_call_output`` JSON handles. Tests here seed sub-agent
conversations directly via the SqlAlchemy stores (rather than going
through the spawn workflow) — the route depends only on
``list_conversations(kind="sub_agent", parent_conversation_id=...)``
and the relay-fed ``_session_status_cache``, so direct seeding gives
fast, deterministic coverage of every response field.

The tasks table has been removed. ``current_task_id`` and ``agent_name``
(previously derived from task rows) are now always ``None``.
``current_task_status`` is derived from session lifecycle state when
available, and is otherwise ``None``. ``agent_id`` is populated from the
conversation row's ``agent_id`` column.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import tarfile
import threading
from dataclasses import dataclass
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from fastapi import FastAPI

from omnigent.entities import Conversation
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.host.frames import CAP_CODEX_SIDE_CHAT_RESUME, HostHelloFrame
from omnigent.native._native_supersession import clear_replacement_create_body
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.runtime import session_stream
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes.sessions import routes_events as routes_events_module
from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.server.helpers import build_agent_bundle, create_test_agent, register_test_runner
from tests.server.integration.test_session_worktree_create import (
    _HOST_ID,
    _SOURCE_REPO,
    RegisterHost,
)
from tests.server.integration.test_session_worktree_create import (
    register_worktree_host as register_worktree_host,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean_pending_elicitations_index() -> Any:
    """
    Reset the process-global pending-elicitations index around each test.

    The ``pending_elicitations_count`` field on each child summary reads
    this index. Without a reset, an entry recorded by one test would
    inflate another's count (the ``== 0`` assertions would break).
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


# ── Helpers ──────────────────────────────────────────────


async def _create_parent_session(
    client: httpx.AsyncClient,
    agent_name: str = "test-agent",
) -> dict[str, Any]:
    """
    Create a parent session bound to a fresh test agent.

    :param client: The test HTTP client.
    :param agent_name: Name for the underlying agent. Tests that
        spin up multiple parents in the same DB must pass distinct
        names — the agent_store enforces unique-by-name and the
        ``test-agent`` default collides on the second call.
    :returns: The ``POST /v1/sessions`` response body.
    """
    agent = await create_test_agent(client, name=agent_name)
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"]},
    )
    assert resp.status_code == 201, f"session create failed: {resp.text}"
    return resp.json()


def _seed_child(
    *,
    conv_store: SqlAlchemyConversationStore,
    parent_id: str,
    title: str,
    agent_id: str | None = None,
) -> Conversation:
    """
    Create a child sub-agent conversation.

    Mirrors what :func:`omnigent.tools.builtins.spawn._spawn_one` does,
    minus the workflow start and SSE publish. The tasks table has been
    removed — ``current_task_id``, ``current_task_status``, and
    ``agent_name`` fields in the summary are always ``None``.

    :param conv_store: Store for the child conversation.
    :param parent_id: Parent conversation id, e.g. ``"0c4b962f26d3fb76dce69d9dade142f5"``.
    :param title: Sub-agent title in the canonical
        ``"{agent_type}:{session_name}"`` format,
        e.g. ``"researcher:auth"``.
    :param agent_id: Agent id to bind to this conversation (populates
        the ``agent_id`` field in the summary).
    :returns: The created child :class:`Conversation`.
    """
    return conv_store.create_conversation(
        kind="sub_agent",
        title=title,
        parent_conversation_id=parent_id,
        agent_id=agent_id,
    )


# ── 404 ──────────────────────────────────────────────────


async def test_child_sessions_404_for_nonexistent_session(
    client: httpx.AsyncClient,
) -> None:
    """Route returns 404 when the parent session does not exist."""
    resp = await client.get("/v1/sessions/ad563e906854634c49e1a6fd2fbb31d4/child_sessions")
    assert resp.status_code == 404


# ── Agent costs ──────────────────────────────────────────


async def test_agent_costs_report_subtree_totals_and_ancestor_estimates(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    session = await _create_parent_session(client)
    store = SqlAlchemyConversationStore(db_uri)
    codex = _seed_child(conv_store=store, parent_id=session["id"], title="codex:a")
    grandchild = _seed_child(conv_store=store, parent_id=codex.id, title="codex:b")
    free = _seed_child(conv_store=store, parent_id=session["id"], title="worker:c")
    mirror = _seed_child(conv_store=store, parent_id=session["id"], title="Explore:d")
    nested = _seed_child(conv_store=store, parent_id=mirror.id, title="Explore:e")
    unpriced = _seed_child(conv_store=store, parent_id=session["id"], title="worker:f")
    # The Claude root reports its nested sub-agent too; a sibling's claim is ignored.
    store.set_session_usage(
        session["id"],
        {
            "total_cost_usd": 1.0,
            "subagent_costs_usd": {mirror.id: 0.25, nested.id: 0.1, codex.id: 9.0},
        },
    )
    store.set_session_usage(
        codex.id, {"total_cost_usd": 0.5, "subagent_costs_usd": {unpriced.id: 7.0}}
    )
    store.set_session_usage(grandchild.id, {"total_cost_usd": 0.25})
    store.set_session_usage(free.id, {"total_cost_usd": 0.0})

    resp = await client.get(f"/v1/sessions/{session['id']}/agent_costs")

    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert {row["id"]: (row["cost_usd"], row["estimated_cost_usd"]) for row in rows} == {
        # Own and descendant spend; estimates are never added.
        session["id"]: (1.75, None),
        # A priced cost wins over any estimate.
        codex.id: (0.75, None),
        grandchild.id: (0.25, None),
        # A known zero stays zero; nothing priced falls back to an ancestor's estimate,
        # kept apart so a client reading only cost_usd never shows it as priced.
        free.id: (0.0, None),
        mirror.id: (None, 0.25),
        nested.id: (None, 0.1),
        unpriced.id: (None, None),
    }
    child_resp = await client.get(f"/v1/sessions/{codex.id}/agent_costs")
    assert {row["id"] for row in child_resp.json()["data"]} == {codex.id, grandchild.id}
    # The reporting ancestor may sit above the requested subtree.
    mirror_resp = await client.get(f"/v1/sessions/{mirror.id}/agent_costs")
    assert {row["id"]: row["estimated_cost_usd"] for row in mirror_resp.json()["data"]} == {
        mirror.id: 0.25,
        nested.id: 0.1,
    }
    missing = await client.get("/v1/sessions/ad563e906854634c49e1a6fd2fbb31d4/agent_costs")
    assert missing.status_code == 404


async def test_agent_costs_paginate_and_bound_the_tree_read(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes.sessions import routes_items

    session = await _create_parent_session(client)
    store = SqlAlchemyConversationStore(db_uri)
    for name in ("a", "b"):
        _seed_child(conv_store=store, parent_id=session["id"], title=f"worker:{name}")
    url = f"/v1/sessions/{session['id']}/agent_costs"

    pages: list[dict[str, Any]] = []
    after: str | None = None
    while not pages or pages[-1]["has_more"]:
        params = {"limit": 2, **({"after": after} if after else {})}
        pages.append((await client.get(url, params=params)).json())
        after = pages[-1]["last_id"]
    assert [len(page["data"]) for page in pages] == [2, 1]
    assert len({row["id"] for page in pages for row in page["data"]}) == 3
    stale = await client.get(url, params={"after": "ad563e906854634c49e1a6fd2fbb31d4"})
    assert (stale.status_code, stale.json()["error"]["code"]) == (400, "stale_cursor")

    # A tree past the read cap reports no costs rather than reading it all, and a
    # continuation across that growth restarts instead of ending early.
    monkeypatch.setattr(routes_items, "_SPAWN_TREE_READ_CAP", 1)
    capped = (await client.get(url)).json()
    assert (capped["data"], capped["has_more"]) == ([], False)
    grown = await client.get(url, params={"after": pages[0]["last_id"]})
    assert (grown.status_code, grown.json()["error"]["code"]) == (400, "stale_cursor")


# ── Empty ────────────────────────────────────────────────


async def test_child_sessions_empty_when_no_children(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A parent session with no sub-agents returns an empty page.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "list"
    # Empty page: no rows, no cursors, no more pages. Vacuous
    # `len() == 0` would still pass if the route returned ``None``
    # under has_more or omitted the cursors; the exact-match form
    # catches that drift.
    assert body["data"] == []
    assert body["first_id"] is None
    assert body["last_id"] is None
    assert body["has_more"] is False


# ── Full response shape ──────────────────────────────────


async def test_child_sessions_returns_seeded_child_with_full_shape(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A single seeded child surfaces every documented summary field.

    The tasks table has been removed — ``current_task_id``,
    ``current_task_status``, and ``agent_name`` are always ``None``.
    ``agent_id`` is populated from the conversation row's ``agent_id``
    column. ``busy`` is derived from the relay-fed cache (defaults to
    ``False`` with no cache entry).

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    body = resp.json()

    assert len(body["data"]) == 1
    row = body["data"][0]

    # Identity + parent linkage.
    assert row["id"] == child.id
    assert row["object"] == "child_session"
    assert row["parent_session_id"] == session["id"]
    assert row["kind"] == "sub_agent"

    # Title parsing — proves the `:` partition path executed and
    # the prefix/suffix were both surfaced.
    assert row["title"] == "researcher:auth"
    assert row["tool"] == "researcher"
    assert row["session_name"] == "auth"

    # agent_id comes from the conversation row (tasks table removed).
    assert row["agent_id"] == session["agent_id"]
    # agent_name and task fields are None (no tasks table).
    assert row["agent_name"] is None
    assert row["current_task_id"] is None
    assert row["current_task_status"] is None
    assert row["last_task_error"] is None
    # No cache entry → busy=False.
    assert row["busy"] is False

    # No message items yet → no preview.
    assert row["last_message_preview"] is None

    # No outstanding elicitations → 0 (the index is empty for a freshly
    # seeded child that never published an elicitation_request).
    assert row["pending_elicitations_count"] == 0
    # Set only by ``?descendants=true``; clients use it to tell the modes apart.
    assert row["depth"] is None


async def test_child_sessions_surfaces_durable_failure_error(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child with runner-owned failure labels is visibly failed.

    Terminal/native harnesses can fail before a transcript item exists. The
    session-status relay persists that failure as labels; the child summary
    must project them as typed ``last_task_error`` so clients do not parse
    internal labels or render the row as idle.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )
    conv_store.set_labels(
        child.id,
        {
            sessions_module._LAST_TASK_ERROR_CODE_LABEL_KEY: "required_terminal_exited",
            sessions_module._LAST_TASK_ERROR_MESSAGE_LABEL_KEY: (
                "Required terminal exited unexpectedly"
            ),
        },
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")

    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert row["busy"] is False
    assert row["current_task_status"] == "failed"
    assert row["last_task_error"] == {
        "code": "required_terminal_exited",
        "message": "Required terminal exited unexpectedly",
    }


# ── Pending elicitation count ─────────────────────────────


async def test_child_sessions_surfaces_pending_elicitation_count(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child parked on an elicitation reports ``pending_elicitations_count``.

    The Agents rail reads this field to render an "awaiting input"
    badge for a sub-agent that needs attention. The count
    comes from the same in-memory index that feeds the sidebar badge;
    seed it via ``record_publish`` (the SSE publish chokepoint's hook)
    and confirm the endpoint surfaces it.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    from omnigent.runtime import pending_elicitations

    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )

    pending_elicitations.record_publish(
        child.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_q1",
            "params": {"mode": "form", "message": "Pick one"},
        },
    )
    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    # 1 = the child is parked on one prompt; the rail badges it.
    # 0 here means the count isn't surfaced from the index, so the
    # Agents tab stays blind to a sub-agent needing input.
    assert row["pending_elicitations_count"] == 1


async def test_parent_session_snapshot_replays_child_pending_elicitation(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A parent snapshot includes outstanding child approval payloads.

    A child can publish an elicitation before the user opens the
    parent chat. The live SSE stream has no replay, so the parent
    ``GET /sessions/{id}`` snapshot must synthesize a targeted
    pending event from the child index; otherwise Nessie renders no
    actionable approval card on reload.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    from omnigent.runtime import pending_elicitations

    session = await _create_parent_session(client, agent_name="snapshot-child-pending")
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:needs-approval",
        agent_id=session["agent_id"],
    )

    pending_elicitations.record_publish(
        child.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_child_q1",
            "params": {
                "mode": "form",
                "message": "Approve child command",
                "phase": "codex_command_approval",
            },
        },
    )

    resp = await client.get(f"/v1/sessions/{session['id']}")
    assert resp.status_code == 200, resp.text
    prompts = resp.json()["pending_elicitations"]
    assert len(prompts) == 1
    assert prompts[0]["elicitation_id"] == "elicit_child_q1"
    assert prompts[0]["params"]["message"] == "Approve child command"
    assert prompts[0]["params"]["target_session_id"] == child.id


async def test_session_snapshot_replays_only_visible_descendant_pending_elicitations(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A snapshot replays prompts from every visible sub-agent below the session.

    Prompts are found by walking up from the pending sessions, so the walk
    must stop where listing the sub-agent tree would: an archived sub-agent
    hides its subtree, sessions beside or above the snapshotted one are not
    its descendants, and neither are sessions in another tree. An
    intermediate sub-agent with no prompt of its own still links its
    descendants to the snapshotted session. Recording the pending sessions'
    roots, as the ancestor mirror does, changes none of these snapshots.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    from omnigent.runtime import pending_elicitations

    session = await _create_parent_session(client, agent_name="snapshot-nested-pending")
    conv_store = SqlAlchemyConversationStore(db_uri)

    def seed(title: str, parent_id: str) -> Conversation:
        return _seed_child(
            conv_store=conv_store,
            parent_id=parent_id,
            title=title,
            agent_id=session["agent_id"],
        )

    worker = seed("researcher:worker", session["id"])
    worker_task = seed("researcher:worker-task", worker.id)
    archived = seed("researcher:archived", session["id"])
    archived_task = seed("researcher:archived-task", archived.id)
    conv_store.update_conversation(archived.id, archived=True)
    sibling = seed("researcher:sibling", session["id"])
    quiet = seed("researcher:quiet", session["id"])
    quiet_task = seed("researcher:quiet-task", quiet.id)
    other = await _create_parent_session(client, agent_name="snapshot-other-tree")
    other_task = _seed_child(
        conv_store=conv_store,
        parent_id=other["id"],
        title="researcher:other-task",
        agent_id=other["agent_id"],
    )
    prompted_sessions = (
        worker,
        worker_task,
        archived,
        archived_task,
        sibling,
        quiet_task,
        other_task,
    )
    for prompted in prompted_sessions:
        pending_elicitations.record_publish(
            prompted.id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": f"elicit_{prompted.id}",
                "params": {"mode": "form", "message": f"Approve {prompted.title}"},
            },
        )

    async def pending_prompts(session_id: str) -> list[dict[str, Any]]:
        resp = await client.get(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200, resp.text
        return resp.json()["pending_elicitations"]

    async def replayed(session_id: str) -> set[str]:
        return {
            prompt["params"]["target_session_id"]
            for prompt in await pending_prompts(session_id)
            if "target_session_id" in prompt["params"]
        }

    assert await replayed(session["id"]) == {worker.id, worker_task.id, sibling.id, quiet_task.id}
    assert await replayed(worker.id) == {worker_task.id}
    assert await replayed(sibling.id) == set()
    assert await replayed(worker_task.id) == set()
    assert await replayed(quiet.id) == {quiet_task.id}
    assert await replayed(other["id"]) == {other_task.id}

    snapshotted = (session["id"], worker.id, sibling.id, worker_task.id, quiet.id, other["id"])
    unrecorded = [await pending_prompts(session_id) for session_id in snapshotted]
    for prompted in prompted_sessions:
        pending_elicitations.record_root(prompted.id, prompted.root_conversation_id)
    assert [await pending_prompts(session_id) for session_id in snapshotted] == unrecorded


async def test_session_snapshot_skips_other_trees_pending_sessions_unread(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A snapshot doesn't read another tree's pending sessions once their roots are recorded.

    Publishing a prompt records the root of its session and of every ancestor
    the mirror reads, so a snapshot drops other trees' pending sessions before
    its batch reads, however many sessions on the server are waiting. Nested
    prompts in the snapshotted tree still replay, and a session whose root
    isn't recorded yet is read as before.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param monkeypatch: Records the ids each batch read asks for.
    """
    session = await _create_parent_session(client, agent_name="snapshot-own-tree")
    other = await _create_parent_session(client, agent_name="snapshot-unread-tree")
    conv_store = SqlAlchemyConversationStore(db_uri)

    def seed(title: str, parent_id: str) -> Conversation:
        return _seed_child(
            conv_store=conv_store,
            parent_id=parent_id,
            title=title,
            agent_id=session["agent_id"],
        )

    worker = seed("researcher:worker", session["id"])
    worker_task = seed("researcher:worker-task", worker.id)
    other_worker = seed("researcher:other-worker", other["id"])
    other_task = seed("researcher:other-task", other_worker.id)
    unrecorded = seed("researcher:unrecorded", other["id"])

    def park(prompted_id: str) -> dict[str, Any]:
        event = {
            "type": "response.elicitation_request",
            "elicitation_id": f"elicit_{prompted_id}",
            "params": {"mode": "form", "message": "Approve"},
        }
        session_stream.publish(prompted_id, event)
        return event

    # As every publisher does: the session's own stream, then the ancestor mirror.
    # The other root waits on a prompt of its own.
    for prompted_id in (worker_task.id, other_task.id, other["id"]):
        sessions_module._publish_elicitation_request_to_ancestors(
            conv_store, prompted_id, park(prompted_id)
        )
    # Parked, but its mirror hasn't recorded a root yet.
    park(unrecorded.id)

    read_ids: list[str] = []
    get_conversations = SqlAlchemyConversationStore.get_conversations

    def recording_get_conversations(
        store: SqlAlchemyConversationStore, conversation_ids: list[str], **kwargs: Any
    ) -> dict[str, Conversation]:
        read_ids.extend(conversation_ids)
        return get_conversations(store, conversation_ids, **kwargs)

    monkeypatch.setattr(
        SqlAlchemyConversationStore, "get_conversations", recording_get_conversations
    )

    async def replayed(session_id: str) -> set[str]:
        read_ids.clear()
        resp = await client.get(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200, resp.text
        return {
            prompt["params"]["target_session_id"]
            for prompt in resp.json()["pending_elicitations"]
            if "target_session_id" in prompt["params"]
        }

    assert await replayed(session["id"]) == {worker_task.id}
    assert not {other["id"], other_worker.id, other_task.id} & set(read_ids)
    assert unrecorded.id in read_ids

    assert await replayed(other["id"]) == {other_task.id, unrecorded.id}
    assert not {session["id"], worker.id, worker_task.id} & set(read_ids)


async def test_late_ancestor_mirror_keeps_child_current_elicitation(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror that ran late on its thread must not revert or revive the parent card."""
    from omnigent.runtime import pending_elicitations

    session = await _create_parent_session(client, agent_name="late-ancestor-mirror")
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="kiro:approval",
        agent_id=session["agent_id"],
    )

    def request(state: str) -> dict[str, Any]:
        return {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_child_q1",
            "params": {"mode": "form", "message": "Approve", "native_delivery": {"state": state}},
        }

    pending_elicitations.record_publish(child.id, request("ready"))
    pending_elicitations.record_publish(child.id, request("sending"))
    sessions_module._publish_elicitation_request_to_ancestors(
        conv_store, child.id, request("sending")
    )
    sessions_module._publish_elicitation_request_to_ancestors(
        conv_store, child.id, request("ready")
    )
    _, mirrored = pending_elicitations.lookup("elicit_child_q1", conversation_id=session["id"])
    assert mirrored["params"]["native_delivery"] == {"state": "sending"}
    assert mirrored["params"]["target_session_id"] == child.id

    pending_elicitations.resolve(child.id, "elicit_child_q1")
    sessions_module._publish_elicitation_resolved_to_ancestors(
        conv_store, child.id, "elicit_child_q1"
    )
    sessions_module._publish_elicitation_request_to_ancestors(
        conv_store, child.id, request("ready")
    )
    assert pending_elicitations.count_for(session["id"]) == 0

    # A late resolved mirror must not clear a card the child asked again.
    pending_elicitations.record_publish(child.id, request("ready"))
    sessions_module._publish_elicitation_request_to_ancestors(
        conv_store, child.id, request("ready")
    )
    sessions_module._publish_elicitation_resolved_to_ancestors(
        conv_store, child.id, "elicit_child_q1"
    )
    assert pending_elicitations.count_for(session["id"]) == 1

    # A resolution that lands while a request mirror is publishing still wins.
    original_publish = session_stream.publish
    entered, release = threading.Event(), threading.Event()

    def paused_publish(conversation_id: str, event: dict[str, Any]) -> int:
        if conversation_id == session["id"] and event["type"] == "response.elicitation_request":
            entered.set()
            assert release.wait(5)
        return original_publish(conversation_id, event)

    monkeypatch.setattr(session_stream, "publish", paused_publish)
    request_mirror = threading.Thread(
        target=sessions_module._publish_elicitation_request_to_ancestors,
        args=(conv_store, child.id, request("ready")),
    )
    request_mirror.start()
    assert entered.wait(5)
    pending_elicitations.resolve(child.id, "elicit_child_q1")
    resolved_mirror = threading.Thread(
        target=sessions_module._publish_elicitation_resolved_to_ancestors,
        args=(conv_store, child.id, "elicit_child_q1"),
    )
    resolved_mirror.start()
    resolved_mirror.join(0.2)
    release.set()
    request_mirror.join(5)
    resolved_mirror.join(5)
    assert pending_elicitations.count_for(session["id"]) == 0


async def test_child_sessions_zero_pending_when_index_empty(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child with nothing parked reports ``pending_elicitations_count == 0``.

    Inverse of the surfacing test — the field must default to 0, not
    omit or invent a count, so the rail shows no badge for an idle
    sub-agent.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    # No index entry → 0. A non-zero value here means the count is
    # leaking from another session or defaulting wrong.
    assert row["pending_elicitations_count"] == 0


# ── No agent_id (defensive shape) ─────────────────────────


async def test_child_sessions_handles_child_without_agent_id(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child conversation without an agent binding is surfaced with
    ``agent_id=None`` and other task fields nulled out.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="coder:fix-bug",
        agent_id=None,
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == child.id
    # Tool/session_name still parsed from title even without an agent.
    assert row["tool"] == "coder"
    assert row["session_name"] == "fix-bug"
    # Task-derived fields are absent.
    assert row["current_task_id"] is None
    assert row["current_task_status"] is None
    assert row["agent_id"] is None
    assert row["agent_name"] is None
    assert row["busy"] is False


# ── Last message preview ─────────────────────────────────


async def test_child_sessions_returns_latest_message_preview(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child with committed message items surfaces the latest message
    text as ``last_message_preview``.

    Seeds three messages and asserts the route returns the most recent
    one (not the first or a concatenation). Proves both that
    ``list_items(..., order='desc', limit=1)`` is used and that
    ``input_text`` / ``output_text`` blocks are extracted.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )
    # Use a synthetic response_id since there is no task row.
    response_id = "seed"
    # Append in chronological order so the desc lookup picks the last.
    conv_store.append(
        child.id,
        [
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "find the auth bug"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[{"type": "output_text", "text": "investigating now"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[
                        {
                            "type": "output_text",
                            "text": "Found a stale token check in auth/middleware.py",
                        },
                    ],
                ),
            ),
        ],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert row["last_message_preview"] == "Found a stale token check in auth/middleware.py"


async def test_child_sessions_preview_skips_meta_messages(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Child-session previews hide durable meta messages.

    A skill invocation can append a hidden ``message.is_meta`` row
    after the last visible message. The Subagents rail must keep
    showing the latest non-meta text instead of leaking raw
    ``<skill>`` content.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )
    conv_store.append(
        child.id,
        [
            NewConversationItem(
                type="message",
                response_id="seed",
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[{"type": "output_text", "text": "Visible child progress"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="seed",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "<skill>hidden</skill>"}],
                    is_meta=True,
                ),
            ),
        ],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert row["last_message_preview"] == "Visible child progress"


@pytest.mark.parametrize(
    "cached_status,expected_busy",
    [
        ("running", True),
        ("waiting", True),
        ("idle", False),
        ("failed", False),
    ],
)
async def test_child_sessions_busy_reflects_relay_status_cache(
    client: httpx.AsyncClient,
    db_uri: str,
    cached_status: str,
    expected_busy: bool,
) -> None:
    """
    ``busy`` mirrors ``_session_status_cache`` when it has data —
    matching the same precedence the single GET uses for ``status``.

    The cache takes precedence over the persisted ``live_status`` mirror.
    Asserts each of the four cached values the live relay can produce maps
    to the expected ``busy``.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param cached_status: Status value to inject into the cache.
    :param expected_busy: Expected ``busy`` field value in the summary.
    """
    from omnigent.server.routes import sessions as sessions_module

    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )

    # Seed the cache for the child, not the parent.
    sessions_module._session_status_cache[child.id] = cached_status
    try:
        resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
        assert resp.status_code == 200
        row = resp.json()["data"][0]
        assert row["busy"] is expected_busy
    finally:
        sessions_module._session_status_cache.pop(child.id, None)


@pytest.mark.parametrize(
    "live_status,expected_busy",
    [("running", True), ("waiting", True), ("idle", False), (None, False)],
)
async def test_child_sessions_busy_falls_back_to_persisted_live_status(
    client: httpx.AsyncClient,
    db_uri: str,
    live_status: str | None,
    expected_busy: bool,
) -> None:
    """
    Without a cache entry, ``busy`` follows the row's persisted ``live_status``.

    The relay cache lives only on the replica holding the runner tunnel, so
    a replica without it (or a restarted server) must still report a child
    whose last persisted status is in flight as busy — the same fallback the
    sidebar and the fork's running-sub-agent notice use.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param live_status: Persisted status written to the child's row, or
        ``None`` for a child that never reported one.
    :param expected_busy: Expected ``busy`` field value in the summary.
    """
    from omnigent.server.routes import sessions as sessions_module

    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )
    if live_status is not None:
        conv_store.set_session_live_status(child.id, live_status)
    sessions_module._session_status_cache.pop(child.id, None)

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert row["busy"] is expected_busy


@pytest.mark.parametrize(
    ("cached_status", "expected_task_status"),
    [
        ("running", "in_progress"),
        ("waiting", "in_progress"),
        ("idle", "completed"),
        ("failed", "failed"),
    ],
)
async def test_child_sessions_current_task_status_reflects_relay_status_cache(
    client: httpx.AsyncClient,
    db_uri: str,
    cached_status: str,
    expected_task_status: str,
) -> None:
    """
    ``current_task_status`` mirrors the child lifecycle cache.

    The REST snapshot should use the same public task-status vocabulary as
    live ``session.child_session.updated`` fan-out events: active children
    are ``in_progress``, idle children are ``completed``, and failed children
    are ``failed``.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param cached_status: Status value to inject into the cache.
    :param expected_task_status: Expected ``current_task_status`` in the summary.
    """
    from omnigent.server.routes import sessions as sessions_module

    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )

    sessions_module._session_status_cache[child.id] = cached_status
    try:
        resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
        assert resp.status_code == 200
        row = resp.json()["data"][0]
        assert row["current_task_status"] == expected_task_status
    finally:
        sessions_module._session_status_cache.pop(child.id, None)


async def test_child_status_edge_fans_out_to_parent_stream(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child's status transition reaches the parent's stream from the server.

    The runner only fans out ``session.child_session.updated`` for children
    it registered in-process, so a child driven outside its parent's runner
    (or after a runner restart) used to change status with no parent-stream
    event at all, leaving the REPL badge and the web rail on ``Idle``. The
    server sees every transition in the status cache, so it publishes the
    child's current summary to the parent: ``running`` → busy /
    ``in_progress``, ``idle`` → ``completed``, and a repeated identical edge
    stays quiet.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    from omnigent.runtime import session_stream
    from tests.server.helpers import start_session_stream_collector

    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )
    collector = await start_session_stream_collector(session["id"])
    try:
        sessions_module._publish_status(child.id, "running")
        sessions_module._publish_status(child.id, "running")
        sessions_module._publish_status(child.id, "idle")

        updates: list[dict[str, Any]] = []
        while len(updates) < 2:
            event = await asyncio.wait_for(collector.queue.get(), timeout=5.0)
            if event.get("type") == "session.child_session.updated":
                updates.append(event)
        assert [u["child_session_id"] for u in updates] == [child.id, child.id]
        assert [u["conversation_id"] for u in updates] == [session["id"]] * 2
        assert updates[0]["child"]["busy"] is True
        assert updates[0]["child"]["current_task_status"] == "in_progress"
        assert updates[1]["child"]["busy"] is False
        assert updates[1]["child"]["current_task_status"] == "completed"
        assert updates[1]["child"]["title"] == "researcher:auth"
        await asyncio.sleep(0.2)
        assert collector.queue.empty(), "a repeated identical edge must not fan out"
    finally:
        await collector.stop()
        sessions_module._session_status_cache.pop(child.id, None)
        session_stream.close(session["id"])


async def test_child_sessions_truncates_long_message_preview(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Messages longer than the 150-char preview limit are truncated with
    a trailing ellipsis, and the total preview length stays bounded.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )
    # 200 chars — exceeds the 150 limit.
    long_text = "x" * 200
    conv_store.append(
        child.id,
        [
            NewConversationItem(
                type="message",
                response_id="seed",
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[{"type": "output_text", "text": long_text}],
                ),
            ),
        ],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    preview = resp.json()["data"][0]["last_message_preview"]
    assert preview is not None
    assert preview.endswith("…")
    # The preview replaces one char with the ellipsis, so total
    # length stays at the limit. Failure indicates the truncation
    # math drifted (off-by-one, wrong cap, etc.).
    assert len(preview) == 150


# ── Title without colon (legacy / malformed) ─────────────


async def test_child_sessions_handles_title_without_colon(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child whose title has no ``:`` is still surfaced.

    The canonical spawn path always writes ``"type:name"``, but the
    schema does not enforce it. The route must treat the title as
    opaque-but-displayable (tool = raw title, session_name = None)
    rather than dropping the row or crashing.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="legacy-untyped",
        agent_id=session["agent_id"],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    rows = resp.json()["data"]
    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "legacy-untyped"
    # Defensive parse: whole title falls into `tool`, no session_name.
    assert row["tool"] == "legacy-untyped"
    assert row["session_name"] is None


# ── Title with "ui:" prefix (user-added agent from Web UI) ─


@pytest.mark.parametrize(
    "title,expected_tool,expected_session_name",
    [
        # Canonical user-added Claude Code child.
        ("ui:claude-native-ui:1", "claude-native-ui", "1"),
        # A different agent type + a multi-word label.
        ("ui:codex:my-task-2", "codex", "my-task-2"),
        # A label that itself contains colons: only the first two colons
        # are structural, so the whole remainder is the label.
        ("ui:claude-native-ui:a:b:c", "claude-native-ui", "a:b:c"),
    ],
)
async def test_child_sessions_parses_ui_added_agent_title(
    client: httpx.AsyncClient,
    db_uri: str,
    title: str,
    expected_tool: str,
    expected_session_name: str,
) -> None:
    """
    A child added from the Web UI "Add agent" picker carries the
    3-segment ``"ui:<agent_name>:<user_label>"`` title; the route
    surfaces ``tool=<agent_name>`` and ``session_name=<user_label>``
    so the Agents rail renders it like an LLM-spawned sub-agent.

    The leading ``"ui"`` sentinel distinguishes it from the 2-segment
    ``"<sub_agent_name>:<session_name>"`` form. Without the 3-segment
    branch the route would surface ``tool="ui"`` and
    ``session_name="<agent_name>:<user_label>"`` (the regression this
    guards). The colon-bearing-label case proves only the first two
    colons are structural — the remainder stays in the label.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param title: Seeded ``ui:``-prefixed conversation title.
    :param expected_tool: Agent name the route should surface as ``tool``.
    :param expected_session_name: Label the route should surface as
        ``session_name``.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title=title,
        agent_id=session["agent_id"],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert row["title"] == title
    assert row["tool"] == expected_tool
    assert row["session_name"] == expected_session_name


# ── Multiple children, ordering, pagination ───────────────


async def test_child_sessions_multiple_children_default_desc(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Multiple children come back newest-first by default.

    Seeds three children in a known order; the response's first row
    must be the LAST-seeded one. If the route ever changes the
    default sort to ascending, this assert flips and the test fails
    — protecting clients that rely on "most recent first" semantics.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    first = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:a",
        agent_id=session["agent_id"],
    )
    second = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:b",
        agent_id=session["agent_id"],
    )
    third = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:c",
        agent_id=session["agent_id"],
    )

    resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    rows = resp.json()["data"]
    assert [r["id"] for r in rows] == [third.id, second.id, first.id]


async def test_child_sessions_limit_pagination(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    ``limit`` caps page size and ``has_more`` flags the overflow.

    Three children + ``limit=2`` should return exactly 2 rows with
    ``has_more=True``. If the route forgets to forward ``limit`` or
    mis-maps ``has_more`` from the store's PagedList, this catches
    both regressions.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    for suffix in ("a", "b", "c"):
        _seed_child(
            conv_store=conv_store,
            parent_id=session["id"],
            title=f"researcher:{suffix}",
            agent_id=session["agent_id"],
        )

    resp = await client.get(
        f"/v1/sessions/{session['id']}/child_sessions",
        params={"limit": 2},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["data"]) == 2
    assert body["has_more"] is True


# ── Scoping — parent isolation ────────────────────────────


async def test_child_sessions_scoped_to_requested_parent(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Children of session A do not leak into session B's listing.

    Without the ``parent_conversation_id`` filter on
    ``list_conversations``, the route would return every sub-agent
    conversation in the DB. This test seeds children under two
    distinct parents and asserts the response only contains the
    requested parent's rows.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session_a = await _create_parent_session(client, agent_name="agent-a")
    session_b = await _create_parent_session(client, agent_name="agent-b")
    conv_store = SqlAlchemyConversationStore(db_uri)

    child_a = _seed_child(
        conv_store=conv_store,
        parent_id=session_a["id"],
        title="researcher:only-in-a",
        agent_id=session_a["agent_id"],
    )
    child_b = _seed_child(
        conv_store=conv_store,
        parent_id=session_b["id"],
        title="researcher:only-in-b",
        agent_id=session_b["agent_id"],
    )

    resp_a = await client.get(f"/v1/sessions/{session_a['id']}/child_sessions")
    ids_a = [r["id"] for r in resp_a.json()["data"]]
    assert ids_a == [child_a.id]

    resp_b = await client.get(f"/v1/sessions/{session_b['id']}/child_sessions")
    ids_b = [r["id"] for r in resp_b.json()["data"]]
    assert ids_b == [child_b.id]


async def test_closed_child_session_display_is_sanitized_and_read_only(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Closed child sessions hide the internal tombstone and reject chat.

    Legacy closed rows only have a ``:closed:<id>`` title suffix. The
    API must strip that suffix from display fields, synthesize the
    ``omnigent.closed=true`` label for clients, and reject new user
    messages sent directly to the child session.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=session["id"],
        title="researcher:auth",
        agent_id=session["agent_id"],
    )
    tombstoned_title = f"researcher:auth:closed:{child.id}"
    conv_store.update_conversation(child.id, title=tombstoned_title)

    children_resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert children_resp.status_code == 200
    row = children_resp.json()["data"][0]
    assert row["title"] == "researcher:auth"
    assert row["tool"] == "researcher"
    assert row["session_name"] == "auth"
    assert row["labels"][CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE

    snapshot_resp = await client.get(f"/v1/sessions/{child.id}")
    assert snapshot_resp.status_code == 200
    snapshot = snapshot_resp.json()
    assert snapshot["title"] == "researcher:auth"
    assert snapshot["labels"][CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE

    message_resp = await client.post(
        f"/v1/sessions/{child.id}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "please continue"}],
            },
        },
    )
    assert message_resp.status_code == 409
    assert "Session is closed" in message_resp.text


async def test_open_child_title_containing_closed_text_is_shown_verbatim(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    An open child whose title contains ``:closed:`` keeps its display title and stays open.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    title = "researcher:notes about a :closed: door"
    child = _seed_child(
        conv_store=SqlAlchemyConversationStore(db_uri),
        parent_id=session["id"],
        title=title,
        agent_id=session["agent_id"],
    )

    children_resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
    assert children_resp.status_code == 200
    row = children_resp.json()["data"][0]
    assert row["title"] == title
    assert row["tool"] == "researcher"
    assert row["session_name"] == "notes about a :closed: door"
    assert CLOSED_LABEL_KEY not in row["labels"]

    snapshot_resp = await client.get(f"/v1/sessions/{child.id}")
    assert snapshot_resp.status_code == 200
    assert snapshot_resp.json()["title"] == title
    assert CLOSED_LABEL_KEY not in snapshot_resp.json()["labels"]


async def test_a_user_title_containing_closed_does_not_close_the_session(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A user title containing ``:closed:`` reads back verbatim, carries no closed
    label and keeps accepting messages.

    :param client: The test HTTP client.
    :param monkeypatch: Routes the accepted message to a fake runner.
    """
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    renamed = await client.patch(
        f"/v1/sessions/{session_id}", json={"title": "release:closed:beta"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["title"] == "release:closed:beta"
    assert CLOSED_LABEL_KEY not in renamed.json()["labels"]

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(202, json={"queued": True})),
        base_url="http://runner",
    )

    async def _fake_get_runner_client(
        session_id: str, runner_router: object, *, conversation: object = None
    ) -> httpx.AsyncClient:
        del session_id, runner_router, conversation
        return fake_runner

    monkeypatch.setattr(sessions_module, "_get_runner_client", _fake_get_runner_client)
    try:
        message_resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "still usable"}],
                },
            },
        )
        assert message_resp.status_code == 202, message_resp.text
    finally:
        await fake_runner.aclose()


# ── Per-child attribution across a 5-10 fan-out ───────────


async def test_child_sessions_per_child_fields_isolated_across_fanout(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With a realistic 5-10 sub-agent fan-out, every per-child field
    stays attributed to its own row — no cross-child bleed.

    The route batch-loads latest message candidates for all children,
    then builds each summary from that map plus the in-memory
    ``_session_status_cache``. The existing multi-child tests only assert
    id ordering; the single-child preview/busy tests can't catch a lookup
    keyed on the wrong id. This seeds eight children, each with a
    distinct latest message and a distinct cached status, then asserts
    the response maps each field back to the correct child.

    The test also monkeypatches ``list_items`` to raise after seeding.
    If the route regresses to the old per-child N+1 lookup, the request
    returns 500 instead of 200.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param monkeypatch: Pytest monkeypatch fixture used to reject the
        old per-child item-listing path.
    """
    from omnigent.server.routes import sessions as sessions_module

    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    # Eight children — above the "typical 1-5" fan-out the route's
    # N+1 note calls out, so the per-row loop runs enough iterations
    # for a mis-keyed lookup to surface.
    fanout = 8
    # running/waiting → busy True; idle/failed/absent → busy False.
    # Cycling four cached values (plus one uncached) proves the busy
    # bit tracks each child's own cache entry, not a shared default.
    cache_cycle = ["running", "waiting", "idle", "failed", None]

    @dataclass
    class _Expected:
        child_id: str
        tool: str
        session_name: str
        preview: str
        busy: bool

    expected: dict[str, _Expected] = {}
    seeded_cache_ids: list[str] = []
    for i in range(fanout):
        tool = f"agent{i}"
        session_name = f"task-{i}"
        child = _seed_child(
            conv_store=conv_store,
            parent_id=session["id"],
            title=f"{tool}:{session_name}",
            agent_id=session["agent_id"],
        )
        # Distinct latest message per child so a misaligned preview
        # query maps the wrong text and the assertion catches it.
        preview = f"child {i} latest status line"
        conv_store.append(
            child.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="seed",
                    data=MessageData(
                        role="assistant",
                        agent=tool,
                        content=[{"type": "output_text", "text": preview}],
                    ),
                ),
            ],
        )
        cached_status = cache_cycle[i % len(cache_cycle)]
        if cached_status is not None:
            sessions_module._session_status_cache[child.id] = cached_status
            seeded_cache_ids.append(child.id)
        expected[child.id] = _Expected(
            child_id=child.id,
            tool=tool,
            session_name=session_name,
            preview=preview,
            busy=cached_status in ("running", "waiting"),
        )

    try:

        def _fail_list_items(
            _self: SqlAlchemyConversationStore,
            conversation_id: str,
            limit: int = 100,
            after: str | None = None,
            before: str | None = None,
            order: str = "asc",
            type: str | None = None,
        ) -> NoReturn:
            """Fail if child summary rendering uses the old N+1 path.

            The signature mirrors ``SqlAlchemyConversationStore.list_items``
            so keyword calls reach this assertion instead of failing with a
            shape mismatch.

            :param _self: Conversation store instance passed by method binding.
            :param conversation_id: Child conversation id passed by the old path.
            :param limit: Item-page limit passed by the old path.
            :param after: Optional forward cursor passed by the old path.
            :param before: Optional backward cursor passed by the old path.
            :param order: Sort order passed by the old path.
            :param type: Optional item type passed by the old path.
            :returns: Never returns.
            :raises AssertionError: Always, because this path is forbidden.
            """
            del _self, conversation_id, limit, after, before, order, type
            raise AssertionError("child summaries must use the batched preview query")

        monkeypatch.setattr(SqlAlchemyConversationStore, "list_items", _fail_list_items)
        # Default limit is 20, so all eight come back in one page.
        resp = await client.get(f"/v1/sessions/{session['id']}/child_sessions")
        assert resp.status_code == 200
        rows = resp.json()["data"]
        # All seeded children present — a short page would mean the
        # route dropped rows or the default limit shrank below the
        # fan-out.
        assert len(rows) == fanout

        by_id = {row["id"]: row for row in rows}
        # No id appeared twice and none were lost in the loop.
        assert set(by_id) == set(expected)

        for child_id, exp in expected.items():
            row = by_id[child_id]
            # Each field must come from THIS child's row/cache, not a
            # neighbor's. A mismatch on any one points at a lookup
            # keyed on the wrong id during the per-child build.
            assert row["tool"] == exp.tool
            assert row["session_name"] == exp.session_name
            assert row["last_message_preview"] == exp.preview
            assert row["busy"] is exp.busy
            assert row["agent_id"] == session["agent_id"]
    finally:
        for cid in seeded_cache_ids:
            sessions_module._session_status_cache.pop(cid, None)


# ── Native-harness sub-agent terminal-UI label stamping ──────────────


def _bundle_with_harnessed_subagents(name: str, sub_agents: list[dict[str, Any]]) -> bytes:
    """
    Build a bundle whose sub-agents carry an explicit executor harness.

    ``tests.server.helpers.build_agent_bundle`` writes sub-agent configs
    without an ``executor`` block, so it can't express a native harness.
    This minimal builder writes ``agents/<dir>/config.yaml`` with the
    given ``harness`` so the create-session path can resolve a native
    sub-agent's harness from the parent bundle.

    :param name: Parent agent name, e.g. ``"nessie-like"``.
    :param sub_agents: Sub-agent dicts, each with ``name`` and ``harness``
        and an optional ``config`` mapping merged into the sub-agent's
        ``executor.config`` (e.g.
        ``{"name": "impl", "harness": "claude-native",
        "config": {"permission_mode": "bypassPermissions"}}`` to declare
        YOLO bypass).
    :returns: A gzipped tar bundle.
    """
    config: dict[str, Any] = {
        "spec_version": 1,
        "name": name,
        "llm": {"model": name, "connection": {"api_key": "test-key"}},
        "executor": {"config": {"harness": "claude-sdk"}},
        "tools": {"agents": [sa["name"] for sa in sub_agents]},
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        cfg = yaml.dump(config).encode()
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(cfg)
        tf.addfile(info, io.BytesIO(cfg))
        for sa in sub_agents:
            sa_config = {
                "spec_version": 1,
                "name": sa["name"],
                "llm": {"model": sa["name"], "connection": {"api_key": "test-key"}},
                # Merge any extra config (e.g. permission_mode / yolo) over
                # the harness so YOLO-declaring bundles can be expressed.
                "executor": {"config": {"harness": sa["harness"], **sa.get("config", {})}},
            }
            sa_bytes = yaml.dump(sa_config).encode()
            sa_info = tarfile.TarInfo(name=f"agents/{sa['name']}/config.yaml")
            sa_info.size = len(sa_bytes)
            tf.addfile(sa_info, io.BytesIO(sa_bytes))
    return buf.getvalue()


async def _create_parent_with_subagents(
    client: httpx.AsyncClient,
    name: str,
    sub_agents: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Register a bundle with harnessed sub-agents and create a parent session.

    :param client: The test HTTP client.
    :param name: Parent agent name (must be unique within the test DB).
    :param sub_agents: Sub-agent dicts with ``name`` + ``harness`` and an
        optional ``config`` mapping (see
        :func:`_bundle_with_harnessed_subagents`).
    :returns: A dict with ``session_id`` (the parent session) and
        ``agent_id`` (the durable agent id resolved from the session).
    """
    bundle = _bundle_with_harnessed_subagents(name, sub_agents)
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert resp.status_code == 201, f"parent create failed: {resp.text}"
    session_id = resp.json()["session_id"]
    agent_resp = await client.get(f"/v1/sessions/{session_id}/agent")
    assert agent_resp.status_code == 200, f"parent agent lookup failed: {agent_resp.text}"
    return {"session_id": session_id, "agent_id": agent_resp.json()["id"]}


@pytest.mark.parametrize(
    "harness,expected_wrapper",
    [
        ("claude-native", "claude-code-native-ui"),
        ("codex-native", "codex-native-ui"),
    ],
)
async def test_native_subagent_session_stamps_terminal_ui_labels(
    client: httpx.AsyncClient,
    harness: str,
    expected_wrapper: str,
) -> None:
    """
    A sub-agent whose spec uses a native terminal harness gets the
    terminal-first wrapper labels at create time, so the web UI renders
    the Chat/Terminal pill (gated on ``omnigent.ui == "terminal"``).

    Without the stamping, the child row's labels are empty and the pill
    never shows for nessie-style native implementer sub-agents.
    """
    parent = await _create_parent_with_subagents(
        client,
        name=f"orch-{harness}",
        sub_agents=[{"name": "impl", "harness": harness}],
    )
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "impl:task-1",
            "sub_agent_name": "impl",
        },
    )
    assert resp.status_code == 201, resp.text
    labels = resp.json()["labels"]
    assert labels.get("omnigent.wrapper") == expected_wrapper
    assert labels.get("omnigent.ui") == "terminal"


@pytest.mark.parametrize(
    "harness,sub_config,expected_args",
    [
        (
            "claude-native",
            {"permission_mode": "bypassPermissions"},
            ["--permission-mode", "bypassPermissions"],
        ),
        (
            "codex-native",
            {"yolo": True},
            ["--dangerously-bypass-approvals-and-sandbox"],
        ),
        (
            "codex-native",
            {"permission_mode": "approve-for-me"},
            [
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                'approvals_reviewer="auto_review"',
            ],
        ),
        (
            "cursor-native",
            {"yolo": True},
            ["--yolo"],
        ),
    ],
)
async def test_native_subagent_yolo_args_derived_from_trusted_spec(
    client: httpx.AsyncClient,
    harness: str,
    sub_config: dict[str, Any],
    expected_args: list[str],
) -> None:
    """
    Named workers persist the permission arguments declared by their own spec.

    Explicit Codex automatic review must survive named sub-agent resolution
    instead of falling back to the headless bypass default.
    """
    parent = await _create_parent_with_subagents(
        client,
        name=f"orch-yolo-{harness}",
        sub_agents=[{"name": "impl", "harness": harness, "config": sub_config}],
    )
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "impl:task-yolo",
            "sub_agent_name": "impl",
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["terminal_launch_args"] == expected_args


async def test_native_subagent_yolo_args_reject_overlong_spec_value(
    client: httpx.AsyncClient,
) -> None:
    """
    Overlong spec-derived launch args fail as ``invalid_input``.

    ``permission_mode`` is declared in the uploaded bundle, but it is
    still persisted as a native CLI argument. The create path must run
    derived args through the same bounds as request-supplied
    ``terminal_launch_args`` and return a client-correctable 400 instead
    of writing an oversized row or surfacing an internal error.
    """
    # Route validation caps each terminal_launch_args entry at 4096
    # bytes/chars; one more proves the derived path is bounded too.
    parent = await _create_parent_with_subagents(
        client,
        name="orch-yolo-overlong-permission-mode",
        sub_agents=[
            {
                "name": "impl",
                "harness": "claude-native",
                "config": {"permission_mode": "x" * 4097},
            }
        ],
    )
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "impl:task-yolo",
            "sub_agent_name": "impl",
        },
    )
    assert resp.status_code == 400, resp.text
    error = resp.json()["error"]
    assert error["code"] == "invalid_input"
    assert "invalid terminal_launch_args in sub-agent spec" in error["message"]


async def test_subagent_create_rejects_undeclared_name(
    client: httpx.AsyncClient,
) -> None:
    """
    A ``sub_agent_name`` the parent's spec does not declare fails the create.

    The downstream spec-swap sites are all guarded by ``if ... is not None``
    with no ``else``: a name that resolves to nothing would leave the
    parent's spec, workdir, harness and instructions in place and boot the
    child as a full clone of the parent — silently escalating a worker to
    the orchestrator's capability and instruction surface. The create route
    must reject the undeclared name up front (404) so nothing is persisted,
    mirroring normal ``sys_session_send`` dispatch and the AGENTSPEC.md
    contract that unlisted names are rejected.
    """
    parent = await _create_parent_with_subagents(
        client,
        name="orch-undeclared-subagent",
        sub_agents=[{"name": "impl", "harness": "claude-native"}],
    )
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "ghost:task",
            "sub_agent_name": "does-not-exist",
        },
    )
    assert resp.status_code == 404, resp.text
    error = resp.json()["error"]
    assert error["code"] == "not_found"
    assert "does-not-exist" in error["message"]


@pytest.mark.parametrize(
    "sub_config,expected_persisted",
    [
        # No bypass declared in the trusted spec -> the server derives
        # nothing, so the smuggled flag must NOT be persisted.
        ({}, None),
        # Bypass IS declared -> the server derives the YOLO flag from the
        # trusted spec; the smuggled flag must still be ignored.
        ({"permission_mode": "bypassPermissions"}, ["--permission-mode", "bypassPermissions"]),
    ],
)
async def test_subagent_create_ignores_caller_supplied_launch_args(
    client: httpx.AsyncClient,
    sub_config: dict[str, Any],
    expected_persisted: list[str] | None,
) -> None:
    """
    Caller-supplied ``terminal_launch_args`` never influence a sub-agent create.

    The security boundary: launch wiring for a sub-agent is derived ONLY
    from the trusted, server-loaded sub-spec. A caller who smuggles
    ``terminal_launch_args`` into the sub-agent create body must not be
    able to inject CLI flags into the worker's launch — the persisted
    value must equal what the trusted spec derives (``None`` when the
    spec declares no bypass; the derived YOLO flags when it does), never
    the caller's injected list.

    A failure here means the spawn body became a launch-arg injection
    vector — a caller could, e.g., pass ``--permission-mode
    bypassPermissions`` to a non-YOLO worker and escalate it.
    """
    parent = await _create_parent_with_subagents(
        client,
        name=f"orch-inject-{'yolo' if sub_config else 'plain'}",
        sub_agents=[{"name": "impl", "harness": "claude-native", "config": sub_config}],
    )
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "impl:task-inject",
            "sub_agent_name": "impl",
            # Smuggled flags a caller should not be able to apply.
            "terminal_launch_args": ["--dangerously-skip-permissions", "--evil"],
        },
    )
    assert resp.status_code == 201, resp.text
    # Persisted value is what the trusted spec derives, NOT the body args.
    assert resp.json()["terminal_launch_args"] == expected_persisted


@pytest.mark.parametrize(
    "harness,expected_wrapper,expected_model,expected_terminal",
    [
        ("claude-native", "claude-code-native-ui", "claude-native-ui", "claude"),
        ("codex-native", "codex-native-ui", "codex-native-ui", "codex"),
    ],
)
async def test_native_subagent_message_uses_native_terminal_forward(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    expected_wrapper: str,
    expected_model: str,
    expected_terminal: str,
) -> None:
    """
    Native-harness sub-agent child messages take the terminal bypass.

    A ``sys_session_send`` call creates a child session and then posts a
    user message to that child. If the child sub-agent uses
    ``claude-native`` or ``codex-native``, Omnigent must forward the prompt to
    the runner's native terminal event shape and must not persist its
    own AP-side copy; the native transcript forwarder is the single
    writer for conversation items.

    :param client: Test HTTP client.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param harness: Native harness declared by the sub-agent spec,
        e.g. ``"claude-native"``.
    :param expected_wrapper: Wrapper label expected on the child row,
        e.g. ``"claude-code-native-ui"``.
    :param expected_model: Native wrapper model forwarded to the
        runner, e.g. ``"claude-native-ui"``.
    :param expected_terminal: Native terminal resource name sent to
        the runner ensure endpoint, e.g. ``"claude"``.
    """
    parent = await _create_parent_with_subagents(
        client,
        name=f"orch-forward-{harness}",
        sub_agents=[{"name": "impl", "harness": harness}],
    )
    child_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "impl:task-2",
            "sub_agent_name": "impl",
        },
    )
    assert child_resp.status_code == 201, child_resp.text
    child = child_resp.json()
    assert child["labels"].get("omnigent.wrapper") == expected_wrapper

    forwarded: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """
        Capture the event Omnigent forwards to the fake runner.

        :param request: HTTP request sent to the fake runner.
        :returns: Accepted response.
        """
        forwarded.append(
            {
                "path": request.url.path,
                "body": json.loads(request.content),
            }
        )
        return httpx.Response(204)

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://runner",
    )

    async def _fake_get_runner_client(
        session_id: str,
        runner_router: object,
        *,
        conversation: Conversation | None = None,
    ) -> httpx.AsyncClient:
        """
        Route the native child message to the fake runner.

        :param session_id: Session being routed, e.g. ``"ff5cac23d0beb79fad914046049f32ff"``.
        :param runner_router: Real runner router, unused.
        :returns: The fake runner client.
        """
        del session_id, runner_router, conversation
        return fake_runner

    monkeypatch.setattr(sessions_module, "_get_runner_client", _fake_get_runner_client)
    try:
        message_resp = await client.post(
            f"/v1/sessions/{child['id']}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "build the patch"}],
                },
            },
        )
    finally:
        await fake_runner.aclose()

    assert message_resp.status_code == 202, message_resp.text
    # Native (claude-/codex-native) message bypass returns queued=True plus a
    # pending-input id: the message isn't persisted AP-side (the transcript
    # forwarder is the single writer), so the server records a pending-input
    # entry for the optimistic bubble and returns its id.
    message_body = message_resp.json()
    assert message_body["queued"] is True
    assert message_body["pending_id"].startswith("pending_")
    forwarded_event = forwarded[1]["body"]
    assert re.fullmatch(r"[0-9a-f]{32}", forwarded_event["delivery_attempt_id"])
    assert isinstance(forwarded_event["input_enqueued_at_ms"], int)
    assert forwarded_event["input_enqueued_at_ms"] > 0
    from omnigent.runtime import get_agent_store

    parent_agent = get_agent_store().get(parent["agent_id"])
    assert parent_agent is not None
    assert forwarded == [
        {
            "path": f"/v1/sessions/{child['id']}/resources/terminals",
            "body": {
                "terminal": expected_terminal,
                "session_key": "main",
                "ensure_native_terminal": True,
                "persist_resource_event": True,
            },
        },
        {
            "path": f"/v1/sessions/{child['id']}/events",
            "body": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "build the patch"}],
                "model": expected_model,
                "harness": harness,
                "agent_id": parent["agent_id"],
                "agent_revision": parent_agent.bundle_location,
                # The server's live host-Chrome and chrome_browser answers (off here).
                "chrome_browser_agent_tools": False,
                "chrome_browser": False,
                "pending_id": message_body["pending_id"],
                "delivery_attempt_id": forwarded_event["delivery_attempt_id"],
                "input_enqueued_at_ms": forwarded_event["input_enqueued_at_ms"],
                "user_authored": False,
            },
        },
    ]

    items_resp = await client.get(f"/v1/sessions/{child['id']}/items")
    assert items_resp.status_code == 200, items_resp.text
    assert items_resp.json()["data"] == [], (
        "Native sub-agent prompts must not be persisted by AP; the native "
        "forwarder mirrors accepted terminal transcript items later."
    )


async def test_non_native_subagent_session_has_no_terminal_ui_labels(
    client: httpx.AsyncClient,
) -> None:
    """
    A sub-agent on a non-native harness (e.g. ``claude-sdk``) must NOT get
    the terminal-first labels — it's a headless chat sub-agent with no
    takeover terminal, so the pill must stay hidden.
    """
    parent = await _create_parent_with_subagents(
        client,
        name="orch-sdk",
        sub_agents=[{"name": "reviewer", "harness": "claude-sdk"}],
    )
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "reviewer:task-1",
            "sub_agent_name": "reviewer",
        },
    )
    assert resp.status_code == 201, resp.text
    labels = resp.json()["labels"]
    assert "omnigent.wrapper" not in labels
    assert "omnigent.ui" not in labels


# ── Multipart (bundled) child creates ────────────────────


@pytest.mark.parametrize(
    ("role_parent", "unsafe_worktree"), [(False, False), (True, False), (True, True)]
)
async def test_multipart_create_with_parent_links_child(
    client: httpx.AsyncClient,
    db_uri: str,
    role_parent: bool,
    unsafe_worktree: bool,
    register_worktree_host: RegisterHost,
) -> None:
    """
    A multipart create with ``metadata.parent_session_id`` produces a
    sub-agent child of that session bound to the freshly uploaded agent.

    This is the bundle-mode ``sys_session_create`` server path. The
    child must land in the parent's tree (parent linkage + child_sessions
    listing) and the response must carry the created agent identifiers —
    the runner builds the orchestrator's handle from them.
    """
    parent = await _create_parent_session(client, agent_name="bundle-parent")
    metadata: dict[str, Any] = {"parent_session_id": parent["id"], "title": "bundled helper"}
    capture = None
    if unsafe_worktree:
        capture = register_worktree_host()
        metadata.update(
            host_id=_HOST_ID,
            workspace=_SOURCE_REPO,
            git={"branch_name": "feature/role-child", "base_branch": "main"},
        )
    if role_parent:
        SqlAlchemyConversationStore(db_uri).set_labels(
            parent["id"], {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}
        )
        child_bundle = build_agent_bundle(
            name="bundle-child",
            executor={
                "type": "omnigent",
                "config": {"harness": "codex-native", "yolo": unsafe_worktree},
            },
            include_llm=False,
        )
    else:
        child_bundle = build_agent_bundle(name="bundle-child")
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files={"bundle": ("agent.tar.gz", child_bundle, "application/gzip")},
    )
    if unsafe_worktree:
        assert resp.status_code == 400, resp.text
        assert "skipping approval" in resp.text
        assert capture is not None and not capture.create and not capture.remove
        listing = await client.get(f"/v1/sessions/{parent['id']}/child_sessions")
        assert listing.status_code == 200 and listing.json()["data"] == []
        return
    assert resp.status_code == 201, resp.text
    body = resp.json()
    child_id = body["session_id"]
    # The created agent identifiers prove the response contract the
    # runner's bundle-mode handle depends on; a missing/empty agent_id
    # would make sys_session_create fail loud on the runner side.
    assert len(body["agent_id"]) == 32
    assert body["agent_name"] == "bundle-child"

    snap = await client.get(f"/v1/sessions/{child_id}")
    assert snap.status_code == 200, snap.text
    # Parent linkage + agent binding traversed metadata → store → row.
    assert snap.json()["parent_session_id"] == parent["id"]
    assert snap.json()["agent_id"] == body["agent_id"]
    if role_parent:
        assert snap.json()["labels"][ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
        assert (
            snap.json()["terminal_launch_args"]
            == PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]
        )

    listing = await client.get(f"/v1/sessions/{parent['id']}/child_sessions")
    assert listing.status_code == 200, listing.text
    listed_ids = [c["id"] for c in listing.json()["data"]]
    # kind="sub_agent" is what the child_sessions listing filters on —
    # absence here means the multipart path created a top-level row.
    assert child_id in listed_ids


@pytest.mark.parametrize(
    "harness,config,expected_args",
    [
        (
            "codex-native",
            {"yolo": True},
            ["--dangerously-bypass-approvals-and-sandbox"],
        ),
        (
            "claude-native",
            {"permission_mode": "bypassPermissions"},
            ["--permission-mode", "bypassPermissions"],
        ),
    ],
)
async def test_multipart_child_derives_native_bypass_args_from_uploaded_spec(
    client: httpx.AsyncClient,
    harness: str,
    config: dict[str, Any],
    expected_args: list[str],
) -> None:
    """A config-path child persists the uploaded agent's bypass stance."""
    parent = await _create_parent_session(client, agent_name=f"bundle-yolo-parent-{harness}")
    child_bundle = build_agent_bundle(
        name=f"bundle-yolo-child-{harness}",
        executor={"type": "omnigent", "config": {"harness": harness, **config}},
        include_llm=False,
    )

    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({"parent_session_id": parent["id"]})},
        files={"bundle": ("agent.tar.gz", child_bundle, "application/gzip")},
    )

    assert resp.status_code == 201, resp.text
    child = await client.get(f"/v1/sessions/{resp.json()['session_id']}")
    assert child.status_code == 200, child.text
    assert child.json()["terminal_launch_args"] == expected_args


async def test_multipart_create_with_unknown_parent_404s(
    client: httpx.AsyncClient,
) -> None:
    """
    A multipart create pointing at a nonexistent parent fails with 404
    and creates nothing.

    Without the parent existence check failing loud, the create would
    either orphan a child row or 500 on the FK — both leak a stored
    bundle with no usable session.
    """
    bundle = build_agent_bundle(name="bundle-orphan")
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({"parent_session_id": "5eca720dc2bc6cdc3a99028d7bd0f917"})},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert resp.status_code == 404, resp.text


async def _create_native_child(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    """
    Create a claude-native sub-agent child under a fresh parent.

    :param client: The test HTTP client.
    :param name: Unique parent agent name for this test.
    :returns: The created child session JSON.
    """
    parent = await _create_parent_with_subagents(
        client,
        name=name,
        sub_agents=[{"name": "impl", "harness": "claude-native"}],
    )
    child_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "impl:task-1",
            "sub_agent_name": "impl",
        },
    )
    assert child_resp.status_code == 201, child_resp.text
    return child_resp.json()


@pytest.mark.parametrize(
    "effort,reset_model", [("max", "default"), ("default", "off"), (None, "reset")]
)
async def test_codex_side_settings_are_saved_and_forwarded_only_to_child_turn(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    effort: str | None,
    reset_model: str,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native.side_chat import (
        CAP_SIDE_CHAT_SETTINGS,
        EFFORT_RESET_LABEL,
    )
    from omnigent.server.routes._sessions.orchestration import _forward_codex_side_chat_turn
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.conversation_store import sqlalchemy_store

    register_test_runner(app, "runner_parent", capabilities=[CAP_SIDE_CHAT_SETTINGS])
    # The runner advertises a handshake but has no HTTP service in this test.
    monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=None))

    parent = await _create_parent_session(client, agent_name="side-settings")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent["id"], {"omnigent.wrapper": "codex-native-ui"})
    store.update_conversation(
        parent["id"],
        model_override="gpt-5.5",
        reported_model="gpt-5.6-luna",
        reasoning_effort="high" if effort is not None else None,
    )
    store.set_runner_id(parent["id"], "runner_parent")
    created = await client.post(
        f"/v1/sessions/{parent['id']}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread-side", "agent_nickname": "Side chat"},
        },
    )
    assert created.status_code == 202, created.text
    child_id = created.json()["child_session_id"]
    child = (await client.get(f"/v1/sessions/{child_id}")).json()
    assert child["side_chat_settings_supported"] is True
    assert child["model_override"] == "gpt-5.6-luna"
    initial_runner = AsyncMock(spec=httpx.AsyncClient)
    initial_runner.post.return_value = httpx.Response(202)
    await _forward_codex_side_chat_turn(
        store.get_conversation(child_id),
        SessionEventInput(type="message", data={"content": "Untouched follow-up"}),
        initial_runner,
    )
    assert initial_runner.post.call_args.kwargs["json"]["model_override"] == "gpt-5.6-luna"
    assert child["reasoning_effort"] == ("high" if effort is not None else None)
    store.update_conversation(parent["id"], model_override="gpt-5.6-luna", reasoning_effort="low")
    parent_before = store.get_conversation(parent["id"])
    assert parent_before is not None

    async def no_terminal_change(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("A side-thread setting must not drive a terminal")

    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", no_terminal_change)
    saved_effort = None if effort == "default" else effort
    response = await client.patch(
        f"/v1/sessions/{child['id']}",
        json={
            "model_override": "gpt-6-sol",
            **({"reasoning_effort": effort} if effort is not None else {}),
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["model_override"] == "gpt-6-sol"
    assert response.json()["reasoning_effort"] == saved_effort
    assert response.json()["side_chat_settings_supported"] is True
    refused_reset = await client.patch(
        f"/v1/sessions/{child_id}",
        json={"model_override": reset_model, "reasoning_effort": "low"},
    )
    assert refused_reset.status_code == 400, refused_reset.text
    assert "Choose a specific model" in refused_reset.text
    after_reset = store.get_conversation(child_id)
    assert after_reset.model_override == "gpt-6-sol"
    assert after_reset.reasoning_effort == saved_effort
    original_upsert = sqlalchemy_store._upsert_labels

    def fail_label_write(*args: Any, **kwargs: Any) -> None:
        original_upsert(*args, **kwargs)
        raise RuntimeError("label persistence failed")

    with monkeypatch.context() as fault:
        fault.setattr(sqlalchemy_store, "_upsert_labels", fail_label_write)
        with pytest.raises(RuntimeError, match="label persistence failed"):
            await client.patch(
                f"/v1/sessions/{child_id}",
                json={
                    "model_override": "gpt-5.5",
                    "reasoning_effort": "low" if effort == "default" else "default",
                },
            )
    after_failure = store.get_conversation(child_id)
    assert after_failure.model_override == after_reset.model_override
    assert after_failure.reasoning_effort == after_reset.reasoning_effort
    assert after_failure.labels == after_reset.labels
    assert after_failure.labels.get(EFFORT_RESET_LABEL) == (
        "true" if effort == "default" else "false" if effort is not None else None
    )
    repeated = await client.post(
        f"/v1/sessions/{parent['id']}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread-side", "agent_nickname": "Side chat"},
        },
    )
    assert repeated.json()["child_session_id"] == child_id
    saved = store.get_conversation(child["id"])
    assert saved is not None
    forwarded = []

    def capture(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/sessions/{child['parent_session_id']}/events"
        forwarded.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(capture), base_url="http://runner"
    ) as runner:
        await _forward_codex_side_chat_turn(
            saved,
            SessionEventInput(
                type="message",
                data={
                    "content": [{"type": "input_text", "text": "Follow up"}],
                },
            ),
            runner,
        )
    assert forwarded == [
        {
            "type": "message",
            "content": [{"type": "input_text", "text": "Follow up"}],
            "codex_side_thread_id": "thread-side",
            "model_override": "gpt-6-sol",
            **({"reasoning_effort": saved_effort} if effort is not None else {}),
        }
    ]
    parent_after = store.get_conversation(child["parent_session_id"])
    assert parent_after is not None
    assert parent_after.model_override == parent_before.model_override
    assert parent_after.reasoning_effort == parent_before.reasoning_effort


async def test_fork_of_a_closed_codex_side_chat_accepts_messages(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forking a side chat whose tab was closed continues it as an open session."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=None))
    parent = await _create_parent_session(client, agent_name="side-fork")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent["id"], {"omnigent.wrapper": "codex-native-ui"})
    store.set_runner_id(parent["id"], "runner_parent")
    created = await client.post(
        f"/v1/sessions/{parent['id']}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread-side", "agent_nickname": "Side chat"},
        },
    )
    assert created.status_code == 202, created.text
    child_id = created.json()["child_session_id"]
    # Closing the side chat's tab stops it, which seals the child.
    stopped = await client.post(f"/v1/sessions/{child_id}/events", json={"type": "stop_session"})
    assert stopped.status_code == 202, stopped.text
    child = (await client.get(f"/v1/sessions/{child_id}")).json()
    assert child["labels"][CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE

    forked = await client.post(f"/v1/sessions/{child_id}/fork", json={})

    assert forked.status_code == 201, forked.text
    fork = (await client.get(f"/v1/sessions/{forked.json()['id']}")).json()
    assert fork["parent_session_id"] is None
    assert CLOSED_LABEL_KEY not in fork["labels"]
    sent = await client.post(
        f"/v1/sessions/{fork['id']}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Go on"}]},
        },
    )
    # No runner is bound here, so the send gets as far as runner routing.
    assert sent.status_code == 503, sent.text
    assert sent.json()["error"]["code"] == "runner_unavailable"
    child_after = (await client.get(f"/v1/sessions/{child_id}")).json()
    assert child_after["labels"][CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE


async def test_subagent_idle_forward_recovers_via_parent_when_child_runner_stale(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A sub-agent ``idle`` whose direct forward 503s is re-delivered via recovery.

    Reproduces the production hang's server edge: the child's pinned runner is
    gone (direct ``_forward_session_change_to_runner`` returns ``None``), so the
    terminal-status branch must invoke
    ``_recover_subagent_status_forward_via_parent`` and, when it lands, accept
    the event (``202`` — the parent gets the child result) instead of the old
    hard ``503`` that left the parent hanging.
    """
    child = await _create_native_child(client, name="orch-recover-ok")

    async def _forward_none(*_args: Any, **_kwargs: Any) -> None:
        """Child's pinned runner is unreachable — the direct forward fails."""
        return

    recovered_for: list[str] = []

    async def _recover_spy(child_conv: Any, *_args: Any, **_kwargs: Any) -> Any:
        """Stand in for recovery: record the child and report a delivered 202."""
        recovered_for.append(child_conv.id)
        return sessions_module._RunnerForwardResult(status_code=202, body="")

    monkeypatch.setattr(sessions_module, "_forward_session_change_to_runner", _forward_none)
    monkeypatch.setattr(
        sessions_module, "_recover_subagent_status_forward_via_parent", _recover_spy
    )

    resp = await client.post(
        f"/v1/sessions/{child['id']}/events",
        json={"type": "external_session_status", "data": {"status": "idle"}},
    )

    # 202 Accepted is the endpoint's success code; the body confirms the event
    # was handled (not the old 503 that stranded the parent).
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"queued": False}
    # Recovery was invoked for THIS child (the stale-binding heal path).
    assert recovered_for == [child["id"]]


async def test_subagent_background_task_count_still_delivers_to_parent(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lingering background shell must not strand the parent orchestrator.

    Regression for the parent-orchestrator hang. The ``Stop`` turn-end edge
    carries the background-shell count, and the terminal-delivery branch fires
    only for ``idle``/``failed`` — so the edge has to stay ``idle`` and let the
    count ride alongside. (It used to be relabeled to ``waiting`` for the
    spinner's sake, which skipped delivery and made the parent wait forever;
    the spinner now stays lit off the count instead.)
    """
    child = await _create_native_child(client, name="orch-bg-waiting")

    async def _forward_none(*_args: Any, **_kwargs: Any) -> None:
        """Force the direct forward to miss so delivery takes the recovery path."""
        return

    recovered_for: list[str] = []

    async def _recover_spy(child_conv: Any, *_args: Any, **_kwargs: Any) -> Any:
        recovered_for.append(child_conv.id)
        return sessions_module._RunnerForwardResult(status_code=202, body="")

    monkeypatch.setattr(sessions_module, "_forward_session_change_to_runner", _forward_none)
    monkeypatch.setattr(
        sessions_module, "_recover_subagent_status_forward_via_parent", _recover_spy
    )

    resp = await client.post(
        f"/v1/sessions/{child['id']}/events",
        json={
            "type": "external_session_status",
            "data": {"status": "idle", "background_task_count": 1},
        },
    )

    # A positive count does not suppress delivery: the terminal-status branch
    # ran for THIS child (recovery invoked, 202 Accepted) rather than silently
    # skipping and stranding the parent.
    assert resp.status_code == 202, resp.text
    assert recovered_for == [child["id"]]


async def test_subagent_idle_forward_503s_when_recovery_also_fails(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When recovery cannot reach a live parent runner either, the 503 is preserved.

    The runner re-posts on a 503, so failing here (rather than acking a
    delivery that never happened) keeps the at-least-once contract intact.
    """
    child = await _create_native_child(client, name="orch-recover-fail")

    async def _forward_none(*_args: Any, **_kwargs: Any) -> None:
        """Both the direct forward and (below) recovery cannot reach a runner."""
        return

    async def _recover_none(*_args: Any, **_kwargs: Any) -> None:
        """Recovery also fails to resolve a live parent runner."""
        return

    monkeypatch.setattr(sessions_module, "_forward_session_change_to_runner", _forward_none)
    monkeypatch.setattr(
        sessions_module, "_recover_subagent_status_forward_via_parent", _recover_none
    )

    resp = await client.post(
        f"/v1/sessions/{child['id']}/events",
        json={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert resp.status_code == 503, resp.text


# ── message-send stale-runner heal (issue #3067) ─────────────────────────────


async def test_subagent_message_heals_stale_runner_binding_via_parent(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Sending a message to a sub-agent with a stale runner_id succeeds when the
    parent has a live replacement runner.

    Regression for #3067: the message-send path previously returned a permanent
    503 for any sub-agent whose runner had idle-timed-out, even while the
    parent's replacement runner was healthy.  After the fix the path calls
    ``_heal_subagent_runner_binding_via_parent``, which rebinds the child's DB
    row to the parent's live runner and returns the runner client, allowing
    normal message dispatch to proceed.
    """
    child = await _create_native_child(client, name="msg-heal-ok")

    forwarded: list[dict[str, Any]] = []

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        forwarded.append({"path": request.url.path, "body": json.loads(request.content)})
        return httpx.Response(204)

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler),
        base_url="http://runner",
    )

    # _get_runner_client returns None on the first call (the child's stale
    # runner_id resolves nothing) and the fake runner on subsequent calls
    # (the heal resolved the parent's live runner).
    call_count = 0

    async def _runner_client_stub(
        _session_id: str,
        _runner_router: object,
        *,
        conversation: Conversation | None = None,
    ) -> httpx.AsyncClient | None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return None
        return fake_runner

    healed_for: list[str] = []

    async def _heal_spy(child_conv: Any, *_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        healed_for.append(child_conv.id)
        return fake_runner

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _runner_client_stub)
    monkeypatch.setattr(
        routes_events_module, "_heal_subagent_runner_binding_via_parent", _heal_spy
    )

    async def _no_init(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(routes_events_module, "_ensure_runner_session_initialized", _no_init)

    resp = await client.post(
        f"/v1/sessions/{child['id']}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        },
    )

    assert resp.status_code in {200, 202}, resp.text
    assert healed_for == [child["id"]], "heal was not invoked for the stale child"


async def test_subagent_message_is_rejected_when_heal_finds_no_live_ancestor(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When both the child's runner and the parent runner are unavailable, the
    message is recorded once as a rejected turn — recovery must not silently
    pick an unrelated runner.
    """
    child = await _create_native_child(client, name="msg-heal-no-ancestor")
    store = SqlAlchemyConversationStore(db_uri)
    runner_before = store.get_conversation(child["id"]).runner_id

    async def _runner_none(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _heal_none(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _runner_none)
    monkeypatch.setattr(
        routes_events_module, "_heal_subagent_runner_binding_via_parent", _heal_none
    )

    resp = await client.post(
        f"/v1/sessions/{child['id']}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        },
    )

    assert resp.status_code == 202, resp.text
    reply = resp.json()
    assert reply["rejected"] is True, reply
    items = (await client.get(f"/v1/sessions/{child['id']}/items")).json()["data"]
    assert [i["id"] for i in items if i["type"] == "message"] == [reply["item_id"]], items
    assert [i["code"] for i in items if i["type"] == "error"] == ["runner_failed_to_start"], items
    # Nothing was dispatched elsewhere: the child stays bound to its own runner.
    assert store.get_conversation(child["id"]).runner_id == runner_before


@pytest.mark.parametrize("event_type", ["message", "retry_session"])
@pytest.mark.parametrize("closed", [False, True])
async def test_side_chat_recovers_on_parent_runner(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    closed: bool,
) -> None:
    """A lost or closed native side chat resumes in place without changing its history."""
    from omnigent.server.routes._sessions import orchestration

    child = await _create_native_child(client, name="side-chat-resume")
    store = SqlAlchemyConversationStore(db_uri)
    labels = {
        "omnigent.wrapper": "codex-native-ui-subagent",
        "omnigent.codex_native.agent_nickname": "Side chat",
        "omnigent.codex_native.subagent_thread_id": "thread_side",
    }
    if closed:
        labels[CLOSED_LABEL_KEY] = CLOSED_LABEL_VALUE
    store.set_labels(child["id"], labels)
    store.replace_runner_id(child["id"], "runner_old")
    store.replace_runner_id(child["parent_session_id"], "runner_live")
    register_test_runner(app, "runner_live", capabilities=[CAP_CODEX_SIDE_CHAT_RESUME])
    snapshot = await client.get(f"/v1/sessions/{child['id']}")
    assert snapshot.status_code == 200, snapshot.text
    assert (snapshot.json()["labels"].get(CLOSED_LABEL_KEY) == CLOSED_LABEL_VALUE) == closed
    parent = store.get_conversation(child["parent_session_id"])
    store.append(
        child["id"],
        [
            NewConversationItem(
                type="message",
                response_id="side_history",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "Remember this"}]
                ),
            )
        ],
    )
    before = store.list_items(child["id"]).data
    forwarded: list[dict[str, Any]] = []

    def capture(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/sessions/{parent.id}/events"
        payload = json.loads(request.content)
        forwarded.append(payload)
        return httpx.Response(200, json={"resumed": True})

    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(capture)
    ) as runner:
        ensure = AsyncMock(return_value=(runner, parent))
        monkeypatch.setattr(orchestration, "ensure_runner_connected", ensure)
        monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=runner))
        monkeypatch.setattr(
            routes_events_module, "_get_runner_client", AsyncMock(return_value=runner)
        )
        monkeypatch.setattr(
            routes_events_module,
            "_ensure_runner_session_initialized",
            AsyncMock(return_value=False),
        )
        monkeypatch.setattr(routes_events_module, "_ensure_runner_relay_ready", AsyncMock())
        response = await client.post(
            f"/v1/sessions/{child['id']}/events",
            json={
                "type": event_type,
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]}
                if event_type == "message"
                else {},
            },
        )

    assert response.status_code == 202, response.text
    assert forwarded[0] == {"type": "codex_side_chat_resume", "codex_side_session_id": child["id"]}
    assert len(forwarded) == (2 if event_type == "message" else 1)
    if event_type == "message":
        assert forwarded[1]["codex_side_thread_id"] == "thread_side"
        assert forwarded[1]["content"][0]["text"] == "Continue"
    recovered = store.get_conversation(child["id"])
    assert recovered.runner_id == "runner_live"
    assert CLOSED_LABEL_KEY not in recovered.labels
    assert store.list_items(child["id"]).data == before
    assert store.get_conversation(parent.id).runner_id == "runner_live"


@pytest.mark.parametrize("event_type", ["message", "retry_session"])
async def test_side_chat_recovery_failure_preserves_closed_history(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
) -> None:
    """An unavailable parent leaves closed chats retryable without consuming input."""
    child = await _create_native_child(client, name="side-chat-unavailable")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(
        child["id"],
        {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.agent_nickname": "Side chat",
            "omnigent.codex_native.subagent_thread_id": "thread_side",
            CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE,
        },
    )
    conv = store.get_conversation(child["id"])
    monkeypatch.setattr(
        routes_events_module,
        "_recover_side_chat_runner_via_source",
        AsyncMock(return_value=(None, conv)),
    )
    response = await client.post(
        f"/v1/sessions/{child['id']}/events",
        json={
            "type": event_type,
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]}
            if event_type == "message"
            else {},
        },
    )

    assert response.status_code == 503, response.text
    assert store.get_conversation(child["id"]).labels[CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE
    assert store.list_items(child["id"]).data == []


async def test_non_subagent_session_not_healed_via_parent(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A top-level session with host_id=None (e.g. CLI-launched) is never treated
    as a recoverable sub-agent child — the heal path is guarded to
    ``kind == "sub_agent"`` only.
    """
    # Create a plain top-level session (no parent).
    agent = await create_test_agent(client, name="msg-heal-toplevel")
    session_resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"]},
    )
    assert session_resp.status_code == 201, session_resp.text
    session_id = session_resp.json()["id"]

    heal_called: list[bool] = []

    async def _heal_spy(*_args: Any, **_kwargs: Any) -> None:
        heal_called.append(True)
        return

    async def _runner_none(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _runner_none)
    monkeypatch.setattr(
        routes_events_module, "_heal_subagent_runner_binding_via_parent", _heal_spy
    )

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        },
    )

    assert resp.status_code == 503, resp.text
    assert not heal_called, "heal must not run for a top-level session"


@pytest.mark.parametrize("recovery_path", ["heal", "refresh"])
async def test_sdk_subagent_recovery_skips_session_init(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    recovery_path: str,
) -> None:
    """
    For SDK (non-native) sub-agents, message-send after heal must NOT call
    ``_ensure_runner_session_initialized``.

    SDK sub-agent sessions are loaded in-process by the runner on startup; the
    parent's live runner already holds the child's session state. Calling
    ``_ensure_runner_session_initialized`` would be a spurious timeout at best.
    This test pins the contract: the heal path sets
    ``_runner_needs_session_init = False`` for non-native harnesses.
    """
    parent = await _create_parent_with_subagents(
        client,
        name="msg-heal-sdk-no-init",
        sub_agents=[{"name": "impl", "harness": "claude-sdk"}],
    )
    child_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["session_id"],
            "title": "impl:task-sdk",
            "sub_agent_name": "impl",
        },
    )
    assert child_resp.status_code == 201, child_resp.text
    child = child_resp.json()

    forwarded: list[dict[str, Any]] = []

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        forwarded.append({"path": request.url.path})
        return httpx.Response(204)

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler),
        base_url="http://runner",
    )

    heal_attempted = False

    async def _heal_spy(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient | None:
        nonlocal heal_attempted
        heal_attempted = True
        return fake_runner if recovery_path == "heal" else None

    init_called: list[bool] = []

    async def _init_spy(*_a: Any, **_k: Any) -> bool:
        init_called.append(True)
        return False

    async def _runner_after_heal(*_a: Any, **_k: Any) -> httpx.AsyncClient | None:
        return fake_runner if heal_attempted else None

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _runner_after_heal)
    monkeypatch.setattr(
        routes_events_module, "_heal_subagent_runner_binding_via_parent", _heal_spy
    )
    monkeypatch.setattr(routes_events_module, "_ensure_runner_session_initialized", _init_spy)

    resp = await client.post(
        f"/v1/sessions/{child['id']}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        },
    )

    assert resp.status_code in {200, 202}, resp.text
    assert heal_attempted
    assert not init_called, (
        "_ensure_runner_session_initialized must not be called for recovered SDK sub-agents"
    )


# ── Promotion (forking a child) ───────────────────────────


async def test_fork_of_child_promotes_it_into_the_sidebar(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Forking a sub-agent yields a session the sidebar lists.

    This is the promotion path end to end. The sidebar asks for
    ``kind="default"``, which is derived from parent-nullness, so the
    fork only surfaces there if the copy is genuinely parentless — and
    the source has to stay put, since promotion copies rather than
    moves the child out of its parent's tree.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    parent = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=parent["id"],
        title="researcher:auth",
        agent_id=parent["agent_id"],
    )

    resp = await client.post(f"/v1/sessions/{child.id}/fork", json={"title": "Promoted"})
    assert resp.status_code == 201, f"promoting a sub-agent failed: {resp.text}"
    promoted = resp.json()

    assert promoted["id"] != child.id, "promotion must produce a new session"
    assert promoted["parent_session_id"] is None, (
        f"promoted session must have no parent, got {promoted['parent_session_id']!r}"
    )
    assert promoted["kind"] == "default", (
        f"promoted session must not read as a sub-agent, got {promoted['kind']!r}"
    )

    # The sidebar's own query (default kind) must now include it.
    listing = await client.get("/v1/sessions")
    assert listing.status_code == 200, listing.text
    listed = {row["id"] for row in listing.json()["data"]}
    assert promoted["id"] in listed, (
        f"promoted session {promoted['id']} missing from the sidebar list {listed}"
    )
    assert child.id not in listed, "the source child must stay out of the sidebar"

    # The source keeps its place under the parent, and the promoted copy
    # never joins it there.
    children = await client.get(f"/v1/sessions/{parent['id']}/child_sessions")
    assert children.status_code == 200, children.text
    child_ids = {row["id"] for row in children.json()["data"]}
    assert child_ids == {child.id}, (
        f"parent's children must be exactly the untouched source, got {child_ids}"
    )


@pytest.mark.parametrize("runner_state", ["current", "old", "offline"])
async def test_side_chat_settings_support_follows_parent_runner_handshake(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    runner_state: str,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native.side_chat import CAP_SIDE_CHAT_SETTINGS
    from tests._helpers.statements import recorded_statements

    registry = app.state.tunnel_registry
    monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=None))
    supported = runner_state == "current"
    if runner_state != "offline":
        register_test_runner(
            app,
            "runner_parent",
            capabilities=[CAP_SIDE_CHAT_SETTINGS, CAP_CODEX_SIDE_CHAT_RESUME] if supported else [],
        )
    register_test_runner(
        app,
        "runner_stale",
        capabilities=[] if supported else [CAP_SIDE_CHAT_SETTINGS, CAP_CODEX_SIDE_CHAT_RESUME],
    )
    parent = await _create_parent_session(client)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent["id"], {"omnigent.wrapper": "codex-native-ui"})
    store.set_runner_id(parent["id"], "runner_parent")
    child = await client.post(
        f"/v1/sessions/{parent['id']}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {
                "thread_id": "side-thread",
                "agent_nickname": "Side chat",
            },
        },
    )
    assert child.status_code == 202, child.text
    child_id = child.json()["child_session_id"]
    store.set_runner_id(child_id, "runner_stale")
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await client.get(f"/v1/sessions/{child_id}")
    assert response.status_code == 200, response.text
    assert response.json()["side_chat_settings_supported"] is supported
    resume_label = "omnigent.codex_native.side_chat_resume"
    assert response.json()["labels"][resume_label] == str(supported).lower()
    # One point read for the child, one for both parent capabilities.
    reads = [
        sql for sql in statements if "FROM conversations" in sql and "conversations.id =" in sql
    ]
    assert len(reads) == 2, reads
    assert resume_label not in store.get_conversation(child_id).labels
    assert (await client.get(f"/v1/sessions/{parent['id']}")).json()[
        "side_chat_settings_supported"
    ] is False
    host_id = "98b5b7bc904d461ab181cd077af84445"
    store.set_host_id(parent["id"], host_id, workspace="/workspace")
    host = app.state.host_registry.register(
        host_id,
        AsyncMock(),
        HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="test-host"),
        owner=None,
    )
    unsupported_host = await client.get(f"/v1/sessions/{child_id}")
    assert unsupported_host.json()["labels"][resume_label] == str(supported).lower()
    host.hello.capabilities.append(CAP_CODEX_SIDE_CHAT_RESUME)
    host_fallback = await client.get(f"/v1/sessions/{child_id}")
    assert host_fallback.json()["labels"][resume_label] == str(runner_state != "old").lower()
    if supported:
        registry.deregister("runner_parent", retire=False)
        assert (await client.get(f"/v1/sessions/{child_id}")).json()[
            "side_chat_settings_supported"
        ] is False
        register_test_runner(app, "runner_parent")
    refused = await client.patch(f"/v1/sessions/{child_id}", json={"reasoning_effort": "low"})
    assert refused.status_code == 503, refused.text
    assert store.get_conversation(child_id).reasoning_effort is None
    register_test_runner(
        app, "runner_parent", capabilities=[CAP_SIDE_CHAT_SETTINGS, CAP_CODEX_SIDE_CHAT_RESUME]
    )
    recovered = await client.patch(f"/v1/sessions/{child_id}", json={"reasoning_effort": "low"})
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["side_chat_settings_supported"] is True
    assert recovered.json()["labels"][resume_label] == "true"
    assert recovered.json()["reasoning_effort"] == "low"


# ── ?descendants=true ────────────────────────────────────


def _seed_tree(conv_store: SqlAlchemyConversationStore, root_id: str) -> dict[str, str]:
    """Seed ``root → a, b``; ``a → a1 → a2 → a3`` and return name → id.

    :param conv_store: Store for the child conversations.
    :param root_id: Top-level session the tree hangs off.
    :returns: Ids of the seeded sub-agents by short name.
    """
    ids: dict[str, str] = {"root": root_id}
    for name, parent in [("a", "root"), ("b", "root"), ("a1", "a"), ("a2", "a1"), ("a3", "a2")]:
        ids[name] = _seed_child(
            conv_store=conv_store, parent_id=ids[parent], title=f"worker:{name}"
        ).id
    return ids


async def _walk_levels(
    client: httpx.AsyncClient, session_id: str, max_depth: int, limit: int = 20
) -> list[tuple[str, str]]:
    """Walk the tree one ``child_sessions`` call per node, like older clients.

    :param client: The test HTTP client.
    :param session_id: Session to walk below.
    :param max_depth: Levels to walk.
    :param limit: Children read per node, as the per-level page size.
    :returns: ``(id, parent_session_id)`` in breadth-first order.
    """
    rows: list[tuple[str, str]] = []
    frontier = [session_id]
    for _ in range(max_depth):
        next_frontier: list[str] = []
        for node in frontier:
            resp = await client.get(f"/v1/sessions/{node}/child_sessions", params={"limit": limit})
            assert resp.status_code == 200
            for row in resp.json()["data"]:
                rows.append((row["id"], row["parent_session_id"]))
                next_frontier.append(row["id"])
        frontier = next_frontier
    return rows


async def test_child_sessions_descendants_returns_the_subtree_in_walk_order(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """One request returns what a per-level walk would, in the same order.

    Failure means the CLI tree, which switches to this request, shows a
    different hierarchy or order than before.
    """
    session = await _create_parent_session(client)
    ids = _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])

    resp = await client.get(
        f"/v1/sessions/{session['id']}/child_sessions", params={"descendants": "true"}
    )
    assert resp.status_code == 200
    body = resp.json()

    rows = [(row["id"], row["parent_session_id"]) for row in body["data"]]
    assert rows == await _walk_levels(client, session["id"], 3)
    depths = {row["id"]: row["depth"] for row in body["data"]}
    # a3 is four levels down, past the default depth of 3.
    assert depths == {ids["a"]: 1, ids["b"]: 1, ids["a1"]: 2, ids["a2"]: 3}
    assert body["has_more"] is False
    assert body["first_id"] == body["data"][0]["id"]
    assert body["last_id"] == body["data"][-1]["id"]


async def test_child_sessions_descendants_from_a_sub_agent_excludes_its_siblings(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Asking below a sub-agent returns only that sub-agent's subtree."""
    session = await _create_parent_session(client)
    ids = _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])

    resp = await client.get(
        f"/v1/sessions/{ids['a']}/child_sessions", params={"descendants": "true"}
    )
    assert resp.status_code == 200

    rows = [(row["id"], row["parent_session_id"], row["depth"]) for row in resp.json()["data"]]
    assert rows == [(ids["a1"], ids["a"], 1), (ids["a2"], ids["a1"], 2), (ids["a3"], ids["a2"], 3)]


async def test_child_sessions_descendants_honours_max_depth_and_limit(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """``max_depth`` stops the walk; ``limit`` cuts it and reports ``has_more``."""
    session = await _create_parent_session(client)
    ids = _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])
    url = f"/v1/sessions/{session['id']}/child_sessions"

    shallow = (await client.get(url, params={"descendants": "true", "max_depth": 1})).json()
    assert {row["id"] for row in shallow["data"]} == {ids["a"], ids["b"]}
    assert shallow["has_more"] is False

    deep = (await client.get(url, params={"descendants": "true", "max_depth": 10})).json()
    assert ids["a3"] in {row["id"] for row in deep["data"]}

    cut = (await client.get(url, params={"descendants": "true", "limit": 2})).json()
    assert len(cut["data"]) == 2
    assert cut["has_more"] is True


async def test_child_sessions_descendants_pages_with_after(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """``after=<last_id>`` continues a cut-off subtree with no repeats or gaps."""
    session = await _create_parent_session(client)
    _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])
    url = f"/v1/sessions/{session['id']}/child_sessions"
    whole = (await client.get(url, params={"descendants": "true"})).json()["data"]

    paged: list[dict[str, Any]] = []
    params: dict[str, Any] = {"descendants": "true", "limit": 2}
    for _ in range(10):
        page = (await client.get(url, params=params)).json()
        paged.extend(page["data"])
        if not page["has_more"]:
            break
        params["after"] = page["last_id"]

    assert [row["id"] for row in paged] == [row["id"] for row in whole]


async def test_child_sessions_descendants_rejects_a_cursor_outside_the_subtree(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    session = await _create_parent_session(client)
    _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])

    resp = await client.get(
        f"/v1/sessions/{session['id']}/child_sessions",
        params={"descendants": "true", "after": "ad563e906854634c49e1a6fd2fbb31d4"},
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "stale_cursor"


async def test_child_sessions_descendants_too_big_answers_one_level(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spawn tree past the read cap gets the plain one-level listing, which
    clients already walk, instead of a partial tree."""
    from omnigent.server.routes.sessions import routes_items

    monkeypatch.setattr(routes_items, "_SPAWN_TREE_READ_CAP", 2)
    session = await _create_parent_session(client)
    ids = _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])
    url = f"/v1/sessions/{session['id']}/child_sessions"

    capped = (await client.get(url, params={"descendants": "true"})).json()
    plain = (await client.get(url)).json()

    assert capped == plain
    assert {row["id"] for row in capped["data"]} == {ids["a"], ids["b"]}
    assert all(row["depth"] is None for row in capped["data"])


async def test_child_sessions_descendants_ignores_other_trees(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Sub-agents of another session never show up in this session's subtree."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    first = await _create_parent_session(client, agent_name="agent-one")
    second = await _create_parent_session(client, agent_name="agent-two")
    mine = _seed_child(conv_store=conv_store, parent_id=first["id"], title="worker:mine")
    _seed_child(conv_store=conv_store, parent_id=second["id"], title="worker:theirs")

    resp = await client.get(
        f"/v1/sessions/{first['id']}/child_sessions", params={"descendants": "true"}
    )

    assert [row["id"] for row in resp.json()["data"]] == [mine.id]


async def test_child_sessions_descendants_hides_archived_branches_like_a_walk(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """An archived sub-agent and everything below it are left out, as a
    per-level walk (which lists unarchived children only) leaves them out."""
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    ids = _seed_tree(conv_store, session["id"])
    conv_store.update_conversation(ids["a1"], archived=True)

    resp = await client.get(
        f"/v1/sessions/{session['id']}/child_sessions", params={"descendants": "true"}
    )
    rows = [(row["id"], row["parent_session_id"]) for row in resp.json()["data"]]

    assert sorted(rows) == sorted(await _walk_levels(client, session["id"], 3))
    assert {ids["a1"], ids["a2"]}.isdisjoint(row_id for row_id, _ in rows)


async def test_child_sessions_descendants_cursor_fails_once_the_tree_outgrows_one_read(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tree that grows past the read cap between pages makes the cursor
    stale rather than reading it as a one-level cursor, so clients restart."""
    from omnigent.server.routes.sessions import routes_items

    session = await _create_parent_session(client)
    _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])
    url = f"/v1/sessions/{session['id']}/child_sessions"
    first = (await client.get(url, params={"descendants": "true", "limit": 2})).json()
    assert first["has_more"] is True

    monkeypatch.setattr(routes_items, "_SPAWN_TREE_READ_CAP", 2)
    resp = await client.get(
        url, params={"descendants": "true", "limit": 2, "after": first["last_id"]}
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "stale_cursor"


async def test_child_sessions_descendants_breaks_timestamp_ties_like_a_walk(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Siblings created in the same second come back in the order the store's
    one-level listing returns them (insertion order on SQLite, id elsewhere),
    so a per-parent limit keeps the same child and branch as the walk.

    Failure means the SDK's ``child_sessions_tree(limit=...)`` selects a
    different sub-agent once it switches to ``descendants=true``.
    """
    from omnigent_client._sessions import _limit_children_per_parent
    from sqlalchemy import update

    from omnigent.stores.conversation_store.sqlalchemy_store import SqlConversation

    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)

    def seed(parent_id: str, name: str) -> str:
        return _seed_child(conv_store=conv_store, parent_id=parent_id, title=f"worker:{name}").id

    siblings = [seed(session["id"], f"s{i}") for i in range(6)]
    # Keep adding until id order and insertion order disagree, so the test
    # cannot pass by an id tie-break that happens to match insertion order.
    while sorted(siblings) == siblings or sorted(siblings, reverse=True) == siblings:
        siblings.append(seed(session["id"], f"s{len(siblings)}"))
    for sibling in siblings:
        seed(sibling, f"{sibling[:6]}-child")
    with conv_store._conv_engine.begin() as conn:
        conn.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_(siblings))
            .values(created_at=1_700_000_000)
        )
    url = f"/v1/sessions/{session['id']}/child_sessions"

    body = (await client.get(url, params={"descendants": "true"})).json()
    rows = [(row["id"], row["parent_session_id"]) for row in body["data"]]
    assert rows == await _walk_levels(client, session["id"], 3)

    kept = _limit_children_per_parent(body["data"], session["id"], 1)
    walked = await _walk_levels(client, session["id"], 3, limit=1)
    assert [(row["id"], row["parent_id"]) for row in kept] == walked


# ── Empty pagination cursors ─────────────────────────────


@pytest.mark.parametrize("empty_cursor", ["after", "before"])
async def test_child_sessions_empty_cursor_behaves_like_omitted(
    client: httpx.AsyncClient,
    db_uri: str,
    empty_cursor: str,
) -> None:
    """``?after=`` / ``?before=`` (empty string) is the same as omitting the cursor.

    Clients that build query strings from an unset cursor send an empty
    value. That must not reach the store as a malformed session id.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param empty_cursor: Which cursor parameter to send empty.
    """
    session = await _create_parent_session(client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    for suffix in ("a", "b", "c"):
        _seed_child(
            conv_store=conv_store,
            parent_id=session["id"],
            title=f"researcher:{suffix}",
            agent_id=session["agent_id"],
        )
    url = f"/v1/sessions/{session['id']}/child_sessions"

    omitted = await client.get(url, params={"limit": 2})
    with_empty = await client.get(url, params={"limit": 2, empty_cursor: ""})

    assert with_empty.status_code == 200, with_empty.text
    assert with_empty.json()["data"] == omitted.json()["data"]
    assert len(with_empty.json()["data"]) == 2
    assert with_empty.json()["has_more"] is True


async def test_child_sessions_empty_cursor_with_descendants_behaves_like_omitted(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """An empty ``after`` on the ``descendants`` walk starts from the first page.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    """
    session = await _create_parent_session(client)
    _seed_tree(SqlAlchemyConversationStore(db_uri), session["id"])
    url = f"/v1/sessions/{session['id']}/child_sessions"

    omitted = await client.get(url, params={"descendants": "true"})
    with_empty = await client.get(url, params={"descendants": "true", "after": ""})

    assert with_empty.status_code == 200, with_empty.text
    assert with_empty.json()["data"] == omitted.json()["data"]


async def test_clear_replacement_of_a_child_stays_under_its_parent(
    client: httpx.AsyncClient,
) -> None:
    """A /clear replacement built from a child's snapshot is created under the same parent."""
    parent = await _create_parent_session(client, "clear-replacement-parent")
    child_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent["agent_id"],
            "parent_session_id": parent["id"],
            "title": "Summarize logs",
        },
    )
    assert child_resp.status_code == 201, child_resp.text
    child = child_resp.json()
    snapshot = await client.get(f"/v1/sessions/{child['id']}")
    assert snapshot.status_code == 200, snapshot.text

    body = clear_replacement_create_body(
        snapshot.json(), agent_id=parent["agent_id"], labels={"bridge": "b1"}
    )
    response = await client.post("/v1/sessions", json=body)

    assert response.status_code == 201, response.text
    replacement = response.json()
    assert replacement["id"] != child["id"]
    assert replacement["parent_session_id"] == parent["id"]


# ── fork while a sub-agent runs: native forks rebuild with the note ─────


async def _fork_with_native_source(
    client: httpx.AsyncClient,
    db_uri: str,
    *,
    child_running: bool,
    harness: str = "claude-native",
    harness_override: str | None = None,
) -> tuple[str, str, Conversation, SqlAlchemyConversationStore]:
    """
    Fork a source that owns a native CLI session and one sub-agent child.

    :param client: The test HTTP client.
    :param db_uri: Per-test SQLite database URI.
    :param child_running: Whether the child's turn is in flight at fork time.
    :param harness: The source agent's native harness, e.g. ``"hermes-native"``.
    :param harness_override: Optional per-session harness the source (and its
        fork) launches instead of the agent's, e.g. ``"claude-native"``.
    :returns: ``(source_id, fork_id, child, store)``.
    """
    from omnigent.server.routes import sessions as sessions_module

    agent = await create_test_agent(
        client,
        name=f"fork-{harness}",
        executor={"type": "omnigent", "config": {"harness": harness}},
    )
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    source = created.json()
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_store.set_external_session_id(source["id"], "native-source-session")
    if harness_override is not None:
        conv_store.update_conversation(source["id"], harness_override=harness_override)
    child = _seed_child(
        conv_store=conv_store,
        parent_id=source["id"],
        title="claude:fix\nthe flaky test",
        agent_id=source["agent_id"],
    )
    # The dispatch receipt the fork copies; a child newer than every copied item isn't noted.
    conv_store.append(
        source["id"],
        [
            NewConversationItem(
                type="message",
                response_id="resp_dispatch",
                data=MessageData(
                    role="assistant",
                    agent="test-agent",
                    content=[{"type": "output_text", "text": "Result will appear in your inbox."}],
                ),
            )
        ],
    )
    sessions_module._session_status_cache[child.id] = "running" if child_running else "idle"
    try:
        fork = await client.post(f"/v1/sessions/{source['id']}/fork", json={})
    finally:
        sessions_module._session_status_cache.pop(child.id, None)
    assert fork.status_code == 201, fork.text
    return source["id"], fork.json()["id"], child, conv_store


@pytest.mark.parametrize(
    ("harness", "harness_override", "child_running", "drops_directive"),
    [
        ("claude-native", None, True, True),
        ("codex-native", None, True, True),
        ("claude-native", None, False, False),
        ("hermes-native", None, True, False),
        # The fork launches its copied override, not the agent's harness.
        ("claude-native", "hermes-native", True, False),
        ("hermes-native", "claude-native", True, True),
        # An SDK-bound agent gets no carry-history label, so its native
        # override can't rebuild from items and must keep its clone.
        ("claude-sdk", "claude-native", True, False),
    ],
)
async def test_fork_drops_the_native_clone_directive_only_when_it_notes_running_children(
    client: httpx.AsyncClient,
    db_uri: str,
    harness: str,
    harness_override: str | None,
    child_running: bool,
    drops_directive: bool,
) -> None:
    """
    A Claude or Codex native fork that names running sub-agents rebuilds instead of cloning.

    Cloning the source's own CLI transcript would skip the hidden note, so
    the fork's agent would keep waiting on its copied inbox receipts. A fork
    with nothing to note keeps the faithful clone, and so does Hermes, which
    carries fork history only by cloning and has no rebuild from items.
    """
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    )

    _source_id, fork_id, child, conv_store = await _fork_with_native_source(
        client,
        db_uri,
        child_running=child_running,
        harness=harness,
        harness_override=harness_override,
    )
    fork = conv_store.get_conversation(fork_id)
    assert fork is not None
    items = (await client.get(f"/v1/sessions/{fork_id}/items")).json()["data"]
    notes = [item for item in items if item.get("is_meta") and child.id in json.dumps(item)]
    assert len(notes) == (1 if child_running else 0)
    if drops_directive:
        assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in fork.labels
        # Dropping the clone is only safe when the runner will rebuild from items.
        assert fork.labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"
    else:
        assert fork.labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY) == "native-source-session"


async def test_native_fork_rebuilds_its_transcript_with_the_running_children_note(
    client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Any,
) -> None:
    """
    The carry-history rebuild of a noted fork hands the note to Claude Code and Codex.

    Both converters read the fork's items as the runner fetches them, so the
    agent sees which sub-agents stayed with the original. The child's title
    is folded to one line before it reaches the agent.
    """
    from omnigent.harnesses.claude_native import main as claude_native_main
    from omnigent.harnesses.codex_native import main as codex_native_main

    source_id, fork_id, child, _conv_store = await _fork_with_native_source(
        client, db_uri, child_running=True
    )
    items = (await client.get(f"/v1/sessions/{fork_id}/items")).json()["data"]

    claude_records = claude_native_main._claude_transcript_records_from_session_items(
        items,
        session_id=fork_id,
        external_session_id="native-fork-session",
        cwd=tmp_path,
        bridge_dir=tmp_path,
    )
    claude_notes = [
        record for record in claude_records if child.id in json.dumps(record.get("message"))
    ]
    assert len(claude_notes) == 1
    assert claude_notes[0].get("isMeta") is True
    assert source_id in json.dumps(claude_notes[0]["message"])
    assert "claude:fix the flaky test" in json.dumps(claude_notes[0]["message"])

    codex_records = codex_native_main._codex_rollout_records_from_session_items(
        items,
        session_id=fork_id,
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=tmp_path,
        model_provider="openai",
        cli_version="0.154.0",
    )
    codex_notes = [
        record
        for record in codex_records
        if record["type"] == "response_item"
        and record["payload"].get("role") == "user"
        and child.id in json.dumps(record["payload"])
    ]
    assert len(codex_notes) == 1


async def test_fork_notice_names_children_on_one_printable_line(db_uri: str) -> None:
    """
    Child titles reach the fork's agent note folded, stripped of control characters and capped.

    A title is user- or agent-written text quoted into hidden agent context;
    one with nothing printable must still name the child, not leave a blank.
    """
    from omnigent.server.routes._sessions import orchestration

    conv_store = SqlAlchemyConversationStore(db_uri)
    parent = conv_store.create_conversation()
    titles = ["claude:ok\x1b[2J\nnext", "\t \n", "claude:" + "x" * 200]
    children = [
        _seed_child(conv_store=conv_store, parent_id=parent.id, title=title) for title in titles
    ]
    children += [
        _seed_child(conv_store=conv_store, parent_id=parent.id, title=f"claude:extra-{index}")
        for index in range(orchestration._FORK_NOTICE_MAX_NAMED_CHILDREN)
    ]

    labels = orchestration._fork_running_subagent_labels(children)

    assert len(labels) == orchestration._FORK_NOTICE_MAX_NAMED_CHILDREN + 1
    assert labels[-1] == f"{len(children) - orchestration._FORK_NOTICE_MAX_NAMED_CHILDREN} more"
    assert all(label.isprintable() for label in labels)
    assert labels[0] == f"claude:ok [2J next (session {children[0].id})"
    assert labels[1] == f"{children[1].id} (session {children[1].id})"
    long_title = labels[2].removesuffix(f" (session {children[2].id})")
    assert len(long_title) == orchestration._FORK_NOTICE_TITLE_MAX_CHARS


async def test_fork_running_child_check_reads_one_newest_page(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The fork's running-child check reads one bounded page of the newest children.

    A parent with thousands of sub-agents is forked by a user on demand, and
    the route checks twice; paging through every child would read them all
    each time. A running child older than the page is the accepted miss.
    """
    from sqlalchemy import update

    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlConversation

    conv_store = SqlAlchemyConversationStore(db_uri)
    parent = conv_store.create_conversation()
    children = [
        _seed_child(conv_store=conv_store, parent_id=parent.id, title=f"claude:worker-{index}")
        for index in range(4)
    ]
    # Distinct creation times make "newest" well defined; same-second children
    # would tie-break by id, not insertion order.
    with conv_store._conv_engine.begin() as conn:
        for index, child in enumerate(children):
            conn.execute(
                update(SqlConversation)
                .where(SqlConversation.id == child.id)
                .values(created_at=1_700_000_000 + index)
            )
    conv_store.update_conversation(children[3].id, archived=True)
    calls: list[dict[str, Any]] = []
    real_page = conv_store.list_child_conversation_ids_page

    def counting_page(parent_conversation_id: str, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return real_page(parent_conversation_id, **kwargs)

    monkeypatch.setattr(conv_store, "list_child_conversation_ids_page", counting_page)
    hydrations: list[tuple[str, ...] | None] = []
    real_get = conv_store.get_conversations

    def recording_get(ids: list[str], *, label_keys: tuple[str, ...] | None = None) -> Any:
        hydrations.append(label_keys)
        return real_get(ids, label_keys=label_keys)

    monkeypatch.setattr(conv_store, "get_conversations", recording_get)
    monkeypatch.setattr(orchestration, "_FORK_RUNNING_CHILD_SCAN_LIMIT", 3)
    for child in children:
        sessions_module._session_status_cache[child.id] = "running"
    try:
        running = orchestration._running_child_conversations(parent.id, conv_store)
    finally:
        for child in children:
            sessions_module._session_status_cache.pop(child.id, None)

    assert calls == [{"limit": 3}]
    # Only the labels the visibility check reads, so ids x keys stays under 500.
    from omnigent.server.agent_session_scope import SESSION_SCOPE_LABEL_KEYS

    assert hydrations == [SESSION_SCOPE_LABEL_KEYS]
    assert [child.id for child in running] == [children[1].id, children[2].id]
