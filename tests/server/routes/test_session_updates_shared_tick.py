"""Tests for the shared, rebuild-on-change tick of ``WS /v1/sessions/updates``.

All of one user's update sockets on a process share one read of their watched
rows per tick, the user's own rows are read without their per-session blobs,
and only rows whose inputs moved are built again. These tests pin what that
must not change: every row equals a full read of it, every input still moves
its row, sockets of different users, admin views or agent scopes never share,
and the shared state lives only as long as its sockets.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sqlite3
import threading
import time
from typing import Any

import cachetools
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient

import omnigent.server.routes.sessions as sessions_routes
import omnigent.server.routes.sessions.routes_core as routes_core
from omnigent.db.db_models import workspace_scope
from omnigent.entities.conversation import (
    LIST_OMITTED_FIELDS,
    ListConversation,
    OmittedListFieldError,
)
from omnigent.runtime import pending_elicitations, pending_inputs
from omnigent.server import session_updates_hub
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, AdminViewMiddleware, UnifiedAuthProvider
from omnigent.server.routes.sessions import SessionLiveness, create_sessions_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import STARTUP_LABEL, pinned_label_key
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests._helpers.websocket import receive_json_before

ALICE = "alice@example.com"
BOB = "bob@example.com"
_AGENT = "087b7cb7ac30abf4debfaa578d052ec6"
_TICK_S = 0.05


@pytest.fixture
def fast_rescan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", _TICK_S)
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S", 3600)


@pytest.fixture
def stores(
    db_uri: str,
) -> tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore]:
    return (
        SqlAlchemyConversationStore(db_uri),
        SqlAlchemyAgentStore(db_uri),
        SqlAlchemyPermissionStore(db_uri),
    )


@pytest.fixture
def comment_store(db_uri: str) -> SqlAlchemyCommentStore:
    return SqlAlchemyCommentStore(db_uri)


@pytest.fixture
def liveness_state() -> dict[str, SessionLiveness]:
    return {}


@pytest.fixture
def app(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    liveness_state: dict[str, SessionLiveness],
    comment_store: SqlAlchemyCommentStore,
) -> FastAPI:
    conversation_store, agent_store, permission_store = stores

    def _liveness_lookup(ids: list[str]) -> dict[str, SessionLiveness]:
        return {
            sid: liveness_state.get(sid, SessionLiveness(runner_online=True, host_online=None))
            for sid in ids
        }

    app = FastAPI()
    app.add_middleware(AdminViewMiddleware)
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permission_store,
            liveness_lookup=_liveness_lookup,
            comment_store=comment_store,
        ),
        prefix="/v1",
    )
    return app


def _seed(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    *,
    owner: str = ALICE,
    title: str = "session",
    **create: Any,
) -> str:
    conversation_store, agent_store, permission_store = stores
    if agent_store.get(_AGENT) is None:
        agent_store.create(agent_id=_AGENT, name="test-agent", bundle_location=f"{_AGENT}/bundle")
    conv = conversation_store.create_conversation(title=title, agent_id=_AGENT, **create)
    permission_store.ensure_user(owner)
    permission_store.grant(owner, conv.id, LEVEL_OWNER)
    return conv.id


def _frames(ws: Any, seconds: float) -> list[dict[str, Any]]:
    """Every frame that arrives within *seconds*."""
    frames: list[dict[str, Any]] = []
    deadline = time.monotonic() + seconds
    while True:
        try:
            frames.append(receive_json_before(ws, deadline))
        except TimeoutError:
            return frames


def _next_changed(ws: Any, session_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        frame = receive_json_before(ws, deadline)
        if frame["type"] == "changed":
            for item in frame["items"]:
                if item["id"] == session_id:
                    return item


def _next_removed(ws: Any, timeout: float = 5.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while True:
        frame = receive_json_before(ws, deadline)
        if frame["type"] == "removed":
            return list(frame["ids"])


def _watch(ws: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    ws.send_text(json.dumps({"type": "watch", "session_ids": ids}))
    deadline = time.monotonic() + 10
    while True:
        frame = receive_json_before(ws, deadline)
        if frame["type"] == "snapshot":
            return {item["id"]: item for item in frame["items"]}


def _recv_until_snapshot(ws: Any) -> dict[str, dict[str, Any]]:
    deadline = time.monotonic() + 10
    while True:
        frame = receive_json_before(ws, deadline)
        if frame["type"] == "snapshot":
            return {item["id"]: item for item in frame["items"]}


def _hubs_for(user: str, admin_view: bool = True) -> list[session_updates_hub.SessionUpdatesHub]:
    return [hub for key, hub in session_updates_hub._hubs.items() if key[:2] == (user, admin_view)]


def _hub(user: str = ALICE, admin_view: bool = True) -> session_updates_hub.SessionUpdatesHub:
    [hub] = _hubs_for(user, admin_view)
    return hub


# ── every row kind: the list read builds the same row as a full read ──────


def test_light_rows_match_full_rows_for_every_row_kind(
    app: FastAPI,
    stores,
    db_uri: str,
    comment_store: SqlAlchemyCommentStore,
    liveness_state: dict[str, SessionLiveness],
    fast_rescan: None,
) -> None:
    """A tick's rows, read without blobs and built once, equal the snapshot's full read."""
    from omnigent.stores.session_pull_request_store import (
        FetchedState,
        PullRequestReport,
        SessionPullRequestStore,
    )

    conversation_store, _, permission_store = stores
    plain = _seed(stores, title="plain")
    labelled = _seed(stores, title="labelled")
    conversation_store.set_labels(
        labelled, {"team": "infra", pinned_label_key(ALICE): "1721760000000"}
    )
    archived = _seed(stores, title="archived")
    conversation_store.update_conversation(archived, archived=True)
    running = _seed(stores, title="running")
    waiting = _seed(stores, title="waiting on a prompt")
    with_pr = _seed(stores, title="with PR")
    url = "https://github.com/example/one/pull/7"
    SessionPullRequestStore(db_uri).apply_report(
        with_pr,
        [
            PullRequestReport(
                url=url,
                provider="github",
                host="github.com",
                repository="example/one",
                number=7,
                relationship="created",
                first_seen_at=1.0,
                last_seen_at=1.0,
            )
        ],
        fetched=FetchedState(url=url, number=7, state="OPEN", is_draft=False, title="Fix"),
        requested_at=time.time(),
        complete=True,
    )
    commented = _seed(stores, title="with comments")
    comment_store.add(
        conversation_id=commented, path="a.py", body="look", start_index=0, end_index=3
    )
    parent = _seed(stores, title="parent")
    child = conversation_store.create_conversation(
        kind="sub_agent", title="coder:child", parent_conversation_id=parent, agent_id=_AGENT
    )
    offline = _seed(
        stores, title="offline host", runner_id="runner-1", host_id=_AGENT, workspace="/w"
    )
    conversation_store.set_pending_elicitation_count(offline, 2)
    liveness_state[offline] = SessionLiveness(runner_online=False, host_online=False)
    starting = _seed(stores, title="starting")
    conversation_store.set_labels(starting, {STARTUP_LABEL: "pending"})
    blobs = _seed(
        stores,
        title="all blobs set",
        terminal_launch_args=["--flag"],
        inference_snapshot={"provider": "x", "models": ["a", "b"]},
        reasoning_effort="high",
        harness_override="codex-native",
    )
    conversation_store.set_session_usage(blobs, {"total_cost_usd": 1.5})
    conversation_store.set_session_state(blobs, {"policy": {"n": 1}})
    shared = _seed(stores, owner=BOB, title="shared with alice")
    permission_store.ensure_user(ALICE)
    permission_store.grant(ALICE, shared, LEVEL_READ)
    ids = [
        plain,
        labelled,
        archived,
        running,
        waiting,
        with_pr,
        commented,
        parent,
        offline,
        starting,
        blobs,
        shared,
    ]
    cache = sessions_routes._session_status_cache
    blocked = sessions_routes._session_blocked_on_cache
    cache[running] = "running"
    cache[waiting] = "waiting"
    blocked[waiting] = "permission prompt"
    cache[child.id] = "running"
    try:
        with TestClient(app).websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as ws:
            snapshot = _watch(ws, ids)
            assert set(snapshot) == set(ids)
            # Several ticks pass: any row the list read builds differently is a frame.
            assert [frame["type"] for frame in _frames(ws, _TICK_S * 8)] == []
            hub = _hub()
            for session_id in ids:
                assert hub.rows[session_id][1] == snapshot[session_id], session_id
    finally:
        for key in (running, waiting, child.id):
            cache.pop(key, None)
        blocked.pop(waiting, None)


# ── the list read: blobs left out loudly; everything else as a full read ──


def test_list_read_omits_blobs_loudly_and_matches_a_full_read(stores, db_uri: str) -> None:
    conversation_store = stores[0]
    session_id = _seed(
        stores,
        title="blobs",
        terminal_launch_args=["--x"],
        inference_snapshot={"models": ["m"]},
        runner_id="r1",
    )
    conversation_store.set_session_usage(session_id, {"total_cost_usd": 2.0})
    conversation_store.set_session_state(session_id, {"k": "v"})
    conversation_store.set_labels(session_id, {"a": "1"})
    full = conversation_store.get_conversations([session_id])[session_id]
    with recorded_statements(db_uri) as statements:
        light = conversation_store.get_conversations_for_list([session_id])[session_id]
    # The blobs are not even selected, let alone decoded.
    selected = " ".join(sql for sql in statements if sql.lstrip().upper().startswith("SELECT"))
    for column in ("session_state", "session_usage", "inference_snapshot", "terminal_launch_args"):
        assert column not in selected
    assert isinstance(light, ListConversation)
    for name in LIST_OMITTED_FIELDS:
        with pytest.raises(OmittedListFieldError):
            getattr(light, name)
        with pytest.raises(OmittedListFieldError):
            getattr(light, name, None)
    kept = [*routes_core._LIST_ROW_FIELDS, "labels"]
    assert {name: getattr(light, name) for name in kept} == {
        name: getattr(full, name) for name in kept
    }


def test_list_read_delegates_to_an_overridden_get_conversations(db_uri: str, stores) -> None:
    """A store that changes how rows resolve keeps serving list reads through it."""
    session_id = _seed(stores)
    sentinel = stores[0].get_conversations([session_id])

    class _MappingStore(SqlAlchemyConversationStore):
        def get_conversations(self, conversation_ids, *, label_keys=None):  # type: ignore[override]
            del label_keys
            return dict.fromkeys(conversation_ids, sentinel[session_id])

    mapped = _MappingStore(db_uri)
    with recorded_statements(db_uri) as statements:
        assert mapped.get_conversations_for_list(["mapped-id"]) == {
            "mapped-id": sentinel[session_id]
        }
    assert statements == [], "the list read ran its own SQL under an overriding store"

    patched = SqlAlchemyConversationStore(db_uri)
    patched.get_conversations = lambda ids, **_: {"patched": sentinel[session_id]}  # type: ignore[method-assign]
    with recorded_statements(db_uri) as statements:
        assert patched.get_conversations_for_list(["x"]) == {"patched": sentinel[session_id]}
    assert statements == []


def test_tick_calls_only_the_pinned_store_reads(
    app: FastAPI, stores, comment_store: SqlAlchemyCommentStore, fast_rescan: None, monkeypatch
) -> None:
    """The reads a tick makes; a new one needs every store that subclasses these checked."""
    conversation_store, agent_store, permission_store = stores
    ids = [_seed(stores, title=f"s{n}") for n in range(3)]
    calls: list[str] = []

    def spy(owner: object, name: str, label: str) -> None:
        original = getattr(owner, name)

        def recorded(*args: Any, **kwargs: Any) -> Any:
            calls.append(label)
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, recorded)

    # Class-level, so the list read's override check still sees the base method.
    spy(SqlAlchemyConversationStore, "get_conversations", "conversations.get_conversations")
    for name in (
        "get_conversations_for_list",
        "list_child_conversation_ids_by_parent",
        "get_session_families",
    ):
        spy(conversation_store, name, f"conversations.{name}")
    for name in ("list_for_sessions", "is_admin"):
        spy(permission_store, name, f"permissions.{name}")
    spy(agent_store, "get_many", "agents.get_many")
    spy(comment_store, "get_comments_fingerprints", "comments.get_comments_fingerprints")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        _watch(ws, ids)
        calls.clear()
        _frames(ws, _TICK_S * 6)
    assert set(calls) == {
        "conversations.get_conversations_for_list",
        "conversations.list_child_conversation_ids_by_parent",
        "permissions.list_for_sessions",
        "permissions.is_admin",
        "agents.get_many",
        "comments.get_comments_fingerprints",
    }


def test_rows_shared_with_the_user_keep_the_full_read(
    app: FastAPI, stores, fast_rescan: None, monkeypatch
) -> None:
    """Only the user's own rows skip their blobs; a shared row reads as before."""
    _, _, permission_store = stores
    own = _seed(stores, title="mine")
    shared = _seed(stores, owner=BOB, title="bob's")
    permission_store.ensure_user(ALICE)
    permission_store.grant(ALICE, shared, LEVEL_READ)
    full_reads: list[list[str]] = []
    original = SqlAlchemyConversationStore.get_conversations

    def recorded(self, conversation_ids, **kwargs):  # type: ignore[no-untyped-def]
        full_reads.append(sorted(conversation_ids))
        return original(self, conversation_ids, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversations", recorded)
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        _watch(ws, [own, shared])
        full_reads.clear()
        _frames(ws, _TICK_S * 6)
    assert full_reads and all(read == [shared] for read in full_reads)


# ── every input still moves its row ──────────────────────────────────────


@pytest.mark.parametrize(
    ("source", "field", "expected"),
    [
        ("blocked_on", "blocked_on", "permission prompt"),
        ("read_state", "viewer_unread", True),
        ("pending_input", "status", "running"),
        ("pending_prompt", "pending_elicitations_count", 1),
        ("child_status", "status", "running"),
        ("liveness", "runner_online", False),
    ],
)
def test_each_in_memory_input_moves_its_row(
    app: FastAPI,
    stores,
    liveness_state,
    fast_rescan: None,
    source: str,
    field: str,
    expected: object,
) -> None:
    conversation_store = stores[0]
    session_id = _seed(stores, title="watched", runner_id="runner-1")
    child = conversation_store.create_conversation(
        kind="sub_agent", title="coder:c", parent_conversation_id=session_id, agent_id=_AGENT
    )
    cache = sessions_routes._session_status_cache
    cleanup: list[Any] = [lambda: cache.pop(session_id, None), lambda: cache.pop(child.id, None)]
    try:
        with TestClient(app).websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as ws:
            _watch(ws, [session_id])
            if source == "blocked_on":
                # A running row first, so only the parked reason moves below.
                cache[session_id] = "running"
                assert _next_changed(ws, session_id)["status"] == "running"
            _frames(ws, _TICK_S * 4)
            if source == "blocked_on":
                sessions_routes._session_blocked_on_cache[session_id] = "permission prompt"
                cleanup.append(
                    lambda: sessions_routes._session_blocked_on_cache.pop(session_id, None)
                )
            elif source == "read_state":
                sessions_routes._set_read_state(ALICE, session_id, 123, True)
                cleanup.append(lambda: sessions_routes._prune_session_read_state(session_id))
            elif source == "pending_input":
                pending_id = pending_inputs.record(
                    session_id, [{"type": "input_text", "text": "x"}]
                )
                cleanup.append(lambda: pending_inputs.resolve(session_id, pending_id))
            elif source == "pending_prompt":
                event = {"type": "response.elicitation_request", "elicitation_id": "el-1"}
                pending_elicitations.record_publish(session_id, event)
                cleanup.append(
                    lambda: pending_elicitations.record_publish(
                        session_id,
                        {"type": "response.elicitation_resolved", "elicitation_id": "el-1"},
                    )
                )
            elif source == "child_status":
                cache[child.id] = "running"
            else:
                liveness_state[session_id] = SessionLiveness(runner_online=False, host_online=True)
            after = _next_changed(ws, session_id)
    finally:
        for undo in cleanup:
            undo()
    assert after[field] == expected


def test_usage_only_writes_send_nothing(app: FastAPI, stores, fast_rescan: None) -> None:
    conversation_store = stores[0]
    session_id = _seed(stores, title="busy")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        _watch(ws, [session_id])
        _frames(ws, _TICK_S * 4)
        for spent in range(5):
            conversation_store.set_session_usage(session_id, {"total_cost_usd": float(spent)})
        assert _frames(ws, _TICK_S * 8) == []


def test_state_that_moves_while_a_row_is_built_is_built_again(
    app: FastAPI, stores, fast_rescan: None, monkeypatch
) -> None:
    """A row whose state moved while it was built is rebuilt next tick, even if it moves back.

    The row is built while another writer briefly marks it running. Its
    payload then says running, but the inputs recorded before the build say
    idle. Once the writer puts it back to idle, those inputs match again, so a
    tick that trusted them would keep the running payload for good.
    """
    conversation_store = stores[0]
    session_id = _seed(stores, title="racing")
    original = routes_core._build_session_list_item
    armed = {"flip": False}

    def build_mid_write(*args: Any, **kwargs: Any) -> Any:
        if armed["flip"] and args[0].id == session_id:
            armed["flip"] = False
            sessions_routes._session_status_cache[session_id] = "running"
        return original(*args, **kwargs)

    monkeypatch.setattr(routes_core, "_build_session_list_item", build_mid_write)
    try:
        with TestClient(app).websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as ws:
            assert _watch(ws, [session_id])[session_id]["status"] == "idle"
            _frames(ws, _TICK_S * 4)
            armed["flip"] = True
            conversation_store.update_conversation(session_id, title="renamed")
            raced = _next_changed(ws, session_id)
            assert (raced["title"], raced["status"]) == ("renamed", "running")
            sessions_routes._session_status_cache.pop(session_id, None)
            assert _next_changed(ws, session_id)["status"] == "idle"
    finally:
        sessions_routes._session_status_cache.pop(session_id, None)


def test_a_shared_tick_never_rolls_back_a_newer_snapshot(
    app: FastAPI, stores, fast_rescan: None, monkeypatch
) -> None:
    """A shared read that began before a socket's snapshot can't send it older rows.

    Socket B snapshots while socket A leads a tick read. The row changes
    between the two reads, so B's snapshot is newer than the shared result
    B's ticker then receives for that same tick.
    """
    conversation_store, _, permission_store = stores
    watched = _seed(stores, title="old")
    other = _seed(stores, title="other")
    ticks = {"n": 0}

    async def manual_tick(hub: object, interval: float, last: float | None) -> float:
        seen = ticks["n"]
        while ticks["n"] == seen:
            await asyncio.sleep(0.005)
        return float(ticks["n"])

    monkeypatch.setattr(session_updates_hub.SessionUpdatesHub, "wait_for_tick", manual_tick)
    snapshot_entered, release_snapshot = threading.Event(), threading.Event()
    tick_entered, release_tick = threading.Event(), threading.Event()
    armed = {"snapshot": False, "tick": False}
    original_grants = permission_store.list_for_sessions
    original_rows = conversation_store.get_conversations_for_list

    def gated_grants(ids: list[str], **kwargs: Any) -> Any:
        # B's snapshot reads only the watched row; the shared tick reads both.
        if armed["snapshot"] and ids == [watched]:
            armed["snapshot"] = False
            snapshot_entered.set()
            assert release_snapshot.wait(10)
        return original_grants(ids, **kwargs)

    def gated_rows(ids: list[str]) -> Any:
        rows = original_rows(ids)
        if armed["tick"]:
            armed["tick"] = False
            tick_entered.set()
            assert release_tick.wait(10)
        return rows

    monkeypatch.setattr(permission_store, "list_for_sessions", gated_grants)
    monkeypatch.setattr(conversation_store, "get_conversations_for_list", gated_rows)
    with (
        TestClient(app) as client,
        client.websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as a,
        client.websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as b,
    ):
        _watch(a, [watched, other])
        armed["snapshot"] = True
        b.send_text(json.dumps({"type": "watch", "session_ids": [watched]}))
        assert snapshot_entered.wait(5)
        armed["tick"] = True
        ticks["n"] += 1  # A leads this tick; B's ticker waits behind B's snapshot
        assert tick_entered.wait(5)
        conversation_store.update_conversation(watched, title="new")
        release_snapshot.set()
        snapshot = _recv_until_snapshot(b)
        assert snapshot[watched]["title"] == "new"
        release_tick.set()
        settled = _frames(b, 0.5)
        ticks["n"] += 1
        assert _next_changed(a, watched)["title"] == "new"
        settled += _frames(b, 0.5)
    rows = [item for frame in settled if frame["type"] == "changed" for item in frame["items"]]
    assert [item["title"] for item in rows] == []


# ── sharing: one read per user and tick, never across users or views ────


def test_one_users_sockets_share_each_ticks_read(
    app: FastAPI, stores, fast_rescan: None, monkeypatch
) -> None:
    conversation_store = stores[0]
    ids = [_seed(stores, title=f"s{n}") for n in range(3)]
    reads: list[list[str]] = []
    original = conversation_store.get_conversations_for_list

    def recorded(conversation_ids: list[str]) -> Any:
        reads.append(list(conversation_ids))
        return original(conversation_ids)

    monkeypatch.setattr(conversation_store, "get_conversations_for_list", recorded)
    with (
        # One portal, so both sockets run on one event loop as on a server.
        TestClient(app) as client,
        client.websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as a,
        client.websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as b,
    ):
        _watch(a, ids[:2])
        _watch(b, ids[1:])
        reads.clear()
        _frames(a, _TICK_S * 6)
        ticks = len(reads)
        # One read of the union per tick, however many sockets wait on it.
        assert ticks and all(sorted(read) == sorted(ids) for read in reads)
        # A change reaches every socket watching it from the same tick's read:
        # no socket waits a further read for it.
        conversation_store.update_conversation(ids[1], title="renamed")
        assert _next_changed(a, ids[1])["title"] == "renamed"
        reads_when_a_saw_it = len(reads)
        assert _next_changed(b, ids[1])["title"] == "renamed"
        assert len(reads) == reads_when_a_saw_it, reads
        # So does a removal: a row the user can no longer read.
        stores[2].revoke(ALICE, ids[1])
        assert ids[1] in _next_removed(a)
        reads_when_a_saw_it = len(reads)
        assert ids[1] in _next_removed(b)
        assert len(reads) == reads_when_a_saw_it, reads
    assert _hubs_for(ALICE) == []


def test_a_union_past_one_sockets_cap_is_read_in_chunks(app: FastAPI, stores, monkeypatch) -> None:
    """No tick statement binds more watched ids than one socket may watch.

    A union within that cap is still read once. Past it, the union is read one
    socket's worth at a time, so a bind-parameter limit that each socket's own
    read fits under never fails the shared tick.
    """
    cap = 4
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_MAX_WATCHED", cap)
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S", 3600)
    ids = [_seed(stores, title=f"s{n}") for n in range(2 * cap)]
    ticks = {"n": 0}
    read_done = threading.Event()
    bound: list[frozenset[str]] = []

    async def manual_tick(hub: object, interval: float, last: float | None) -> float:
        while ticks["n"] <= (last or 0):
            await asyncio.sleep(0.005)
        return float(ticks["n"])

    shared_tick = session_updates_hub.SessionUpdatesHub.tick

    async def signalled(hub: Any, tick: float, read: Any) -> Any:
        async def read_then_signal(watched: list[str]) -> Any:
            try:
                return await read(watched)
            finally:
                read_done.set()

        return await shared_tick(hub, tick, read_then_signal)

    def bind_limit(*args: Any) -> None:
        parameters, executemany = args[3], args[5]
        rows = parameters if executemany else [parameters]
        values = [v for row in rows for v in (row.values() if isinstance(row, dict) else row)]
        # Session ids are bound as raw bytes.
        hexed = [bytes(v).hex() if isinstance(v, bytes | memoryview) else v for v in values]
        ids_bound = frozenset(v for v in hexed if isinstance(v, str) and v in ids)
        if len(ids_bound) > cap:
            raise sqlite3.OperationalError("too many SQL variables")
        bound.append(ids_bound)

    def one_tick() -> list[frozenset[str]]:
        bound.clear()
        read_done.clear()
        ticks["n"] += 1
        assert read_done.wait(10)
        return list(bound)

    monkeypatch.setattr(session_updates_hub.SessionUpdatesHub, "wait_for_tick", manual_tick)
    monkeypatch.setattr(session_updates_hub.SessionUpdatesHub, "tick", signalled)
    sa.event.listen(sa.Engine, "before_cursor_execute", bind_limit)
    try:
        with (
            TestClient(app) as client,
            client.websocket_connect(
                "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
            ) as a,
            client.websocket_connect(
                "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
            ) as b,
        ):
            _watch(a, ids[:2])
            _watch(b, ids[2:cap])
            one_tick()
            within = one_tick()
            # Within the cap, one read of the whole union, as without chunks.
            assert {ids_bound for ids_bound in within if ids_bound} == {frozenset(ids[:cap])}
            _watch(a, ids[:cap])
            _watch(b, ids[cap:])
            one_tick()
            past = one_tick()
            # Past it, the same read once per chunk; the user's admin row is read
            # once for the whole tick, not once per chunk.
            assert {ids_bound for ids_bound in past if ids_bound} == {
                frozenset(ids[:cap]),
                frozenset(ids[cap:]),
            }
            assert len(past) == 2 * (len(within) - 1) + 1
            stores[0].update_conversation(ids[0], title="first renamed")
            stores[0].update_conversation(ids[-1], title="last renamed")
            ticks["n"] += 1
            assert _next_changed(a, ids[0])["title"] == "first renamed"
            assert _next_changed(b, ids[-1])["title"] == "last renamed"
    finally:
        sa.event.remove(sa.Engine, "before_cursor_execute", bind_limit)
    assert _hubs_for(ALICE) == []


def test_admin_view_and_users_never_share(app: FastAPI, stores, fast_rescan: None) -> None:
    ids = [_seed(stores, title="s")]
    with (
        TestClient(app) as client,
        client.websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as a,
        client.websocket_connect(
            "/v1/sessions/updates",
            headers={"X-Forwarded-Email": ALICE, "Cookie": "omnigent_admin_view=off"},
        ) as b,
        client.websocket_connect("/v1/sessions/updates", headers={"X-Forwarded-Email": BOB}) as c,
    ):
        for ws in (a, b, c):
            _watch(ws, ids)
        assert _hub(ALICE, True) is not _hub(ALICE, False)
        assert _hub(BOB, True) not in (_hub(ALICE, True), _hub(ALICE, False))
    assert _hubs_for(ALICE, True) == _hubs_for(ALICE, False) == _hubs_for(BOB, True) == []


def test_agent_connections_keep_their_own_scope_when_it_turns_on(
    app: FastAPI, stores, fast_rescan: None, monkeypatch
) -> None:
    """An agent's socket never shares reads, so scope turning on later filters only it.

    A person's socket and an agent's socket for the same user both connect
    while agent scope is off. Once it turns on, the agent's socket must drop
    the session its scope hides, and the person's socket must keep it.
    """
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    visible = _seed(stores, title="the agent's own")
    hidden = _seed(stores, title="someone else's work")
    scope = {"on": False}

    class _HideOne:
        def hidden_ids(self, connection: object, convs: list[Any]) -> set[str]:
            return {hidden}

    app.state.agent_session_scope = _HideOne()
    monkeypatch.setattr(
        routes_core,
        "agent_scope_enabled",
        lambda connection: routes_core.is_agent_connection(connection) and scope["on"],
    )
    agent_headers = {"X-Forwarded-Email": ALICE, ORCHESTRATION_SOURCE_HEADER: "agent"}
    with (
        TestClient(app) as client,
        client.websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as person,
        client.websocket_connect("/v1/sessions/updates", headers=agent_headers) as agent,
    ):
        assert set(_watch(person, [visible, hidden])) == {visible, hidden}
        assert set(_watch(agent, [visible, hidden])) == {visible, hidden}
        # Only the person's socket shares: the agent's reads on its own.
        assert len(_hubs_for(ALICE)) == 1
        scope["on"] = True
        deadline = time.monotonic() + 5
        while True:
            frame = receive_json_before(agent, deadline)
            if frame["type"] == "removed":
                assert frame["ids"] == [hidden]
                break
        assert [
            frame for frame in _frames(person, _TICK_S * 8) if frame["type"] == "removed"
        ] == []
        stores[0].update_conversation(hidden, title="still listed")
        assert _next_changed(person, hidden)["title"] == "still listed"


@pytest.mark.parametrize("agent", [False, True], ids=["shared", "agent"])
def test_a_slow_read_pushes_the_next_tick_back(
    app: FastAPI, stores, monkeypatch, agent: bool
) -> None:
    """A tick is due one interval after the previous read ends, so slow reads never bunch up.

    A fixed schedule would start the next read almost as soon as a slow one
    ends, and add database load just when the database is slowest.
    """
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    interval, read_s = 0.2, 0.3
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", interval)
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S", 3600)
    monkeypatch.setattr(routes_core, "agent_scope_enabled", lambda connection: False)
    permission_store = stores[2]
    session_id = _seed(stores, title="slow reads")
    starts: list[float] = []
    original = permission_store.list_for_sessions

    def slow_grants(ids: list[str], **kwargs: Any) -> Any:
        starts.append(time.monotonic())
        time.sleep(read_s)
        return original(ids, **kwargs)

    headers = {"X-Forwarded-Email": ALICE}
    if agent:
        headers[ORCHESTRATION_SOURCE_HEADER] = "agent"
    with TestClient(app).websocket_connect("/v1/sessions/updates", headers=headers) as ws:
        _watch(ws, [session_id])
        monkeypatch.setattr(permission_store, "list_for_sessions", slow_grants)
        _frames(ws, 2.5)
    gaps = [later - earlier for earlier, later in itertools.pairwise(starts)]
    assert len(gaps) >= 2, starts
    assert min(gaps) >= read_s + interval - 0.03, gaps


def test_a_socket_watching_nothing_still_sleeps_between_ticks(app: FastAPI, monkeypatch) -> None:
    """With nothing watched no read moves the schedule, so the socket waits one interval itself."""
    interval = 0.1
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", interval)
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S", 3600)
    monkeypatch.setattr(routes_core, "agent_scope_enabled", lambda connection: False)
    ticks: list[float] = []
    wait_for_tick = session_updates_hub.SessionUpdatesHub.wait_for_tick

    async def counted(hub: session_updates_hub.SessionUpdatesHub, *args: Any) -> float:
        tick = await wait_for_tick(hub, *args)
        ticks.append(tick)
        return tick

    monkeypatch.setattr(session_updates_hub.SessionUpdatesHub, "wait_for_tick", counted)
    headers = {"X-Forwarded-Email": ALICE}
    with TestClient(app).websocket_connect("/v1/sessions/updates", headers=headers) as ws:
        _frames(ws, 1.0)
    assert 3 <= len(ticks) <= 1.0 / interval + 2, len(ticks)


# ── the hub itself ────────────────────────────────────────────────────────


async def test_hub_registry_is_bounded_and_workspace_scoped() -> None:
    backing = session_updates_hub._hubs._backing
    assert isinstance(backing, cachetools.LRUCache)
    assert backing.maxsize == session_updates_hub._MAX_HUBS
    with workspace_scope(1):
        first, member_first = session_updates_hub.join_hub(("u", True))
    with workspace_scope(2):
        second, member_second = session_updates_hub.join_hub(("u", True))
    assert first is not second
    with workspace_scope(1):
        member_first.leave()
        assert _hubs_for("u") == []
    with workspace_scope(2):
        assert _hubs_for("u") == [second]
        member_second.leave()
        assert _hubs_for("u") == []


async def test_hub_leaves_the_registry_with_its_last_member() -> None:
    hub, member_a = session_updates_hub.join_hub(("solo", True))
    member_a.set_watch(["a"])
    same, member_b = session_updates_hub.join_hub(("solo", True))
    member_b.set_watch(["b", "a"])
    assert same is hub
    assert hub.watched() == ["a", "b"]
    member_a.leave()
    assert _hubs_for("solo") == [hub]
    assert hub.watched() == ["a", "b"]
    member_b.leave()
    assert _hubs_for("solo") == []


async def test_members_share_one_read_in_the_callers_task() -> None:
    hub = session_updates_hub.SessionUpdatesHub()
    gate = asyncio.Event()
    readers: list[asyncio.Task[Any] | None] = []

    async def read(watched: list[str]) -> dict[str, Any]:
        readers.append(asyncio.current_task())
        await gate.wait()
        return {"a": {"id": "a"}}

    first = asyncio.create_task(hub.tick(1.0, read))
    await asyncio.sleep(0)
    second = asyncio.create_task(hub.tick(1.0, read))
    await asyncio.sleep(0)
    gate.set()
    assert await first == await second
    assert (await first)[1] == {"a": {"id": "a"}}
    # One read, run by the first member's own task: the hub has no task.
    assert readers == [first]


async def test_a_member_rereads_when_the_reading_member_goes_away() -> None:
    hub = session_updates_hub.SessionUpdatesHub()
    started = asyncio.Event()
    calls: list[int] = []

    async def read(watched: list[str]) -> dict[str, Any]:
        calls.append(len(calls))
        if len(calls) == 1:
            started.set()
            await asyncio.Event().wait()  # the leader's socket closes while it reads
        return {"a": {"n": len(calls)}}

    leader = asyncio.create_task(hub.tick(2.0, read))
    await started.wait()
    followers = [asyncio.create_task(hub.tick(2.0, read)) for _ in range(2)]
    await asyncio.sleep(0)
    leader.cancel()
    results = [await follower for follower in followers]
    assert [result[1] for result in results] == [{"a": {"n": 2}}, {"a": {"n": 2}}]
    # Exactly one member reads again; the other waits on that read.
    assert calls == [0, 1]
    with pytest.raises(asyncio.CancelledError):
        await leader


async def test_a_failed_read_reaches_every_member() -> None:
    hub = session_updates_hub.SessionUpdatesHub()
    gate = asyncio.Event()

    async def read(watched: list[str]) -> dict[str, Any]:
        await gate.wait()
        raise RuntimeError("store down")

    first = asyncio.create_task(hub.tick(3.0, read))
    await asyncio.sleep(0)
    second = asyncio.create_task(hub.tick(3.0, read))
    await asyncio.sleep(0)
    gate.set()
    for task in (first, second):
        with pytest.raises(RuntimeError, match="store down"):
            await task


async def test_a_member_joining_a_stale_schedule_waits_an_interval_between_ticks() -> None:
    """A member joining after empty intervals, when no read moved the schedule, still paces."""
    hub = session_updates_hub.SessionUpdatesHub()
    interval = 0.05
    await hub.wait_for_tick(interval, None)
    # Several intervals pass with nothing watched, so no read moves the schedule.
    await asyncio.sleep(interval * 6)
    joined = time.monotonic()
    wakes: list[float] = []
    last: float | None = None
    for _ in range(3):
        last = await hub.wait_for_tick(interval, last)
        wakes.append(time.monotonic())
    gaps = [later - earlier for earlier, later in itertools.pairwise([joined, *wakes])]
    assert min(gaps) >= interval * 0.9, gaps


async def test_a_member_that_starts_watching_mid_read_waits_for_that_read() -> None:
    """Only one read runs at a time, and the next starts one interval after it ends."""
    hub = session_updates_hub.SessionUpdatesHub()
    interval, read_s = 0.05, 0.2
    spans: list[tuple[float, float]] = []
    active = 0
    most_active = 0

    async def read(watched: list[str]) -> dict[str, Any]:
        nonlocal active, most_active
        active += 1
        most_active = max(most_active, active)
        started = time.monotonic()
        await asyncio.sleep(read_s)
        active -= 1
        spans.append((started, time.monotonic()))
        return {"a": {"id": "a"}}

    async def reads_every_tick() -> None:
        last: float | None = None
        for _ in range(3):
            last = await hub.wait_for_tick(interval, last)
            await hub.tick(last, read)

    async def watches_from_its_second_tick() -> list[dict[str, Any]]:
        # Its first tick finds nothing watched, so it skips the read, as an empty socket does.
        last = await hub.wait_for_tick(interval, None)
        seen = []
        for _ in range(2):
            last = await hub.wait_for_tick(interval, last)
            seen.append((await hub.tick(last, read))[1])
        return seen

    _, late_results = await asyncio.gather(reads_every_tick(), watches_from_its_second_tick())
    assert most_active == 1, spans
    starts_after_ends = [
        later_start - earlier_end
        for (_, earlier_end), (later_start, _) in itertools.pairwise(sorted(spans))
    ]
    assert min(starts_after_ends) >= interval * 0.9, spans
    assert all(result == {"a": {"id": "a"}} for result in late_results), late_results


async def test_members_waking_for_the_same_tick_all_share_its_read() -> None:
    """Every member gets each tick's result from one shared read, so no socket goes silent."""
    hub = session_updates_hub.SessionUpdatesHub()
    interval, read_s, ticks = 0.05, 0.05, 3
    reads: list[float] = []

    async def read(watched: list[str]) -> dict[str, Any]:
        reads.append(time.monotonic())
        await asyncio.sleep(read_s)
        return {"a": {"id": "a"}}

    async def member() -> list[float]:
        last: float | None = None
        started: list[float] = []
        for _ in range(ticks):
            last = await hub.wait_for_tick(interval, last)
            started.append((await hub.tick(last, read))[0])
        return started

    results = await asyncio.wait_for(asyncio.gather(member(), member(), member()), timeout=5)
    assert len(reads) == ticks, reads
    assert results[0] == results[1] == results[2], results


class _SteppedClock:
    """A clock that moves only when the hub sleeps, so tick times are exact."""

    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)


