"""Tests for the per-user read-state feature:

  * ``PUT /v1/sessions/{session_id}/read-state`` — set the caller's
    read-state for one session (204 with the revision in a response header).
  * ``viewer_last_seen`` / ``viewer_unread`` / ``viewer_read_state_revision``
    embedded per-user in the ``GET /v1/sessions`` list items (built by
    ``_build_session_list_item``).

Read state is per-user and in-memory on the server (module-level dicts in
``omnigent.server.routes.sessions``); each test resets those globals so
state doesn't leak between cases. Runs without auth (``permission_store``
is ``None``), so the caller is the single-user ``None`` identity and the
PUT's access check short-circuits.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import event as sa_event
from starlette.testclient import TestClient

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.server import feature_flags
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.session_read_state_store import SessionReadStateStore, StoredReadState


class _ConversationStore:
    """Conversation store stub — unused by the PUT when auth is off."""

    def get_conversation(self, conversation_id: str) -> None:
        """Return ``None`` (no conversation lookups happen without auth)."""
        return


class _AgentStore:
    """Agent store stub — present only to satisfy the router factory."""

    def get(self, agent_id: str) -> None:
        """Return ``None``."""
        return


def _build_app() -> FastAPI:
    """Build a FastAPI app exposing the sessions router with no auth."""
    router = create_sessions_router(
        conversation_store=_ConversationStore(),  # type: ignore[arg-type]
        agent_store=_AgentStore(),  # type: ignore[arg-type]
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(router, prefix="/v1")
    return app


def _make_conversation(conv_id: str = "conv_a") -> Conversation:
    """A minimal session-shaped conversation for the list-item builder."""
    return Conversation(
        id=conv_id,
        created_at=100,
        updated_at=200,
        root_conversation_id=conv_id,
        title="A session",
        agent_id="ag_test",
    )


def _build_item(
    user_id: str | None, conv: Conversation, read_state: StoredReadState | None = None
) -> object:
    """Call the list-item builder the way ``GET /v1/sessions`` does."""
    return sessions_mod._build_session_list_item(
        conv,
        agent_names_by_id={"ag_test": "test-agent"},
        grants=[],
        user_id=user_id,
        user_is_admin=False,
        permissions_enabled=False,
        pending_count=0,
        child_session_ids=[],
        comments_fingerprint=None,
        read_state=read_state,
    )


@pytest.fixture(autouse=True)
def _reset_read_state() -> Iterator[None]:
    """Clear the module-level read-state caches around each test."""
    caches = (
        sessions_mod._read_last_seen,
        sessions_mod._read_explicit_unread,
        sessions_mod._read_state_revision,
    )
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


def test_put_mark_unread_updates_cache_and_returns_revision() -> None:
    """Marking unread persists the baseline and override with the legacy empty response."""
    client = TestClient(_build_app())

    resp = client.put(
        "/v1/sessions/conv_a/read-state",
        json={"last_seen": 4_999, "unread": True},
    )
    assert resp.status_code == 204, resp.text
    assert resp.content == b""
    # The single-user (None) caller maps to the shared discovery key.
    key = sessions_mod._discovery_key(None)
    assert sessions_mod._read_last_seen[key]["conv_a"] == 4_999
    assert "conv_a" in sessions_mod._read_explicit_unread[key]


def test_put_mark_seen_clears_unread_and_advances_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read transitions advance revisions even at one clock tick and expose them cross-origin."""
    monkeypatch.setattr(session_helpers, "now_epoch_us", lambda: 1_000)
    client = TestClient(_build_app())
    first = client.put("/v1/sessions/conv_a/read-state", json={"last_seen": 4_999, "unread": True})

    resp = client.put(
        "/v1/sessions/conv_a/read-state",
        json={"last_seen": 9_000, "unread": False},
        headers={"Origin": "https://client.example.test"},
    )
    assert resp.status_code == 204, resp.text
    assert resp.content == b""
    assert (
        int(first.headers["X-Omnigent-Read-State-Revision"]),
        int(resp.headers["X-Omnigent-Read-State-Revision"]),
    ) == (1_000, 1_001)
    assert resp.headers["Access-Control-Expose-Headers"] == "X-Omnigent-Read-State-Revision"
    key = sessions_mod._discovery_key(None)
    assert sessions_mod._read_last_seen[key]["conv_a"] == 9_000
    assert "conv_a" not in sessions_mod._read_explicit_unread.get(key, set())


