"""Tests for Sessions API CRUD endpoints (list, get, delete, patch).

Exercises the core session management routes through the ``client``
fixture. Since the lifespan event (which seeds agents) does not run
in test fixtures, we seed a test agent and conversation directly via
the stores.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import signal
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event as sa_event
from sqlalchemy import update

from omnigent.db.db_models import SqlConversation
from omnigent.db.utils import generate_agent_id, get_or_create_engine, make_managed_session_maker
from omnigent.entities import USER_SESSION_TITLE_MAX_CHARS, Conversation
from omnigent.entities.pagination import PagedList
from omnigent.harnesses.opencode_native.app_server import OpenCodeNativeServer
from omnigent.runner import create_runner_app
from omnigent.runtime import pending_inputs
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.startup_inputs import SENT_AT_LABEL
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY
from tests._helpers.statements import recorded_statements
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient
from tests.server.helpers import create_test_agent, install_recording_runner


@pytest_asyncio.fixture()
async def session_id(db_uri: str) -> str:
    """Seed a test agent and conversation, return the session ID."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="test-agent", bundle_location="test:///bundle")
    conv = conv_store.create_conversation(agent_id=agent_id)
    return conv.id


@contextmanager
def _read_state_for_removal(session_id: str) -> Iterator[tuple[str, int]]:
    """Keep lifecycle tests independent while exercising multiple viewers and sessions."""
    other_id = f"{session_id}_other"
    for viewer in (None, "viewer@example.test"):
        sessions_module._set_read_state(viewer, session_id, 100, True)
    other_revision = sessions_module._set_read_state(None, other_id, 200, False)
    try:
        yield other_id, other_revision
    finally:
        sessions_module._prune_session_read_state(session_id)
        sessions_module._prune_session_read_state(other_id)


# ── GET /v1/sessions (list) ─────────────────────────────────────────


async def test_creating_client_surface_survives_create_child_and_fork(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    client.headers["X-Omnigent-Client"] = "desktop"
    agent = await create_test_agent(client, name="client-surface")
    source = store.get_conversation(agent["_session_id"])
    assert source is not None
    assert source.labels[CLIENT_SURFACE_LABEL_KEY] == "desktop"

    response = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert response.status_code == 201, response.text
    source_id = response.json()["id"]
    source = store.get_conversation(source_id)
    assert source is not None
    assert source.labels[CLIENT_SURFACE_LABEL_KEY] == "desktop"

    # A backend spawn's HTTP transport must not turn its desktop parent into CLI traffic.
    del client.headers["X-Omnigent-Client"]
    child = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "parent_session_id": source_id}
    )
    assert child.status_code == 201, child.text
    child_row = store.get_conversation(child.json()["id"])
    assert child_row is not None
    assert child_row.labels[CLIENT_SURFACE_LABEL_KEY] == "desktop"

    fork = await client.post(
        f"/v1/sessions/{source_id}/fork", json={}, headers={"X-Omnigent-Client": "web"}
    )
    assert fork.status_code == 201, fork.text
    fork_row = store.get_conversation(fork.json()["id"])
    assert fork_row is not None
    assert fork_row.labels[CLIENT_SURFACE_LABEL_KEY] == "web"


@pytest.mark.parametrize("seeded", [False, True], ids=["unseeded", "initial_items"])
async def test_failed_child_create_is_released_from_its_runner(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    seeded: bool,
) -> None:
    """A child create that fails after storing its session drops it from its runner too.

    A seeded child fails after its ``initial_items`` were dispatched to that runner.
    """
    from omnigent.server.routes._sessions import orchestration

    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="released-child")
    parent = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    store.set_runner_id(parent_id, "parent-runner")
    runner = install_recording_runner(monkeypatch)
    stored: list[str] = []

    async def _failing_snapshot(_store: Any, session_id: str, *_: Any, **__: Any) -> Any:
        stored.append(session_id)
        raise RuntimeError("simulated snapshot failure")

    monkeypatch.setattr(orchestration, "_get_session_snapshot", _failing_snapshot)
    body: dict[str, Any] = {"agent_id": agent["id"], "parent_session_id": parent_id}
    if seeded:
        # The recording runner streams no output, so there is no relay to wait for.
        monkeypatch.setattr(sessions_module, "_ensure_runner_relay_ready", AsyncMock())
        body["initial_items"] = [
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Go"}]},
            }
        ]
    try:
        with pytest.raises(RuntimeError, match="simulated snapshot failure"):
            await client.post("/v1/sessions", json=body)
    finally:
        await runner.client.aclose()

    [child_id] = stored
    assert store.get_conversation(child_id) is None
    release = ("DELETE", f"/v1/sessions/{child_id}")
    if seeded:
        assert runner.requests == [("POST", f"/v1/sessions/{child_id}/events"), release]
    else:
        assert runner.requests == [release]
    # Released through the runner it inherited, on the control path.
    assert runner.lookups[-1] == (child_id, "parent-runner", True)


async def test_native_clear_replacement_keeps_creating_surface(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A runner-side ``/clear`` replacement keeps the desktop session's surface."""
    from omnigent.native._native_supersession import clear_replacement_create_body
    from omnigent.telemetry.request_headers import client_user_agent

    store = SqlAlchemyConversationStore(db_uri)
    client.headers["X-Omnigent-Client"] = "desktop"
    agent = await create_test_agent(client, name="clear-surface")
    old = (await client.get(f"/v1/sessions/{agent['_session_id']}")).json()
    assert old["labels"][CLIENT_SURFACE_LABEL_KEY] == "desktop"
    del client.headers["X-Omnigent-Client"]

    # The hook copies the old labels and posts from the runner's environment.
    body = clear_replacement_create_body(old, agent_id=agent["id"], labels=dict(old["labels"]))
    runner_ua = {"User-Agent": client_user_agent().replace("omnigent-cli/", "omnigent-runner/")}
    response = await client.post("/v1/sessions", json=body, headers=runner_ua)
    assert response.status_code == 201, response.text
    replacement = store.get_conversation(response.json()["id"])
    assert replacement is not None
    assert replacement.labels[CLIENT_SURFACE_LABEL_KEY] == "desktop"

    # A non-Omnigent caller can't claim a surface through the body label; curl is main's web.
    response = await client.post("/v1/sessions", json=body, headers={"User-Agent": "curl/8"})
    assert response.status_code == 201, response.text
    scripted = store.get_conversation(response.json()["id"])
    assert scripted is not None
    assert scripted.labels[CLIENT_SURFACE_LABEL_KEY] == "web"


@pytest.mark.parametrize("source_surface", ["desktop", "web"])
async def test_internal_fork_keeps_source_surface(
    client: httpx.AsyncClient,
    db_uri: str,
    source_surface: str,
) -> None:
    """A TUI ``/fork`` from the runner keeps the source's surface."""
    from omnigent.telemetry.request_headers import client_user_agent

    store = SqlAlchemyConversationStore(db_uri)
    client.headers["X-Omnigent-Client"] = source_surface
    agent = await create_test_agent(client, name="fork-surface")
    source_id = agent["_session_id"]
    source = store.get_conversation(source_id)
    assert source is not None
    assert source.labels[CLIENT_SURFACE_LABEL_KEY] == source_surface
    del client.headers["X-Omnigent-Client"]

    runner_ua = {"User-Agent": client_user_agent().replace("omnigent-cli/", "omnigent-runner/")}
    fork = await client.post(f"/v1/sessions/{source_id}/fork", json={}, headers=runner_ua)
    assert fork.status_code == 201, fork.text
    fork_row = store.get_conversation(fork.json()["id"])
    assert fork_row is not None
    assert fork_row.labels[CLIENT_SURFACE_LABEL_KEY] == source_surface

    # A curl fork is labeled by its own User-Agent (main's web), not the source's surface.
    scripted = await client.post(
        f"/v1/sessions/{source_id}/fork", json={}, headers={"User-Agent": "curl/8"}
    )
    assert scripted.status_code == 201, scripted.text
    scripted_row = store.get_conversation(scripted.json()["id"])
    assert scripted_row is not None
    assert scripted_row.labels[CLIENT_SURFACE_LABEL_KEY] == "web"


# origin/main's gateway name for a session created by each request shape with no
# originating session. Every shape here must still get it.
MAIN_GATEWAY_BY_REQUEST_SHAPE = [
    ("omnigent-runner/0.22.0 python-httpx/0.28.1", "omnigent-cli"),
    ("omnigent-host/0.22.0 python-httpx/0.28.1", "omnigent-cli"),
    ("omnigent-harness/0.22.0 (claude-sdk) python-httpx/0.28.1", "omnigent-cli"),
    ("omnigent-cli/0.22.0 python-httpx/0.28.1", "omnigent-cli"),
    ("omnigent-client/0.22.0 python-httpx/0.28.1", "omnigent-cli"),
    ("omnigent-slack/0.1.0 python-httpx/0.28.1", "omnigent-cli"),
    ("python-httpx/0.28.1", "omnigent-cli"),
    ("python-requests/2.32.3", "omnigent-cli"),
    ("Python-urllib/3.12", "omnigent-web"),
    ("curl/7.68.0", "omnigent-web"),
    ("node", "omnigent-web"),
    ("Bun/1.3.11", "omnigent-web"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/124.0 Safari/537.36", "omnigent-web"),
    ("Mozilla/5.0 (Macintosh) Electron/31.0.0", "omnigent-desktop"),
]


# Session surfaces a runner from before the sdk and slack surfaces accepts. Any other
# label reaches it as "unknown" (runner resource registry).
_RUNNER_SESSION_SURFACES_BEFORE_SDK_SLACK = frozenset(
    {"web", "desktop", "ios", "android", "mobile", "cli"}
)


@pytest.mark.parametrize(("user_agent", "gateway_surface"), MAIN_GATEWAY_BY_REQUEST_SHAPE)
async def test_session_gateway_name_matches_main_per_request_shape(
    client: httpx.AsyncClient,
    db_uri: str,
    user_agent: str,
    gateway_surface: str,
) -> None:
    """The gateway name a create-session request gets is main's, for every request shape.

    Also holds when the session's label reaches a runner that predates the sdk and
    slack surfaces, so a mixed-version deployment keeps main's attribution.
    """
    from omnigent.databricks_ai_gateway import CLIENT_SURFACES_HEADER, gateway_attribution_headers

    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="gateway-shape")
    response = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"]}, headers={"User-Agent": user_agent}
    )
    assert response.status_code == 201, response.text
    row = store.get_conversation(response.json()["id"])
    assert row is not None
    stored = row.labels[CLIENT_SURFACE_LABEL_KEY]
    runner_view = stored if stored in _RUNNER_SESSION_SURFACES_BEFORE_SDK_SLACK else "unknown"
    attribution = gateway_attribution_headers("codex", client_surface=runner_view)
    assert attribution[CLIENT_SURFACES_HEADER] == gateway_surface