@pytest.fixture
def stepped_clock(monkeypatch: pytest.MonkeyPatch) -> _SteppedClock:
    clock = _SteppedClock()
    monkeypatch.setattr(session_updates_hub, "_monotonic", clock.monotonic)
    monkeypatch.setattr(session_updates_hub, "_sleep", clock.sleep)
    return clock


async def test_a_member_watching_nothing_ticks_once_per_interval(
    stepped_clock: _SteppedClock,
) -> None:
    """With no read moving the schedule, a member's ticks are exactly one interval apart."""
    hub = session_updates_hub.SessionUpdatesHub()
    last: float | None = None
    ticks: list[float] = []
    for _ in range(5):
        last = await hub.wait_for_tick(1.0, last)
        ticks.append(last)
        assert stepped_clock.now == last
    assert ticks == [101.0, 102.0, 103.0, 104.0, 105.0]


async def test_a_member_joining_a_stale_schedule_starts_one_interval_out(
    stepped_clock: _SteppedClock,
) -> None:
    """A member joining after idle intervals waits one interval, then one between ticks."""
    hub = session_updates_hub.SessionUpdatesHub()
    assert await hub.wait_for_tick(1.0, None) == 101.0
    # Six intervals pass with nothing watched, so no read moves the schedule.
    stepped_clock.now += 6.0
    last: float | None = None
    ticks: list[float] = []
    for _ in range(3):
        last = await hub.wait_for_tick(1.0, last)
        ticks.append(last)
        assert stepped_clock.now == last
    assert ticks == [108.0, 109.0, 110.0]


