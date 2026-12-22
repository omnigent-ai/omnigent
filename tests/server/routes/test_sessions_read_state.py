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

from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes.sessions import create_sessions_router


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
    user_id: str | None, conv: Conversation, *, startup_input_waiting: bool = False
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
        startup_input_waiting=startup_input_waiting,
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
    ("startup", "waiting", "live_status", "expected"),
    [
        ("pending", False, None, "running"),
        ("pending", False, "failed", "failed"),
        ("ready", False, None, "idle"),
        ("ready", True, None, "running"),
        ("ready", True, "failed", "failed"),
        ("failed", False, None, "idle"),
        ("withdrawn", False, None, "idle"),
        ("cancelled", False, None, "idle"),
    ],
)
def test_list_item_reports_a_launching_sandbox_session_as_running(
    startup: str, waiting: bool, live_status: str | None, expected: str
) -> None:
    """A startup still waiting on its sandbox or agent reads as ``running`` without local state."""
    from omnigent.server.startup_inputs import STARTUP_LABEL

    conv = _make_conversation("conv_launch")
    conv.labels[STARTUP_LABEL] = startup
    conv.live_status = live_status
    item = _build_item("u1", conv, startup_input_waiting=waiting)
    assert item.status == expected  # type: ignore[attr-defined]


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