def test_list_item_embeds_viewer_read_state() -> None:
    """``_build_session_list_item`` reflects the caller's read-state."""
    client = TestClient(_build_app())
    client.put("/v1/sessions/conv_a/read-state", json={"last_seen": 4_999, "unread": True})

    item = _build_item(None, _make_conversation("conv_a"))
    assert item.viewer_last_seen == 4_999  # type: ignore[attr-defined]
    assert item.viewer_unread is True  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("stored_revision", "expected"),
    [(999, (4_999, True, 1_000)), (1_000, (7_000, False, 1_000))],
)
def test_list_item_prefers_the_newer_of_memory_and_stored_read_state(
    monkeypatch: pytest.MonkeyPatch, stored_revision: int, expected: tuple
) -> None:
    """Stored state written by another replica wins unless this replica's write is newer."""
    monkeypatch.setattr(session_helpers, "now_epoch_us", lambda: 1_000)
    sessions_mod._set_read_state("alice@example.com", "conv_a", 4_999, True)
    stored = StoredReadState(last_seen=7_000, unread=False, revision=stored_revision)

    item = _build_item("alice@example.com", _make_conversation("conv_a"), stored)
    assert (
        item.viewer_last_seen,  # type: ignore[attr-defined]
        item.viewer_unread,  # type: ignore[attr-defined]
        item.viewer_read_state_revision,  # type: ignore[attr-defined]
    ) == expected
    from_storage_only = _build_item(
        "bob@example.com",
        _make_conversation("conv_a"),
        StoredReadState(last_seen=7_000, unread=True, revision=5),
    )
    assert from_storage_only.viewer_last_seen == 7_000  # type: ignore[attr-defined]
    assert from_storage_only.viewer_unread is True  # type: ignore[attr-defined]


async def test_durable_writes_land_in_the_order_they_were_accepted(db_uri: str) -> None:
    """A write accepted second waits for the first to land, so the database keeps it."""
    flags = feature_flags.FeatureFlags(frozenset({feature_flags.Feature.DURABLE_READ_STATE}))
    feature_flags.serve_feature_flags(lambda: flags)
    session_id = uuid.uuid4().hex
    first_landing, release_first = threading.Event(), threading.Event()

    def hold_first_statement(*_args: object) -> None:
        # Before the write takes any database lock, so only the route's lock can order the second.
        if not first_landing.is_set():
            first_landing.set()
            assert release_first.wait(10)

    conversation_store = SimpleNamespace(storage_location=db_uri)

    def write(last_seen: int, unread: bool) -> asyncio.Task[int]:
        return asyncio.create_task(
            session_helpers._write_read_state(
                conversation_store, "alice", session_id, last_seen=last_seen, unread=unread
            )
        )

    engine = get_or_create_engine(db_uri)
    sa_event.listen(engine, "before_cursor_execute", hold_first_statement)
    writes = [write(1_000, True)]
    try:
        assert await asyncio.to_thread(first_landing.wait, 10)
        writes.append(write(2_000, False))
        done, _ = await asyncio.wait({writes[1]}, timeout=0.5)
    finally:
        release_first.set()
        revisions = await asyncio.gather(*writes, return_exceptions=True)
        sa_event.remove(engine, "before_cursor_execute", hold_first_statement)

    assert not done
    first_revision, second_revision = revisions
    assert isinstance(first_revision, int) and isinstance(second_revision, int)
    assert first_revision < second_revision
    assert SessionReadStateStore(db_uri).get_many("alice", [session_id]) == {
        session_id: StoredReadState(last_seen=2_000, unread=False, revision=second_revision)
    }


async def test_a_rejected_durable_write_leaves_memory_as_it_was(db_uri: str) -> None:
    """A deleted account's write fails without changing this replica's memory."""
    flags = feature_flags.FeatureFlags(frozenset({feature_flags.Feature.DURABLE_READ_STATE}))
    feature_flags.serve_feature_flags(lambda: flags)
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", "test-password-hash")
    conversation_store = SimpleNamespace(storage_location=db_uri)
    seen, never_written = uuid.uuid4().hex, uuid.uuid4().hex
    await session_helpers._write_read_state(
        conversation_store, "alice", seen, last_seen=1_000, unread=False
    )
    expected = {
        seen: sessions_mod._read_state_entry("alice", seen),
        never_written: (None, False, None),
    }
    assert accounts.delete_user("alice") is True

    for session_id in expected:
        with pytest.raises(OmnigentError, match="revoked"):
            await session_helpers._write_read_state(
                conversation_store, "alice", session_id, last_seen=2_000, unread=True
            )

    assert {
        session_id: sessions_mod._read_state_entry("alice", session_id) for session_id in expected
    } == expected