async def test_a_member_that_wakes_late_takes_the_tick_a_read_already_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member whose timer fires after another member's read finished takes that tick.

    The follower samples the clock at 100.0 and registers its timer 0.3 s later, so it
    fires at 101.3. The leader's read for tick 101 finishes at 101.2, and sets the
    schedule to 102.2. The follower must take tick 101 that read served, not wait
    again for 102.2 and skip it.
    """
    now = {"t": 100.0}
    timers: list[tuple[float, asyncio.Future[None]]] = []
    skew = {"next": 0.0}

    def monotonic() -> float:
        return now["t"]

    async def sleep(seconds: float) -> None:
        deadline = now["t"] + skew["next"] + seconds
        skew["next"] = 0.0
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        timers.append((deadline, waiter))
        await waiter

    def fire_timers_due_by(at: float) -> None:
        now["t"] = at
        for deadline, waiter in list(timers):
            if deadline <= at:
                timers.remove((deadline, waiter))
                waiter.set_result(None)

    monkeypatch.setattr(session_updates_hub, "_monotonic", monotonic)
    monkeypatch.setattr(session_updates_hub, "_sleep", sleep)
    hub = session_updates_hub.SessionUpdatesHub()

    skew["next"] = 0.3
    follower = asyncio.create_task(hub.wait_for_tick(1.0, None))
    await asyncio.sleep(0)
    assert [deadline for deadline, _ in timers] == [101.3]

    leader = asyncio.create_task(hub.wait_for_tick(1.0, None))
    await asyncio.sleep(0)
    fire_timers_due_by(101.0)
    assert await asyncio.wait_for(leader, timeout=2) == 101.0

    async def read(_ids: list[str]) -> dict[str, None]:
        now["t"] = 101.2
        return {}

    await hub.tick(101.0, read)
    fire_timers_due_by(101.3)
    assert await asyncio.wait_for(follower, timeout=2) == 101.0