async def test_list_sessions_empty(client: httpx.AsyncClient) -> None:
    """Empty database returns an empty list."""
    resp = await client.get("/v1/sessions")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == []
    assert body["has_more"] is False


async def test_list_sessions_after_create(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """A created session appears in the list."""
    resp = await client.get("/v1/sessions")
    assert resp.status_code == 200
    body = resp.json()
    ids = [s["id"] for s in body["data"]]
    assert session_id in ids


async def test_list_sessions_pagination(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Pagination with limit returns at most N sessions."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="pag-agent", bundle_location="test:///bundle")
    conv_store.create_conversation(agent_id=agent_id)
    conv_store.create_conversation(agent_id=agent_id)

    resp = await client.get("/v1/sessions?limit=1")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["data"]) == 1


@pytest.mark.parametrize("count", [0, 30])
@pytest.mark.usefixtures("distinct_store_clock")
async def test_list_sessions_renders_json_ready_rows_without_reencoding(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
) -> None:
    from fastapi import routing
    from fastapi.responses import JSONResponse

    agent_id = generate_agent_id()
    SqlAlchemyAgentStore(db_uri).create(
        agent_id, name="encoding-agent", bundle_location="test:///bundle"
    )
    store = SqlAlchemyConversationStore(db_uri)
    labels = {
        "note": 'caf\u00e9 \u2603 "quoted" \\ slash\nnew line',
        "_sa_hidden": "omitted",
        "_sample": "also omitted",
        "_SA_visible": "kept",
    }
    created = [
        store.create_conversation(
            agent_id=agent_id, title=f"Review \u00e9quipe {index}", labels=labels
        )
        for index in range(count)
    ]
    encoded: list[object] = []
    encode = routing.jsonable_encoder

    def record_encoding(value: object, **kwargs: Any) -> Any:
        encoded.append(value)
        return encode(value, **kwargs)

    # Spy on the real encoder: every extra traversal multiplies with page size.
    monkeypatch.setattr(routing, "jsonable_encoder", record_encoding)
    response = await client.get("/v1/sessions", params={"limit": 20})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/json"
    page = response.json()
    expected = list(reversed(created))[:20]
    assert [row["id"] for row in page["data"]] == [conv.id for conv in expected]
    assert page["object"] == "list"
    assert page["first_id"] == (expected[0].id if expected else None)
    assert page["last_id"] == (expected[-1].id if expected else None)
    assert page["has_more"] is (count > 20)
    assert page["page_boundary"] == (
        {
            "id": expected[-1].id,
            "created_at": expected[-1].created_at,
            "updated_at": expected[-1].updated_at,
        }
        if expected
        else None
    )
    for row, conv in zip(page["data"], expected, strict=True):
        assert row["title"] == conv.title
        assert row["labels"] == {"note": labels["note"], "_SA_visible": "kept"}
        assert "runner_id" not in row
        assert "family" not in row
    assert response.content == JSONResponse(page).body
    assert encoded == []


_SIDEBAR_LIST_PARAMS = {"order": "desc", "sort_by": "updated_at", "visibility": "mine"}


@pytest.fixture()
def distinct_store_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each store write a later timestamp so list order never rests on tie-breaks."""
    ticks = itertools.count(int(time.time()))
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: next(ticks)
    )


def _seed_sessions_behind_side_chats(
    db_uri: str, *, visible_count: int, side_chat_count: int, project: str | None = None
) -> set[str]:
    """Create visible sessions, then newer side chats; return the visible ids."""
    agent_id = generate_agent_id()
    SqlAlchemyAgentStore(db_uri).create(
        agent_id, name=f"side-chat-agent-{agent_id}", bundle_location="test:///bundle"
    )
    conv_store = SqlAlchemyConversationStore(db_uri)
    project_id = None
    if project:
        from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

        project_id = SqlAlchemyProjectStore(db_uri).create("a" * 32, project, None).id
    visible = {
        conv_store.create_conversation(agent_id=agent_id, project_id=project_id).id
        for _ in range(visible_count)
    }
    for _ in range(side_chat_count):
        conv_store.create_conversation(
            agent_id=agent_id, project_id=project_id, labels={SIDE_CHAT_LABEL_KEY: "1"}
        )
    return visible


@pytest.mark.parametrize(
    ("project", "limit", "visible_count", "side_chat_count", "before"),
    [
        pytest.param(None, 30, 14, 17, None, id="sidebar"),
        pytest.param(None, 30, 14, 17, "", id="sidebar-empty-before"),
        pytest.param("X", 20, 2, 20, None, id="project-folder"),
    ],
)
@pytest.mark.usefixtures("distinct_store_clock")
async def test_list_sessions_side_chats_do_not_take_page_slots(
    client: httpx.AsyncClient,
    db_uri: str,
    project: str | None,
    limit: int,
    visible_count: int,
    side_chat_count: int,
    before: str | None,
) -> None:
    """Newer hidden side chats leave a full page of visible sessions and accurate has_more.

    An empty ``before`` (``?before=``) behaves like omitting the cursor,
    including the page refill that a real ``before`` cursor disables.
    """
    visible = _seed_sessions_behind_side_chats(
        db_uri,
        visible_count=visible_count,
        side_chat_count=side_chat_count,
        project=project,
    )
    if project:
        # A newer session outside the folder must stay out of the folder's page.
        _seed_sessions_behind_side_chats(db_uri, visible_count=1, side_chat_count=0)
    params: dict[str, str | int] = {**_SIDEBAR_LIST_PARAMS, "limit": limit}
    if project:
        params["project"] = project
    if before is not None:
        params["before"] = before

    resp = await client.get("/v1/sessions", params=params)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {row["id"] for row in body["data"]} == visible
    assert body["has_more"] is False


def _spy_store_reads(
    monkeypatch: pytest.MonkeyPatch, between_reads: Callable[[], None] | None = None
) -> list[tuple[int, str | None]]:
    """Record each store page read's ``(limit, after)``; run ``between_reads`` after the first."""
    original = SqlAlchemyConversationStore.list_conversations
    reads: list[tuple[int, str | None]] = []

    def spy(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> Any:
        page = original(self, *args, **kwargs)
        reads.append((kwargs["limit"], kwargs.get("after")))
        if between_reads is not None and len(reads) == 1:
            between_reads()
        return page

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations", spy)
    return reads


@pytest.mark.usefixtures("distinct_store_clock")
async def test_list_sessions_side_chat_reread_is_bounded(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Side chats beyond the re-read budget give a short page that resumes from last_id."""
    from omnigent.server.routes.sessions import routes_core

    monkeypatch.setattr(routes_core, "_SIDE_CHAT_PAGE_REREADS", 1)
    visible = _seed_sessions_behind_side_chats(db_uri, visible_count=2, side_chat_count=6)
    reads = _spy_store_reads(monkeypatch)

    # The first read and one wider re-read cover only four of the six side chats.
    first = await client.get("/v1/sessions", params={**_SIDEBAR_LIST_PARAMS, "limit": 2})
    assert first.status_code == 200, first.text
    assert first.json()["data"] == []
    assert first.json()["has_more"] is True
    assert reads == [(2, None), (4, None)]

    cursor = first.json()["last_id"]
    second = await client.get(
        "/v1/sessions", params={**_SIDEBAR_LIST_PARAMS, "limit": 2, "after": cursor}
    )
    assert second.status_code == 200, second.text
    assert {row["id"] for row in second.json()["data"]} == visible
    assert second.json()["has_more"] is False
    assert reads[2:] == [(2, cursor), (4, cursor)]


def test_side_chat_reread_keeps_earlier_read_when_wider_read_overfills() -> None:
    """A wider read that writes overfilled leaves the earlier read's rows and cursor together."""
    from omnigent.server.routes.sessions import routes_core

    def conversation(conversation_id: str, *, side_chat: bool = False) -> Conversation:
        labels = {SIDE_CHAT_LABEL_KEY: "1"} if side_chat else {}
        return Conversation(
            id=conversation_id,
            created_at=1,
            updated_at=1,
            root_conversation_id=conversation_id,
            labels=labels,
        )

    first = PagedList(
        data=[conversation("kept"), conversation("hidden", side_chat=True)],
        first_id="kept",
        last_id="hidden",
        has_more=True,
    )
    overfilled = PagedList(
        data=[conversation("new-1"), conversation("new-2"), conversation("kept")],
        first_id="new-1",
        last_id="kept",
        has_more=True,
    )
    limits: list[int] = []

    def read_page(limit: int) -> PagedList[Conversation]:
        limits.append(limit)
        return first if len(limits) == 1 else overfilled

    page = routes_core._list_page_without_side_chats(read_page, 2, allow_reread=True)
    assert limits == [2, 3]
    assert [conv.id for conv in page.data] == ["kept"]
    assert (page.first_id, page.last_id, page.has_more) == ("kept", "hidden", True)


def test_side_chat_reread_skipped_when_page_hides_no_side_chats() -> None:
    """A short page with more rows that hid no side chats is read exactly once."""
    from omnigent.server.routes.sessions import routes_core

    def conversation(conversation_id: str, *, side_chat: bool = False) -> Conversation:
        labels = {SIDE_CHAT_LABEL_KEY: "1"} if side_chat else {}
        return Conversation(
            id=conversation_id,
            created_at=1,
            updated_at=1,
            root_conversation_id=conversation_id,
            labels=labels,
        )

    # A store that stops a search after a fixed budget: one row, a cursor, more behind it.
    budgeted = PagedList(
        data=[conversation("only")],
        first_id="only",
        last_id="only",
        has_more=True,
    )
    limits: list[int] = []

    def read_page(limit: int) -> PagedList[Conversation]:
        limits.append(limit)
        return budgeted

    page = routes_core._list_page_without_side_chats(read_page, 2, allow_reread=True)
    assert limits == [2]
    assert [conv.id for conv in page.data] == ["only"]
    assert (page.first_id, page.last_id, page.has_more) == ("only", "only", True)


def test_side_chat_reread_skipped_when_store_returns_short_page() -> None:
    """A store-bounded page with a side chat is read exactly once."""
    from omnigent.server.routes.sessions import routes_core

    def conversation(conversation_id: str, *, side_chat: bool = False) -> Conversation:
        labels = {SIDE_CHAT_LABEL_KEY: "1"} if side_chat else {}
        return Conversation(
            id=conversation_id,
            created_at=1,
            updated_at=1,
            root_conversation_id=conversation_id,
            labels=labels,
        )

    bounded = PagedList(
        data=[conversation("kept"), conversation("hidden", side_chat=True)],
        first_id="kept",
        last_id="hidden",
        has_more=True,
    )
    limits: list[int] = []

    def read_page(limit: int) -> PagedList[Conversation]:
        limits.append(limit)
        return bounded

    page = routes_core._list_page_without_side_chats(read_page, 3, allow_reread=True)
    assert limits == [3]
    assert [conv.id for conv in page.data] == ["kept"]
    assert (page.first_id, page.last_id, page.has_more) == ("kept", "hidden", True)


def test_side_chat_reread_stops_when_wider_read_hides_no_new_side_chats() -> None:
    """A wider read that comes back short without new side chats ends the re-reads."""
    from omnigent.server.routes.sessions import routes_core

    def conversation(conversation_id: str, *, side_chat: bool = False) -> Conversation:
        labels = {SIDE_CHAT_LABEL_KEY: "1"} if side_chat else {}
        return Conversation(
            id=conversation_id,
            created_at=1,
            updated_at=1,
            root_conversation_id=conversation_id,
            labels=labels,
        )

    first = PagedList(
        data=[conversation("kept"), conversation("hidden", side_chat=True)],
        first_id="kept",
        last_id="hidden",
        has_more=True,
    )
    # The wider range finds no side chats beyond the one already seen and still
    # returns short, so a third read at the same range would learn nothing.
    wider = PagedList(
        data=[conversation("newer"), conversation("hidden", side_chat=True)],
        first_id="newer",
        last_id="hidden",
        has_more=True,
    )
    limits: list[int] = []

    def read_page(limit: int) -> PagedList[Conversation]:
        limits.append(limit)
        return first if len(limits) == 1 else wider

    page = routes_core._list_page_without_side_chats(read_page, 2, allow_reread=True)
    assert limits == [2, 3]
    assert [conv.id for conv in page.data] == ["newer"]
    assert (page.first_id, page.last_id, page.has_more) == ("newer", "hidden", True)


@pytest.mark.usefixtures("distinct_store_clock")
@pytest.mark.parametrize(
    ("order", "change"),
    [
        pytest.param("desc", "delete", id="desc-side-chat-deleted"),
        pytest.param("desc", "move", id="desc-side-chat-moves-first"),
        pytest.param("asc", "move", id="asc-session-moves-last"),
    ],
)
async def test_list_sessions_reread_survives_rows_changing_between_reads(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    change: str,
) -> None:
    """A row deleted or re-sorted between reads neither fails, duplicates, nor drops sessions."""
    agent_id = generate_agent_id()
    SqlAlchemyAgentStore(db_uri).create(
        agent_id, name="side-chat-agent", bundle_location="test:///bundle"
    )
    conv_store = SqlAlchemyConversationStore(db_uri)

    def create(*, side_chat: bool = False) -> str:
        labels = {SIDE_CHAT_LABEL_KEY: "1"} if side_chat else None
        return conv_store.create_conversation(agent_id=agent_id, labels=labels).id

    # Creation order puts a side chat and one session on the first two-row read
    # and leaves the other session for the wider re-read.
    if order == "desc":
        older, changed, newer = create(), create(side_chat=True), create()
        visible = {older, newer}
    else:
        _side_chat, changed, newer = create(side_chat=True), create(), create()
        visible = {changed, newer}

    def change_row() -> None:
        if change == "delete":
            asyncio.run(conv_store.delete_conversation(changed))
            return
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                update(SqlConversation)
                .where(SqlConversation.id == changed)
                .values(updated_at=SqlConversation.updated_at + 3600)
            )

    reads = _spy_store_reads(monkeypatch, change_row)
    resp = await client.get(
        "/v1/sessions", params={**_SIDEBAR_LIST_PARAMS, "order": order, "limit": 2}
    )
    assert resp.status_code == 200, resp.text
    ids = [row["id"] for row in resp.json()["data"]]
    assert sorted(ids) == sorted(visible)
    assert resp.json()["has_more"] is False
    assert len(reads) == 2


# ── GET /v1/sessions/{id} (get snapshot) ────────────────────────────


async def test_get_session(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """Get a session by ID returns its snapshot."""
    resp = await client.get(f"/v1/sessions/{session_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == session_id


@pytest.mark.parametrize("failure", ["statement", "decode"])
async def test_get_session_survives_agent_row_read_failure(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """A failing agent-row read drops only the agent metadata; the snapshot and harness survive."""
    from sqlalchemy import text

    SqlAlchemyConversationStore(db_uri).update_conversation(session_id, harness_override="pi")
    # A read maker on the same engine joins the request's shared read scope, so
    # the failure aborts the shared transaction the way a real query failure would.
    read = make_managed_session_maker(get_or_create_engine(db_uri))

    def failing_get(self: SqlAlchemyAgentStore, agent_id: str | list[str]) -> None:
        if failure == "decode":
            # What decode_agent_kind raises for an unknown stored kind code.
            raise ValueError("unknown agent kind code")
        with read() as session:
            session.execute(text("SELECT * FROM table_that_does_not_exist"))

    # Fail both the metadata read and the snapshot builder's best-effort retry.
    monkeypatch.setattr(SqlAlchemyAgentStore, "get_many", failing_get)
    monkeypatch.setattr(SqlAlchemyAgentStore, "get", failing_get)
    resp = await client.get(f"/v1/sessions/{session_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == session_id
    assert body["harness"] == "pi"
    assert body.get("agent_name") is None
    assert body.get("llm_model") is None


async def test_get_session_reports_input_dropped_past_the_cap(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """Three messages past the cap are counted in the snapshot, and a drain clears the count."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    try:
        for i in range(cap + 3):
            pending_inputs.record(session_id, [{"type": "input_text", "text": f"m{i}"}])
        resp = await client.get(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dropped_pending_inputs"] == 3
        assert len(body["pending_inputs"]) == cap
        # Draining the queue through a resolve path clears the count without another access.
        while pending_inputs.resolve_oldest(session_id) is not None:
            pass
        assert pending_inputs.dropped_count(session_id) == 0
    finally:
        pending_inputs.reset_for_tests()


_OWNER = {"X-Forwarded-Email": "owner@example.test"}


async def _create_owned_session(auth_client: httpx.AsyncClient) -> str:
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    response = await post_session_bundle(
        auth_client.post, "/v1/sessions", build_agent_bundle(name="hello_world"), headers=_OWNER
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


async def test_get_session_reads_bound_agent_without_reverse_lookup(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _create_owned_session(auth_client)
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await auth_client.get(f"/v1/sessions/{session_id}", headers=_OWNER)

    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["agent_name"] == "hello_world"
    assert snapshot["side_chat_allowed"] is True
    assert sum("FROM agents" in sql for sql in statements) == 1
    assert not any("conversations.agent_id =" in sql for sql in statements)


def _count_rollbacks(monkeypatch: pytest.MonkeyPatch, module: object) -> list[None]:
    """Record each ``rollback_shared_reads`` call a route module makes.

    SQLite does not abort the transaction on a failed statement, so the recovery
    assertions alone only discriminate on PostgreSQL; this makes the rollback
    itself observable on every backend.
    """
    real_rollback = module.rollback_shared_reads  # type: ignore[attr-defined]
    calls: list[None] = []

    def counting_rollback() -> None:
        calls.append(None)
        real_rollback()

    monkeypatch.setattr(module, "rollback_shared_reads", counting_rollback)
    return calls


def _failing_statement(db_uri: str) -> None:
    """Fail one SQL statement on a read maker that joins the request's shared read scope."""
    from sqlalchemy import text

    with make_managed_session_maker(get_or_create_engine(db_uri))() as session:
        session.execute(text("SELECT * FROM table_that_does_not_exist"))


async def test_get_session_reads_owner_grant_after_agent_row_failure(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The side-chat owner read after a failed agent-row read still runs in the shared scope.

    On PostgreSQL the failure aborts the shared transaction, so the owner-grant
    read that follows only succeeds because the failure was rolled back.
    """
    session_id = await _create_owned_session(auth_client)

    def failing_get(self: SqlAlchemyAgentStore, agent_id: str | list[str]) -> None:
        _failing_statement(db_uri)

    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(SqlAlchemyAgentStore, "get_many", failing_get)
    monkeypatch.setattr(SqlAlchemyAgentStore, "get", failing_get)
    rollbacks = _count_rollbacks(monkeypatch, orchestration)
    resp = await auth_client.get(f"/v1/sessions/{session_id}", headers=_OWNER)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == session_id
    assert body.get("agent_name") is None
    assert body["side_chat_allowed"] is True
    assert len(rollbacks) == 1, "the failed agent-row read must roll the shared scope back"


_CREATED_PR = "https://github.com/example/app/pull/1"


def _seed_linked_pull_requests(db_uri: str, session_id: str, worked_on: int) -> None:
    """Link one created PR, seen first, then ``worked_on`` newer PRs the session worked on."""
    from omnigent.stores.session_pull_request_store import (
        PullRequestReport,
        SessionPullRequestStore,
    )

    def report(number: int, relationship: str, seen_at: float) -> PullRequestReport:
        return PullRequestReport(
            url=f"https://github.com/example/app/pull/{number}",
            provider="github",
            host="github.com",
            repository="example/app",
            number=number,
            relationship=relationship,  # type: ignore[arg-type]
            first_seen_at=seen_at,
            last_seen_at=seen_at,
            title="Add the parser" if relationship == "created" else None,
        )

    reports = [report(1, "created", 100.0)] + [
        report(number, "worked_on", 1_000.0 * number) for number in range(2, worked_on + 2)
    ]
    assert SessionPullRequestStore(db_uri).apply_report(session_id, reports) is not None


@pytest.mark.parametrize("pull_requests_limit", [0, 5])
async def test_list_sessions_recovers_between_batches_after_pull_request_read_failure(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    pull_requests_limit: int,
) -> None:
    """A failed PR read in one list batch leaves the next batch's reads working.

    PR reads are each batch's last read, so two one-row batches put the
    second batch's grant read after the failure; on PostgreSQL it succeeds only
    because the failure was rolled back. The driver fails the first batch's real
    PR SELECT, whether the summary read or, when listing PRs, ``read_many``.
    """
    from omnigent.server.routes.sessions import routes_core

    first_id = await _create_owned_session(auth_client)
    second_id = await _create_owned_session(auth_client)
    for session_id in (first_id, second_id):
        _seed_linked_pull_requests(db_uri, session_id, worked_on=0)
    monkeypatch.setattr(routes_core, "_SESSION_LIST_BATCH_SIZE", 1)
    engine = get_or_create_engine(db_uri)
    pull_request_reads: list[Any] = []

    def fail_first_pull_request_read(
        _conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any
    ) -> tuple[str, Any]:
        if statement.lstrip().startswith("SELECT") and "metadata.pull_requests" in statement:
            pull_request_reads.append(parameters)
            if len(pull_request_reads) == 1:
                # The database itself rejects it, so PostgreSQL aborts the transaction.
                statement = statement.replace(
                    "omnigent_conversation_metadata", "table_that_does_not_exist"
                )
        return statement, parameters

    rollbacks = _count_rollbacks(monkeypatch, routes_core)
    sa_event.listen(engine, "before_cursor_execute", fail_first_pull_request_read, retval=True)
    try:
        resp = await auth_client.get(
            "/v1/sessions?order=desc&sort_by=updated_at&limit=30&visibility=mine"
            f"&pull_requests_limit={pull_requests_limit}",
            headers=_OWNER,
        )
    finally:
        sa_event.remove(engine, "before_cursor_execute", fail_first_pull_request_read)
    assert resp.status_code == 200, resp.text
    listed = resp.json()["data"]
    rows = {row["id"]: row for row in listed}
    assert set(rows) == {first_id, second_id}
    assert len(pull_request_reads) == 2, "expected one PR read per one-row batch"
    assert len(rollbacks) == 1, "the failed PR read must roll the shared scope back"
    # One-row batches are read and listed in page order.
    failed_id, read_id = (row["id"] for row in listed)
    assert "pull_request" not in rows[failed_id]
    assert rows[read_id]["pull_request"]["url"] == _CREATED_PR
    if pull_requests_limit:
        assert "pull_requests" not in rows[failed_id]
        assert [pr["url"] for pr in rows[read_id]["pull_requests"]] == [_CREATED_PR]


async def _session_tool(
    auth_client: httpx.AsyncClient, tool_name: str, arguments: dict[str, Any], caller: str
) -> dict[str, Any]:
    from omnigent.runner.tool_dispatch import execute_tool

    auth_client.headers.update(_OWNER)
    output = await execute_tool(
        tool_name=tool_name,
        arguments=json.dumps(arguments),
        server_client=auth_client,
        conversation_id=caller,
    )
    return json.loads(output)


async def test_session_tools_report_linked_pull_requests_created_first(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """An agent can tell which session created a PR from the session tools alone."""
    linked_id = await _create_owned_session(auth_client)
    unlinked_id = await _create_owned_session(auth_client)
    third_id = await _create_owned_session(auth_client)
    _seed_linked_pull_requests(db_uri, linked_id, worked_on=6)
    _seed_linked_pull_requests(db_uri, third_id, worked_on=0)

    with recorded_statements(db_uri, own_work_only=True) as statements:
        listed = await _session_tool(auth_client, "sys_session_list", {}, caller=unlinked_id)
    pull_request_reads = [sql for sql in statements if "metadata.pull_requests" in sql]
    assert len(pull_request_reads) == 1, "one PR read covers the whole page"

    rows = {row["session_id"]: row for row in listed["sessions"]}
    assert set(rows) == {linked_id, unlinked_id, third_id}
    linked = rows[linked_id]
    assert linked["pull_request_count"] == 7
    assert len(linked["pull_requests"]) == 5
    assert linked["pull_requests"][0] == {
        "url": _CREATED_PR,
        "repository": "example/app",
        "number": 1,
        "relationship": "created",
        "title": "Add the parser",
    }
    # The newest worked-on PRs fill the rest; none has a known title or state.
    assert [pr["number"] for pr in linked["pull_requests"][1:]] == [7, 6, 5, 4]
    assert {pr["relationship"] for pr in linked["pull_requests"][1:]} == {"worked_on"}
    assert rows[third_id]["pull_request_count"] == 1
    assert "pull_requests" not in rows[unlinked_id]
    assert "pull_request_count" not in rows[unlinked_id]

    info = await _session_tool(
        auth_client, "sys_session_get_info", {"session_id": linked_id}, caller=unlinked_id
    )
    assert info["pull_request_count"] == 7
    assert info["pull_requests"] == linked["pull_requests"]
    unlinked_info = await _session_tool(
        auth_client, "sys_session_get_info", {"session_id": unlinked_id}, caller=unlinked_id
    )
    assert "pull_requests" not in unlinked_info
    assert "pull_request_count" not in unlinked_info


async def test_listing_pull_requests_keeps_summaries_and_bounds_the_page(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Listed PRs leave the summary fields as they were and only expand bounded pages."""
    session_id = await _create_owned_session(auth_client)
    unlinked_id = await _create_owned_session(auth_client)
    _seed_linked_pull_requests(db_uri, session_id, worked_on=2)
    query = "/v1/sessions?visibility=mine&limit=100"
    plain = await auth_client.get(query, headers=_OWNER)
    expanded = await auth_client.get(f"{query}&pull_requests_limit=5", headers=_OWNER)
    assert plain.status_code == expanded.status_code == 200, expanded.text
    plain_rows = {row["id"]: row for row in plain.json()["data"]}
    expanded_rows = {row["id"]: row for row in expanded.json()["data"]}
    assert all("pull_requests" not in row for row in plain_rows.values())
    linked_prs = expanded_rows[session_id].pop("pull_requests")
    assert [pr["number"] for pr in linked_prs] == [1, 3, 2]
    # A session without PRs gains no key, and summary fields are unchanged.
    assert expanded_rows == plain_rows
    assert set(expanded_rows) == {session_id, unlinked_id}

    for unbounded in ("limit=101", "limit=100&expand_families=true"):
        refused = await auth_client.get(
            f"/v1/sessions?visibility=mine&{unbounded}&pull_requests_limit=5", headers=_OWNER
        )
        assert refused.status_code == 400, (unbounded, refused.text)
        # Without the param the same page is served as before.
        unchanged = await auth_client.get(
            f"/v1/sessions?visibility=mine&{unbounded}", headers=_OWNER
        )
        assert unchanged.status_code == 200, (unbounded, unchanged.text)
        assert all("pull_requests" not in row for row in unchanged.json()["data"])
    # Its 1000-row scan doesn't ask for PRs, so the server doesn't refuse it.
    created = await _session_tool(
        auth_client, "sys_session_list", {"created_by_this_session": True}, caller=session_id
    )
    # A refused page would come back as "has_more" with no rows.
    assert created == {"sub_agents": [], "sessions": []}


async def test_a_full_page_keeps_pull_requests_under_the_d1_bind_cap(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 100-session page keeps every summary and listed PR when its database caps binds at 100."""
    from omnigent.db.utils import D1_MAX_BOUND_PARAMETERS

    session_ids = [await _create_owned_session(auth_client) for _ in range(100)]
    for session_id in session_ids:
        _seed_linked_pull_requests(db_uri, session_id, worked_on=1)
    engine = get_or_create_engine(db_uri)
    pull_request_reads: list[int] = []

    def enforce_d1_cap(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "metadata.pull_requests" in statement:
            pull_request_reads.append(len(parameters))
            if len(parameters) > D1_MAX_BOUND_PARAMETERS:
                raise RuntimeError("too many SQL variables")

    monkeypatch.setattr(engine.dialect, "name", "cloudflare_d1")
    sa_event.listen(engine, "before_cursor_execute", enforce_d1_cap)
    try:
        query = "/v1/sessions?visibility=mine&limit=100"
        plain = await auth_client.get(query, headers=_OWNER)
        expanded = await auth_client.get(f"{query}&pull_requests_limit=5", headers=_OWNER)
    finally:
        sa_event.remove(engine, "before_cursor_execute", enforce_d1_cap)
    assert plain.status_code == expanded.status_code == 200, expanded.text
    assert pull_request_reads == [D1_MAX_BOUND_PARAMETERS, 2] * 2
    for response in (plain, expanded):
        rows = {row["id"]: row for row in response.json()["data"]}
        assert set(rows) == set(session_ids)
        for row in rows.values():
            assert row["pull_request"]["number"] == 2, row
            assert row["additional_pull_request_numbers"] == [1], row
    for row in expanded.json()["data"]:
        assert [pr["number"] for pr in row["pull_requests"]] == [1, 2], row


async def test_get_session_not_found(client: httpx.AsyncClient) -> None:
    """Getting a nonexistent session returns 404."""
    resp = await client.get("/v1/sessions/4fe12335002377c209e501c3fe3bcffc")
    assert resp.status_code == 404


# ── DELETE /v1/sessions/{id} ────────────────────────────────────────


async def test_delete_session(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """Deleting a session removes its viewers' read state without touching other sessions."""
    with _read_state_for_removal(session_id) as (other_id, other_revision):
        resp = await client.delete(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["deleted"] is True
        assert sessions_module._read_state_revision.get(session_id) is None
        for viewer in (None, "viewer@example.test"):
            assert sessions_module._read_state_entry(viewer, session_id) == (None, False, None)
        assert sessions_module._read_state_entry(None, other_id) == (200, False, other_revision)


async def test_delete_session_survives_blob_delete_failure(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing attachment blob delete is logged; the session is still deleted."""
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    file_store = SqlAlchemyFileStore(db_uri)
    file_ids = [
        file_store.create(f"f{i}.txt", 1, "text/plain", session_id=session_id).id for i in range(3)
    ]
    attempted: list[str] = []

    def flaky_delete(self: LocalArtifactStore, key: str) -> None:
        del self
        attempted.append(key)
        if key == file_ids[0]:
            raise RuntimeError("Barnacle 500")

    with (
        patch.object(LocalArtifactStore, "delete", flaky_delete),
        caplog.at_level(logging.WARNING),
    ):
        resp = await client.delete(f"/v1/sessions/{session_id}")

    assert resp.status_code == 200
    assert resp.json()["deleted"] is True
    assert sorted(attempted) == sorted(file_ids)
    assert (await client.get(f"/v1/sessions/{session_id}")).status_code == 404
    assert f"Failed to delete attachment blob {file_ids[0]} for session" in caplog.text
    assert "RuntimeError" in caplog.text


async def test_delete_session_removes_sub_agent_files(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting a parent removes the files of every sub-agent deleted with it.

    Covers two children's uploads, a child's copy of a parent file (what
    ``sys_session_send`` with ``file_ids`` makes) and a grandchild's upload,
    while a blob another session still shares, as a fork's row does, stays.
    One-row batches and one-child pages make the cleanup cross both bounds.
    """
    from omnigent.server.routes._sessions import helpers as session_helpers
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    monkeypatch.setattr(session_helpers, "_SESSION_FILE_DELETE_BATCH_SIZE", 1)
    monkeypatch.setattr(session_helpers, "_DESCENDANT_PAGE_SIZE", 1)
    conv_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    child = conv_store.create_conversation(
        kind="sub_agent", title="worker:notes", parent_conversation_id=session_id
    )
    sibling = conv_store.create_conversation(
        kind="sub_agent", title="worker:review", parent_conversation_id=session_id
    )
    grandchild = conv_store.create_conversation(
        kind="sub_agent", title="worker:deep", parent_conversation_id=child.id
    )
    uploaded: dict[str, str] = {}
    for owner in (session_id, child.id, sibling.id, grandchild.id):
        resp = await client.post(
            f"/v1/sessions/{owner}/resources/files",
            files={"file": ("notes.txt", owner.encode(), "text/plain")},
        )
        assert resp.status_code == 201, resp.text
        uploaded[owner] = resp.json()["id"]
    copied = await client.post(
        f"/v1/sessions/{child.id}/resources/files:copy",
        json={"source_session_id": session_id, "file_ids": [uploaded[session_id]]},
    )
    assert copied.status_code == 200, copied.text
    copy_id = copied.json()["mapping"][uploaded[session_id]]["new_id"]
    other = conv_store.create_conversation(title="fork")
    file_store.create(
        "notes.txt", 1, "text/plain", session_id=other.id, blob_key=uploaded[session_id]
    )
    artifacts = tmp_path / "artifacts"

    resp = await client.delete(f"/v1/sessions/{session_id}")

    assert resp.status_code == 200, resp.text
    owners = (session_id, child.id, sibling.id, grandchild.id)
    assert [owner for owner in owners if file_store.list(owner).data] == []
    blob_keys = (uploaded[child.id], uploaded[sibling.id], uploaded[grandchild.id], copy_id)
    assert [key for key in blob_keys if (artifacts / key).exists()] == []
    assert (artifacts / uploaded[session_id]).exists()


async def test_delete_session_keeps_cleaning_files_after_a_sub_agent_failure(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A store failure on one sub-agent's files is logged; the rest are still cleaned.

    The failing sub-agent is listed first, so the healthy one is cleaned after it.
    """
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    conv_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    failing = conv_store.create_conversation(
        kind="sub_agent", title="worker:a", parent_conversation_id=session_id
    )
    healthy = conv_store.create_conversation(
        kind="sub_agent", title="worker:b", parent_conversation_id=session_id
    )
    uploaded: dict[str, str] = {}
    for owner in (session_id, failing.id, healthy.id):
        resp = await client.post(
            f"/v1/sessions/{owner}/resources/files",
            files={"file": ("notes.txt", owner.encode(), "text/plain")},
        )
        assert resp.status_code == 201, resp.text
        uploaded[owner] = resp.json()["id"]
    original_batch = SqlAlchemyFileStore.delete_session_files_batch
    original_page = SqlAlchemyConversationStore.list_child_conversation_ids_page
    attempted: list[str] = []

    def batch_failing_for_one_session(
        self: SqlAlchemyFileStore, owner_id: str, *, limit: int
    ) -> tuple[int, list[str]]:
        attempted.append(owner_id)
        if owner_id == failing.id:
            raise RuntimeError("database unavailable")
        return original_batch(self, owner_id, limit=limit)

    def failing_child_first(
        self: SqlAlchemyConversationStore, parent_id: str, **kwargs: Any
    ) -> list[tuple[str, int]]:
        page = original_page(self, parent_id, **kwargs)
        return sorted(page, key=lambda row: row[0] != failing.id)

    with (
        patch.object(
            SqlAlchemyFileStore, "delete_session_files_batch", batch_failing_for_one_session
        ),
        patch.object(
            SqlAlchemyConversationStore, "list_child_conversation_ids_page", failing_child_first
        ),
        caplog.at_level(logging.WARNING),
    ):
        resp = await client.delete(f"/v1/sessions/{session_id}")

    assert resp.status_code == 200, resp.text
    assert attempted == [session_id, failing.id, healthy.id]
    assert [owner for owner in (session_id, healthy.id) if file_store.list(owner).data] == []
    artifacts = tmp_path / "artifacts"
    assert not (artifacts / uploaded[session_id]).exists()
    assert not (artifacts / uploaded[healthy.id]).exists()
    assert f"Failed to delete the file rows of session {failing.id}" in caplog.text
    assert "RuntimeError" in caplog.text


async def test_delete_session_keeps_the_session_when_its_file_rows_cannot_be_deleted(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    tmp_path: Path,
) -> None:
    """A store failure on the session's own file rows fails the delete, keeping it to retry."""
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    resp = await client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("notes.txt", b"notes", "text/plain")},
    )
    assert resp.status_code == 201, resp.text
    file_id = resp.json()["id"]

    def failing_batch(
        self: SqlAlchemyFileStore, owner_id: str, *, limit: int
    ) -> tuple[int, list[str]]:
        del self, owner_id, limit
        raise RuntimeError("database unavailable")

    with (
        patch.object(SqlAlchemyFileStore, "delete_session_files_batch", failing_batch),
        pytest.raises(RuntimeError, match="database unavailable"),
    ):
        await client.delete(f"/v1/sessions/{session_id}")

    assert (await client.get(f"/v1/sessions/{session_id}")).status_code == 200
    assert [f.id for f in SqlAlchemyFileStore(db_uri).list(session_id).data] == [file_id]
    assert (tmp_path / "artifacts" / file_id).exists()


async def test_delete_session_checks_blobs_only_once_its_rows_are_gone(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared-blob checks wait for the session's last batch, so none scans its own rows."""
    from omnigent.server.routes._sessions import helpers as session_helpers
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    monkeypatch.setattr(session_helpers, "_SESSION_FILE_DELETE_BATCH_SIZE", 1)
    file_store = SqlAlchemyFileStore(db_uri)
    file_ids = []
    for index in range(3):
        resp = await client.post(
            f"/v1/sessions/{session_id}/resources/files",
            files={"file": (f"notes-{index}.txt", b"notes", "text/plain")},
        )
        assert resp.status_code == 201, resp.text
        file_ids.append(resp.json()["id"])
    original_check = SqlAlchemyFileStore.is_blob_key_orphaned
    rows_left_at_check: list[int] = []

    def recording_check(self: SqlAlchemyFileStore, blob_key: str) -> bool:
        rows_left_at_check.append(len(file_store.list(session_id).data))
        return original_check(self, blob_key)

    with patch.object(SqlAlchemyFileStore, "is_blob_key_orphaned", recording_check):
        resp = await client.delete(f"/v1/sessions/{session_id}")

    assert resp.status_code == 200, resp.text
    assert rows_left_at_check == [0, 0, 0]
    assert [key for key in file_ids if (tmp_path / "artifacts" / key).exists()] == []


async def test_delete_session_cleans_other_branches_when_one_cannot_be_listed(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sub-agent whose children can't be listed is still cleaned, and so are its siblings."""
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    conv_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    unlistable = conv_store.create_conversation(
        kind="sub_agent", title="worker:a", parent_conversation_id=session_id
    )
    sibling = conv_store.create_conversation(
        kind="sub_agent", title="worker:b", parent_conversation_id=session_id
    )
    uploaded: dict[str, str] = {}
    for owner in (session_id, unlistable.id, sibling.id):
        resp = await client.post(
            f"/v1/sessions/{owner}/resources/files",
            files={"file": ("notes.txt", owner.encode(), "text/plain")},
        )
        assert resp.status_code == 201, resp.text
        uploaded[owner] = resp.json()["id"]
    original_page = SqlAlchemyConversationStore.list_child_conversation_ids_page

    def page_failing_for_one_parent(
        self: SqlAlchemyConversationStore, parent_id: str, **kwargs: Any
    ) -> list[tuple[str, int]]:
        if parent_id == unlistable.id:
            raise RuntimeError("database unavailable")
        return original_page(self, parent_id, **kwargs)

    with (
        patch.object(
            SqlAlchemyConversationStore,
            "list_child_conversation_ids_page",
            page_failing_for_one_parent,
        ),
        caplog.at_level(logging.WARNING),
    ):
        resp = await client.delete(f"/v1/sessions/{session_id}")

    assert resp.status_code == 200, resp.text
    owners = (session_id, unlistable.id, sibling.id)
    assert [owner for owner in owners if file_store.list(owner).data] == []
    artifacts = tmp_path / "artifacts"
    assert [owner for owner in owners if (artifacts / uploaded[owner]).exists()] == []
    assert f"Failed to list the sub-agents of session {unlistable.id}" in caplog.text


async def test_delete_session_not_found(client: httpx.AsyncClient) -> None:
    """Deleting a nonexistent session returns 404."""
    resp = await client.delete("/v1/sessions/4fe12335002377c209e501c3fe3bcffc")
    assert resp.status_code == 404


async def test_delete_running_session_attempts_stop(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """Deleting a running session calls ``_stop_session_via_runner``."""
    mock_stop = AsyncMock(return_value=True)
    sessions_module._session_status_cache[session_id] = "running"
    try:
        with patch.object(sessions_module, "_stop_session_via_runner", mock_stop):
            resp = await client.delete(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        mock_stop.assert_awaited_once()
    finally:
        sessions_module._session_status_cache.pop(session_id, None)


async def test_delete_idle_session_with_background_tasks_attempts_stop(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """An idle session with live background shells is still stopped.

    Regression test: the sidebar rollup deliberately reads such a session
    as ``idle`` — the turn ended and it takes a new message immediately —
    so a stop gate keyed on that rollup alone would skip the runner and
    leave the shells running past the delete.
    """
    mock_stop = AsyncMock(return_value=True)
    sessions_module._session_status_cache[session_id] = "idle"
    sessions_module._session_background_task_count_cache[session_id] = 1
    try:
        with patch.object(sessions_module, "_stop_session_via_runner", mock_stop):
            resp = await client.delete(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        mock_stop.assert_awaited_once()
        assert mock_stop.await_args is not None
        assert mock_stop.await_args.args[0] == session_id
    finally:
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._session_background_task_count_cache.pop(session_id, None)


async def test_delete_idle_parent_stops_running_child(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """Deleting an idle parent with a running child stops the child.

    Regression test: ``_best_effort_stop`` previously used the child
    rollup only to decide whether to act, then always issued the stop
    against the parent's own session id. A parent that has already gone
    idle while its sub-agent child keeps running would get a no-op stop,
    then the recursive subtree delete would remove the child's row while
    its runner process kept running, orphaning it.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:auth",
        parent_conversation_id=session_id,
    )

    mock_stop = AsyncMock(return_value=True)
    sessions_module._session_status_cache[child.id] = "running"
    try:
        with patch.object(sessions_module, "_stop_session_via_runner", mock_stop):
            resp = await client.delete(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        # The child must be the one stopped, not the (idle) parent.
        mock_stop.assert_awaited_once()
        assert mock_stop.await_args is not None
        assert mock_stop.await_args.args[0] == child.id
    finally:
        sessions_module._session_status_cache.pop(child.id, None)


async def test_delete_idle_parent_stops_running_grandchild(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """Deleting an idle parent stops a running grandchild too.

    Regression test: ``_best_effort_stop`` used to walk only direct
    children, one level down. A sub-agent that itself spawns a sub-agent
    (parent -> child -> grandchild) with the child now idle but the
    grandchild still running was invisible to that one-level check, so
    the grandchild kept running unstopped -- the same bug as the direct-
    child case, just one generation deeper. ``delete_conversation``'s
    recursive subtree delete has no such depth limit, so the stop logic
    must match it.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    child = conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:auth",
        parent_conversation_id=session_id,
    )
    grandchild = conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:citations",
        parent_conversation_id=child.id,
    )

    mock_stop = AsyncMock(return_value=True)
    sessions_module._session_status_cache[grandchild.id] = "running"
    try:
        with patch.object(sessions_module, "_stop_session_via_runner", mock_stop):
            resp = await client.delete(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        # The grandchild must be the one stopped, not the idle parent/child.
        mock_stop.assert_awaited_once()
        assert mock_stop.await_args is not None
        assert mock_stop.await_args.args[0] == grandchild.id
    finally:
        sessions_module._session_status_cache.pop(grandchild.id, None)


async def test_delete_proceeds_when_stop_fails(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """Delete succeeds even when the runner stop raises."""
    mock_stop = AsyncMock(side_effect=ConnectionError("runner gone"))
    sessions_module._session_status_cache[session_id] = "running"
    try:
        with patch.object(sessions_module, "_stop_session_via_runner", mock_stop):
            resp = await client.delete(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
    finally:
        sessions_module._session_status_cache.pop(session_id, None)


async def test_delete_session_calls_full_runner_teardown(
    client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server-side delete calls DELETE /v1/sessions/{id} on the runner.

    The old code called DELETE /v1/sessions/{id}/resources — the partial
    cleanup endpoint — which left session caches and the live comment relay
    alive after deletion. Full runner teardown must be invoked instead so
    nothing outlives the session.
    """
    deleted_paths: list[str] = []

    def _capture(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            deleted_paths.append(request.url.path)
        return httpx.Response(200, json={"deleted": True})

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_capture),
        base_url="http://runner",
    )

    async def _get_runner(
        session_id: str,
        runner_router: object,
        *,
        conversation: object,
        for_control: bool = False,
    ) -> httpx.AsyncClient:
        assert for_control
        return fake_runner

    monkeypatch.setattr(
        sessions_module,
        "_get_runner_client",
        _get_runner,
    )
    try:
        resp = await client.delete(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
    finally:
        await fake_runner.aclose()

    assert deleted_paths == [f"/v1/sessions/{session_id}"], (
        f"server-side delete should call full runner teardown, got: {deleted_paths}"
    )


@pytest.mark.posix_only
async def test_delete_session_reaps_child_that_ignores_sigterm(
    client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nested delete deadlines allow forced exit after the full SIGTERM grace period."""
    ready_file = tmp_path / "child-ready"
    server = OpenCodeNativeServer(
        bridge_dir=tmp_path / "bridge",
        workspace=tmp_path,
        opencode_path=sys.executable,
        verify_version=False,
    )
    child_code = (
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "Path(sys.argv[1]).touch()\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(
        server, "build_argv", lambda: [sys.executable, "-c", child_code, str(ready_file)]
    )
    readiness_started = asyncio.Event()

    async def parked_readiness() -> None:
        while not ready_file.exists():
            await asyncio.sleep(0.01)
        readiness_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(server, "_wait_until_ready", parked_readiness)

    async def parked_resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        await server.start()
        raise AssertionError("startup should be cancelled")

    runner_app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=parked_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    runner_transport = httpx.ASGITransport(app=runner_app)

    async def dispatch(request: httpx.Request) -> httpx.Response:
        # ASGITransport does not enforce HTTP timeouts itself.
        try:
            return await asyncio.wait_for(
                runner_transport.handle_async_request(request),
                timeout=request.extensions["timeout"]["read"],
            )
        except TimeoutError as exc:
            raise httpx.ReadTimeout("runner cleanup timed out", request=request) from exc

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(dispatch), base_url="http://runner", timeout=30.0
    ) as runner_client:

        async def get_runner(
            session_id: str,
            runner_router: object,
            *,
            conversation: object,
            for_control: bool = False,
        ) -> httpx.AsyncClient:
            assert for_control
            return runner_client

        monkeypatch.setattr(sessions_module, "_get_runner_client", get_runner)
        create_request = asyncio.create_task(
            runner_client.post(
                "/v1/sessions", json={"session_id": session_id, "agent_id": "ag_cleanup"}
            )
        )
        try:
            await asyncio.wait_for(readiness_started.wait(), timeout=5.0)
            process = server.process
            assert process is not None
            with caplog.at_level(logging.WARNING):
                response = await client.delete(f"/v1/sessions/{session_id}")
            assert response.status_code == 200
            assert process.returncode == -signal.SIGKILL
            assert server.process is None
            assert "did not finish within" not in caplog.text
            assert "Runner cleanup failed" not in caplog.text
        finally:
            create_request.cancel()
            if server.process is not None and server.process.poll() is None:
                server.process.kill()
                await asyncio.to_thread(server.process.wait, 5)
            await asyncio.gather(create_request, return_exceptions=True)


# ── PATCH /v1/sessions/{id} ─────────────────────────────────────────


async def test_patch_session_title(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """Patching a session's title returns the updated session."""
    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"title": "New Title"},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200


async def test_patch_session_title_enforces_user_limit(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """Manual titles accept 200 characters and reject 201."""
    accepted = "x" * USER_SESSION_TITLE_MAX_CHARS
    resp = await client.patch(f"/v1/sessions/{session_id}", json={"title": accepted})
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == accepted

    resp = await client.patch(f"/v1/sessions/{session_id}", json={"title": accepted + "x"})
    assert resp.status_code == 422, resp.text


async def test_patch_session_not_found(client: httpx.AsyncClient) -> None:
    """Patching a nonexistent session returns 404."""
    resp = await client.patch(
        "/v1/sessions/4fe12335002377c209e501c3fe3bcffc",
        json={"title": "New Title"},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 404


# ── GET /v1/sessions/projects ────────────────────────────────────────


async def test_list_projects_empty(client: httpx.AsyncClient) -> None:
    """No project store is configured, so the project list is empty."""
    resp = await client.get("/v1/sessions/projects")
    assert resp.status_code == 200
    assert resp.json() == []


# ── GET /v1/sessions?project= (filter) ───────────────────────────────


async def test_list_sessions_filtered_by_project(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """``?project=X`` returns only sessions in that project."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    # GET /v1/sessions filters has_agent_id=True, so bind the conversations to
    # a seeded agent — otherwise the list comes back empty.
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="project-agent", bundle_location="test:///bundle")
    filed = conv_store.create_conversation(agent_id=agent_id)
    conv_store.create_conversation(agent_id=agent_id)  # unfiled
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    project = SqlAlchemyProjectStore(db_uri).create("a" * 32, "X", None)
    conv_store.set_conversation_project(filed.id, project.id)

    resp = await client.get("/v1/sessions?project=X")
    assert resp.status_code == 200
    ids = [s["id"] for s in resp.json()["data"]]
    assert ids == [filed.id]


async def test_list_sessions_empty_project_returns_unfiled(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """``?project=`` (empty) returns only sessions with no project id."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="project-agent", bundle_location="test:///bundle")
    filed = conv_store.create_conversation(agent_id=agent_id)
    unfiled = conv_store.create_conversation(agent_id=agent_id)
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    project = SqlAlchemyProjectStore(db_uri).create("a" * 32, "X", None)
    conv_store.set_conversation_project(filed.id, project.id)

    resp = await client.get("/v1/sessions?project=")
    assert resp.status_code == 200
    ids = [s["id"] for s in resp.json()["data"]]
    assert unfiled.id in ids
    assert filed.id not in ids


# ── PATCH /v1/sessions/{id} project label ────────────────────────────


async def test_patch_session_sets_project_label(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """PATCH with ``labels: {project: X}`` upserts the project label."""
    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {"omni_project": "Sprint 42"}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200

    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert conv.labels.get("omni_project") == "Sprint 42"


async def test_patch_session_empty_project_removes_label(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """PATCH with ``labels: {project: ""}`` removes the project label rather
    than persisting an empty value — so the session returns to Unfiled."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_store.set_labels(session_id, {"omni_project": "Sprint 42"})

    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {"omni_project": ""}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200

    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert "omni_project" not in conv.labels


# ── Pinned session label (omnigent.pinned) ───────────────────────────


async def test_patch_session_pins_and_unpins(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """PATCH with the canonical ``labels: {"omnigent.pinned": <pin-time>}`` pins
    the session for the CALLER: the server rewrites it to the per-user key
    ``omnigent.pinned.<user>`` in storage (so it doesn't pin for others), and an
    empty value deletes that per-user key (unpin)."""
    from omnigent.stores.conversation_store import pinned_label_key

    conv_store = SqlAlchemyConversationStore(db_uri)
    # No auth header on this client ⇒ the single-user ``local`` identity.
    user_key = pinned_label_key(None)

    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {"omnigent.pinned": "1721760000000"}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    # Stored under the per-user key, NOT the bare canonical key.
    assert conv.labels.get(user_key) == "1721760000000"
    assert "omnigent.pinned" not in conv.labels
    # …but the response collapses it back to the canonical key for the caller.
    assert resp.json()["labels"].get("omnigent.pinned") == "1721760000000"

    # Unpin: empty string clears the per-user key.
    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {"omnigent.pinned": ""}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert user_key not in conv.labels


async def test_archiving_clears_the_callers_pin(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """Archiving a session drops the caller's own pin: a pinned row shouldn't
    linger if the session is later unarchived. Only the requester's per-user key
    is cleared."""
    from omnigent.stores.conversation_store import pinned_label_key

    conv_store = SqlAlchemyConversationStore(db_uri)
    user_key = pinned_label_key(None)

    # Pin, then archive.
    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {"omnigent.pinned": "1721760000000"}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert conv.labels.get(user_key) == "1721760000000"

    with _read_state_for_removal(session_id) as (other_id, other_revision):
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"archived": True},
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 200
        conv = conv_store.get_conversation(session_id)
        assert conv is not None
        assert conv.archived is True
        assert user_key not in conv.labels
        assert sessions_module._read_state_revision.get(session_id) is None
        for viewer in (None, "viewer@example.test"):
            assert sessions_module._read_state_entry(viewer, session_id) == (None, False, None)
        assert sessions_module._read_state_entry(None, other_id) == (200, False, other_revision)


async def test_archiving_wins_over_a_same_request_pin(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """A single PATCH carrying both ``archived: true`` and a pin is
    contradictory; archive is authoritative. The pin-clear runs after the label
    upsert, so the session ends up archived and unpinned, not re-pinned."""
    from omnigent.stores.conversation_store import pinned_label_key

    conv_store = SqlAlchemyConversationStore(db_uri)
    user_key = pinned_label_key(None)

    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"archived": True, "labels": {"omnigent.pinned": "1721760000000"}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert conv.archived is True
    assert user_key not in conv.labels


@pytest.mark.parametrize("prefix", ["omnigent.pinned", "omnigent.muted"])
async def test_patch_rejects_client_supplied_per_user_pin_key(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    prefix: str,
) -> None:
    """A client may only write the bare canonical pin or mute key. A suffixed
    ``<key>.<user>`` is server-derived — accepting one would let a caller
    pin or mute a shared session for another user. It must be rejected, and
    nothing persisted."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    suffixed = f"{prefix}.bob@example.com"

    for value in ("1721760000000", ""):
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"labels": {suffixed: value}},
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert suffixed not in conv.labels


_OTHER_VIEWER = {"X-Forwarded-Email": "bob@example.test"}


@pytest.mark.parametrize("create_from", ["bundle", "agent"])
async def test_session_created_muted_is_muted_for_its_creator_alone(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    create_from: str,
) -> None:
    """Both create routes accept the mute a PATCH accepts, and scope it the same way."""
    from omnigent.server.auth import LEVEL_READ
    from omnigent.stores.conversation_store import muted_label_key
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    labels = {"omnigent.muted": "1", "team": "integrations"}
    created = await post_session_bundle(
        auth_client.post,
        "/v1/sessions",
        build_agent_bundle(name="hello_world"),
        metadata={"labels": labels} if create_from == "bundle" else None,
        headers=_OWNER,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    if create_from == "agent":
        source = await auth_client.get(f"/v1/sessions/{session_id}", headers=_OWNER)
        created = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": source.json()["agent_id"], "labels": labels},
            headers=_OWNER,
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        assert created.json()["labels"]["omnigent.muted"] == "1"

    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    # Stored under the creator's own key, as a PATCH stores it, and the other label is kept.
    assert conv.labels[muted_label_key("owner@example.test")] == "1"
    assert "omnigent.muted" not in conv.labels
    assert conv.labels["team"] == "integrations"

    owner_view = await auth_client.get(f"/v1/sessions/{session_id}", headers=_OWNER)
    assert owner_view.json()["labels"]["omnigent.muted"] == "1"
    listed = await auth_client.get("/v1/sessions", headers=_OWNER)
    row = next(row for row in listed.json()["data"] if row["id"] == session_id)
    assert row["labels"]["omnigent.muted"] == "1"

    # Someone the session is later shared with does not find it muted.
    SqlAlchemyPermissionStore(db_uri).ensure_user("bob@example.test")
    SqlAlchemyPermissionStore(db_uri).grant("bob@example.test", session_id, LEVEL_READ)
    other_view = await auth_client.get(f"/v1/sessions/{session_id}", headers=_OTHER_VIEWER)
    assert other_view.status_code == 200, other_view.text
    assert "omnigent.muted" not in other_view.json()["labels"]

    # Unmuting is the PATCH the web app already sends.
    unmuted = await auth_client.patch(
        f"/v1/sessions/{session_id}", json={"labels": {"omnigent.muted": ""}}, headers=_OWNER
    )
    assert unmuted.status_code == 200, unmuted.text
    assert "omnigent.muted" not in unmuted.json()["labels"]


@pytest.mark.parametrize("value", ["", None], ids=["empty", "absent"])
async def test_session_created_without_a_mute_is_not_muted(
    client: httpx.AsyncClient,
    db_uri: str,
    value: str | None,
) -> None:
    """An empty mute, which is how a PATCH unmutes, leaves a new session unmuted."""
    agent = await create_test_agent(client, name="unmuted-create")
    labels = {} if value is None else {"omnigent.muted": value}

    created = await client.post("/v1/sessions", json={"agent_id": agent["id"], "labels": labels})

    assert created.status_code == 201, created.text
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(created.json()["id"])
    assert conv is not None
    assert not [key for key in conv.labels if key.startswith("omnigent.muted")]


async def test_native_clear_replacement_of_a_muted_session_stays_muted(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A ``/clear`` continues the session, and copies its labels into a create request."""
    from omnigent.native._native_supersession import clear_replacement_create_body
    from omnigent.stores.conversation_store import muted_label_key

    agent = await create_test_agent(client, name="clear-muted")
    muted = await client.patch(
        f"/v1/sessions/{agent['_session_id']}", json={"labels": {"omnigent.muted": "1"}}
    )
    assert muted.status_code == 200, muted.text
    old = (await client.get(f"/v1/sessions/{agent['_session_id']}")).json()

    body = clear_replacement_create_body(old, agent_id=agent["id"], labels=dict(old["labels"]))
    response = await client.post("/v1/sessions", json=body)

    assert response.status_code == 201, response.text
    replacement = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert replacement is not None
    assert replacement.labels[muted_label_key(None)] == "1"
    assert "omnigent.muted" not in replacement.labels


async def test_native_clear_replacement_drops_the_send_time_label(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A ``/clear`` snapshot hides the send time; a create still carrying one succeeds."""
    from omnigent.native._native_supersession import clear_replacement_create_body

    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="clear-send-time")
    source_id = agent["_session_id"]
    store.set_labels(source_id, {SENT_AT_LABEL: f"item_1:{time.time()}"})
    old = (await client.get(f"/v1/sessions/{source_id}")).json()
    assert SENT_AT_LABEL not in old["labels"]

    body = clear_replacement_create_body(old, agent_id=agent["id"], labels=dict(old["labels"]))
    response = await client.post("/v1/sessions", json=body)
    assert response.status_code == 201, response.text
    replacement = store.get_conversation(response.json()["id"])
    assert replacement is not None
    assert SENT_AT_LABEL not in replacement.labels

    # A snapshot from a server that still exposed the key copies it into the create body.
    stale = {**old, "labels": {**old["labels"], SENT_AT_LABEL: f"item_2:{time.time()}"}}
    body = clear_replacement_create_body(stale, agent_id=agent["id"], labels=dict(stale["labels"]))
    response = await client.post("/v1/sessions", json=body)
    assert response.status_code == 201, response.text
    stale_replacement = store.get_conversation(response.json()["id"])
    assert stale_replacement is not None
    assert SENT_AT_LABEL not in stale_replacement.labels


async def test_create_rejects_client_supplied_per_user_mute_key(
    client: httpx.AsyncClient,
) -> None:
    """A create can't mute the new session for someone else, as a PATCH can't."""
    agent = await create_test_agent(client, name="forged-mute-create")

    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": {"omnigent.muted.bob@example.com": "1"}},
    )

    assert created.status_code == 400, created.text


async def test_patch_rejects_client_supplied_sandbox_labels(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """The ``omnigent.sandbox.*`` namespace is server-internal — the server
    writes these labels (e.g. the repository a relaunch re-clones) and re-reads
    them to rebuild the runner's workspace. A client seed would forge that
    reconstruction state (e.g. redirect the relaunch clone), so every key under
    the prefix — the known ones and an unenumerated future key — must be rejected
    and nothing persisted."""
    conv_store = SqlAlchemyConversationStore(db_uri)

    for key in (
        "omnigent.sandbox.agent",
        "omnigent.sandbox.repo",
        "omnigent.sandbox.future",
    ):
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"labels": {key: "code-reviewer"}},
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
        conv = conv_store.get_conversation(session_id)
        assert conv is not None
        assert key not in conv.labels


@pytest.mark.parametrize("via", ["create", "patch"])
async def test_client_cannot_write_the_side_chat_anchor_label(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    via: str,
) -> None:
    """``omnigent.side_chat.source_response_id`` places a side chat's link under a
    parent response; the server stamps it when it forks, so a client write is
    rejected and nothing persisted."""
    from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY

    labels = {SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY: "resp_forged"}
    conv_store = SqlAlchemyConversationStore(db_uri)
    if via == "create":
        agent = await create_test_agent(client, name="forged-anchor-create")
        resp = await client.post("/v1/sessions", json={"agent_id": agent["id"], "labels": labels})
        assert resp.status_code == 400, resp.text
        return
    resp = await client.patch(f"/v1/sessions/{session_id}", json={"labels": labels})
    assert resp.status_code == 400, resp.text
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY not in conv.labels


async def test_patch_rejects_client_supplied_side_chat_thread_id_label(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """``omnigent.codex_native.subagent_thread_id`` records the Codex thread a
    ``/side`` child forwards follow-up turns onto. The server writes it and later
    re-reads the child's own copy to drive ``turn/start``, so a client seed would
    redirect another session's follow-up into an attacker-chosen thread. It must
    be rejected and nothing persisted."""
    conv_store = SqlAlchemyConversationStore(db_uri)

    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {"omnigent.codex_native.subagent_thread_id": "thread_evil"}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert "omnigent.codex_native.subagent_thread_id" not in conv.labels


async def test_patch_rejects_client_supplied_startup_send_time_label(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """``omnigent.startup.sent`` records when a saved input was last sent, and the drain
    holds later inputs behind it. A client seed could hold a session's queue, so the
    label must be rejected and nothing persisted."""
    conv_store = SqlAlchemyConversationStore(db_uri)

    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {SENT_AT_LABEL: "item:1797028163"}},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert SENT_AT_LABEL not in conv.labels


async def test_patch_rejects_client_supplied_archived_at_label(
    client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
) -> None:
    """``omnigent.archived_at`` is stamped by the server on the archive
    transition only. A client write would forge the retention clock (including
    on shared sessions the caller does not own), so it must be rejected and
    nothing persisted."""
    from omnigent.stores.conversation_store import ARCHIVED_AT_LABEL_KEY

    conv_store = SqlAlchemyConversationStore(db_uri)

    for value in ("1000", ""):
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"labels": {ARCHIVED_AT_LABEL_KEY: value}},
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert ARCHIVED_AT_LABEL_KEY not in conv.labels


async def test_list_sessions_pinned_filter(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """``?pinned=true`` returns only sessions the CALLER pinned — matched by
    their per-user key. Another user's pin on a session does not surface."""
    from omnigent.stores.conversation_store import pinned_label_key

    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="pin-agent", bundle_location="test:///bundle")
    pinned = conv_store.create_conversation(agent_id=agent_id)
    plain = conv_store.create_conversation(agent_id=agent_id)
    other_user_pin = conv_store.create_conversation(agent_id=agent_id)
    # This client is unauthenticated ⇒ the ``local`` identity. Pin one session
    # under the caller's key and one under a different user's key.
    conv_store.set_labels(pinned.id, {pinned_label_key(None): "1721760000000"})
    conv_store.set_labels(other_user_pin.id, {pinned_label_key("someone-else"): "1721760000000"})

    resp = await client.get("/v1/sessions?pinned=true")
    assert resp.status_code == 200
    ids = [s["id"] for s in resp.json()["data"]]
    assert pinned.id in ids
    assert plain.id not in ids
    # A pin belonging to another user must not appear for the caller.
    assert other_user_pin.id not in ids


@pytest.mark.parametrize(
    "label_key",
    [
        "omnigent.git.worktree_root_sha256",
        "omnigent.scheduled_task_worktree_source_sha256",
        # Deleting a session with this label deletes the automation it names.
        "omnigent.scheduled_task_source",
    ],
)
async def test_patch_rejects_forged_server_owned_labels(
    client: httpx.AsyncClient, session_id: str, db_uri: str, label_key: str
) -> None:
    """The cleanup identity and automation source must remain server-owned after creation."""

    response = await client.patch(
        f"/v1/sessions/{session_id}", json={"labels": {label_key: "forged"}}
    )
    assert response.status_code == 400, response.text
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert label_key not in conv.labels