def test_list_item_reports_a_booting_session_as_running() -> None:
    """A parked first message or an in-flight dispatch reads as ``running``."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions import orchestration

    conv = _make_conversation("conv_boot")
    assert _build_item("u1", conv).status == "idle"  # type: ignore[attr-defined]

    pending_id = pending_inputs.record(
        "conv_boot", [{"type": "input_text", "text": "hi"}], created_by=None
    )
    try:
        assert _build_item("u1", conv).status == "running"  # type: ignore[attr-defined]
    finally:
        pending_inputs.resolve("conv_boot", pending_id)
    assert _build_item("u1", conv).status == "idle"  # type: ignore[attr-defined]

    with orchestration._mark_dispatch_in_flight("conv_boot"):
        assert _build_item("u1", conv).status == "running"  # type: ignore[attr-defined]
    assert _build_item("u1", conv).status == "idle"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("startup", "live_status", "expected"),
    [
        ("pending", None, "running"),
        ("pending", "failed", "failed"),
        ("ready", None, "idle"),
        ("failed", None, "idle"),
        ("withdrawn", None, "idle"),
        ("cancelled", None, "idle"),
    ],
)
def test_list_item_reports_a_launching_sandbox_session_as_running(
    startup: str, live_status: str | None, expected: str
) -> None:
    """A startup still waiting on its sandbox reads as ``running`` without local launch state."""
    from omnigent.server.startup_inputs import STARTUP_LABEL

    conv = _make_conversation("conv_launch")
    conv.labels[STARTUP_LABEL] = startup
    conv.live_status = live_status
    assert _build_item("u1", conv).status == expected  # type: ignore[attr-defined]


def test_list_item_defaults_when_user_never_saw_session() -> None:
    """A session the user never touched has no baseline and reads as seen."""
    item = _build_item(None, _make_conversation("conv_untouched"))
    assert item.viewer_last_seen is None  # type: ignore[attr-defined]
    assert item.viewer_unread is False  # type: ignore[attr-defined]


def test_read_state_is_scoped_per_user() -> None:
    """One user's read-state doesn't leak into another user's list items."""
    app = _build_app()
    client = TestClient(app)
    # Alice marks conv_a unread (her X-Forwarded-Email identifies her). With
    # auth off the server treats all callers as the shared user, so to prove
    # per-user scoping we write directly into Bob's and Alice's caches.
    sessions_mod._set_read_state("alice@example.com", "conv_a", 4_999, True)

    alice_item = _build_item("alice@example.com", _make_conversation("conv_a"))
    bob_item = _build_item("bob@example.com", _make_conversation("conv_a"))

    assert alice_item.viewer_unread is True  # type: ignore[attr-defined]
    assert bob_item.viewer_unread is False  # type: ignore[attr-defined]
    assert bob_item.viewer_last_seen is None  # type: ignore[attr-defined]
    assert bob_item.viewer_read_state_revision is None  # type: ignore[attr-defined]
    del client, app


def test_prune_clears_read_state_across_all_users() -> None:
    """Pruning a session drops its read-state from every user's caches."""
    sessions_mod._set_read_state("alice@example.com", "conv_a", 4_999, True)
    sessions_mod._set_read_state("bob@example.com", "conv_a", 100, False)
    revision_b = sessions_mod._set_read_state("alice@example.com", "conv_b", 200, True)
    with workspace_scope(1):
        other_workspace_revision = sessions_mod._set_read_state(
            "alice@example.com", "conv_a", 300, True
        )

    sessions_mod._prune_session_read_state("conv_a")
    assert sessions_mod._read_state_revision.get("conv_a") is None

    # conv_a is gone for both users...
    assert sessions_mod._read_state_entry("alice@example.com", "conv_a") == (None, False, None)
    assert sessions_mod._read_state_entry("bob@example.com", "conv_a") == (None, False, None)
    # ...but other sessions are untouched.
    assert sessions_mod._read_state_entry("alice@example.com", "conv_b") == (200, True, revision_b)
    with workspace_scope(1):
        assert sessions_mod._read_state_entry("alice@example.com", "conv_a") == (
            300,
            True,
            other_workspace_revision,
        )
