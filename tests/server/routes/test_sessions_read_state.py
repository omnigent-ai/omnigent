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
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation, ScheduledTask, ScheduledTaskRun
from omnigent.errors import OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)


class _ConversationStore:
    """Conversation store stub for access checks and bounded label reads."""

    def __init__(self, labels: dict[str, str] | None = None) -> None:
        self.labels = labels or {}
        self.label_reads: list[tuple[str, tuple[str, ...]]] = []

    def get_conversation(self, conversation_id: str) -> None:
        """Return ``None`` (auth is off in these route tests)."""
        del conversation_id
        return

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        self.label_reads.append((conversation_id, keys))
        return {key: self.labels[key] for key in keys if key in self.labels}


class _ScheduledTaskStore:
    """A task store stub that records access writes without database setup."""

    def __init__(
        self,
        tasks: dict[str, ScheduledTask],
        runs: dict[str, ScheduledTaskRun] | None = None,
    ) -> None:
        self.tasks = tasks
        self.runs = runs or {}
        self.get_calls: list[tuple[str, bool]] = []
        self.run_calls: list[str] = []
        self.access_calls: list[dict[str, Any]] = []

    def get(self, task_id: str, *, include_last_accessed: bool = False) -> ScheduledTask | None:
        self.get_calls.append((task_id, include_last_accessed))
        return self.tasks.get(task_id)

    def get_run(self, run_id: str) -> ScheduledTaskRun | None:
        self.run_calls.append(run_id)
        return self.runs.get(run_id)

    def record_access(self, task_id: str, **kwargs: Any) -> int | None:
        self.access_calls.append({"task_id": task_id, **kwargs})
        task = self.tasks[task_id]
        self.tasks[task_id] = replace(task, last_accessed_at=kwargs["accessed_at"])
        return kwargs["accessed_at"]


class _AgentStore:
    """Agent store stub — present only to satisfy the router factory."""

    def get(self, agent_id: str) -> None:
        """Return ``None``."""
        return


def _build_app(
    *,
    feature_flags: object | None = None,
    conversation_store: _ConversationStore | None = None,
    scheduled_task_store: _ScheduledTaskStore | None = None,
) -> FastAPI:
    """Build a FastAPI app exposing the sessions router with no auth."""
    conversations = conversation_store or _ConversationStore()
    router = create_sessions_router(
        conversation_store=conversations,  # type: ignore[arg-type]
        agent_store=_AgentStore(),  # type: ignore[arg-type]
    )
    app = FastAPI()
    app.state.feature_flags = feature_flags or resolve_feature_flags({})
    app.state.scheduled_task_store = scheduled_task_store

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


def _make_scheduled_task(task_id: str, *, user_id: str | None = None) -> ScheduledTask:
    return ScheduledTask(
        id=task_id,
        name="A task",
        prompt="Do the work",
        rrule="FREQ=DAILY",
        user_id=user_id,
        agent_id="ag_test",
        timezone="UTC",
        created_at=100,
    )


def test_viewed_read_state_records_automation_access_from_origin_or_launch_label() -> None:
    flags = resolve_feature_flags({"OMNIGENT_FEATURES": "automation_stale_tips"})
    for key in (SCHEDULED_TASK_ORIGIN_LABEL_KEY, SCHEDULED_TASK_LAUNCH_LABEL_KEY):
        task = _make_scheduled_task("task_a")
        task_store = _ScheduledTaskStore({task.id: task})
        conversation_store = _ConversationStore({key: task.id})
        client = TestClient(
            _build_app(
                feature_flags=flags,
                conversation_store=conversation_store,
                scheduled_task_store=task_store,
            )
        )

        response = client.put(
            "/v1/sessions/conv_a/read-state",
            json={"last_seen": 1000, "unread": False, "viewed": True},
        )

        assert response.status_code == 204, response.text
        assert task_store.get_calls == [(task.id, True)]
        assert len(task_store.access_calls) == 1
        assert task_store.access_calls[0]["min_interval_seconds"] == 3600
        assert task_store.tasks[task.id].last_accessed_at is not None
        assert conversation_store.label_reads == [
            (
                "conv_a",
                (
                    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
                    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
                    SCHEDULED_TASK_RUN_LABEL_KEY,
                ),
            )
        ]


def test_viewed_read_state_uses_loaded_labels_and_launch_label_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._auth_helpers import SessionAccess
    from omnigent.server.routes.sessions import routes_core

    origin = _make_scheduled_task("origin_task")
    launch = _make_scheduled_task("launch_task")
    task_store = _ScheduledTaskStore({origin.id: origin, launch.id: launch})
    conversation_store = _ConversationStore()
    app = _build_app(
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "automation_stale_tips"}),
        conversation_store=conversation_store,
        scheduled_task_store=task_store,
    )
    session = _make_conversation("conv_a")
    session.labels = {
        SCHEDULED_TASK_ORIGIN_LABEL_KEY: origin.id,
        SCHEDULED_TASK_LAUNCH_LABEL_KEY: launch.id,
    }

    async def require_access(*_args: object, **_kwargs: object) -> SessionAccess:
        return SessionAccess(level=1, conversation=session)

    monkeypatch.setattr(routes_core, "_require_access_and_level", require_access)
    response = TestClient(app).put(
        "/v1/sessions/conv_a/read-state",
        json={"last_seen": 1000, "unread": False, "viewed": True},
    )

    assert response.status_code == 204, response.text
    assert task_store.get_calls == [(launch.id, True)]
    assert len(task_store.access_calls) == 1
    assert conversation_store.label_reads == []


@pytest.mark.parametrize(
    ("run_conversation_id", "should_stamp"),
    [("conv_a", True), ("another_session", False)],
)
def test_viewed_read_state_resolves_continued_automation_from_run_label(
    run_conversation_id: str, should_stamp: bool
) -> None:
    task = _make_scheduled_task("task_a")
    run = ScheduledTaskRun(
        id="run_a",
        scheduled_task_id=task.id,
        status="succeeded",
        scheduled_at=100,
        conversation_id=run_conversation_id,
    )
    task_store = _ScheduledTaskStore({task.id: task}, runs={run.id: run})
    conversation_store = _ConversationStore({SCHEDULED_TASK_RUN_LABEL_KEY: run.id})
    client = TestClient(
        _build_app(
            feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "automation_stale_tips"}),
            conversation_store=conversation_store,
            scheduled_task_store=task_store,
        )
    )

    response = client.put(
        "/v1/sessions/conv_a/read-state",
        json={"last_seen": 1000, "unread": False, "viewed": True},
    )

    assert response.status_code == 204, response.text
    assert task_store.run_calls == [run.id]
    assert task_store.get_calls == ([(task.id, True)] if should_stamp else [])
    assert len(task_store.access_calls) == int(should_stamp)
    assert (task_store.tasks[task.id].last_accessed_at is not None) is should_stamp
    assert conversation_store.label_reads == [
        (
            "conv_a",
            (
                SCHEDULED_TASK_ORIGIN_LABEL_KEY,
                SCHEDULED_TASK_LAUNCH_LABEL_KEY,
                SCHEDULED_TASK_RUN_LABEL_KEY,
            ),
        )
    ]


@pytest.mark.parametrize(
    ("body", "flag_on", "agent", "task_owner"),
    [
        ({"last_seen": 1000, "unread": False}, True, False, None),
        ({"last_seen": 1000, "unread": False, "viewed": False}, True, False, None),
        ({"last_seen": 1000, "unread": True, "viewed": True}, True, False, None),
        ({"last_seen": 1000, "unread": False, "viewed": True}, False, False, None),
        ({"last_seen": 1000, "unread": False, "viewed": True}, True, True, None),
        (
            {"last_seen": 1000, "unread": False, "viewed": True},
            True,
            False,
            "another@example.test",
        ),
    ],
)
def test_read_state_only_records_access_for_a_human_owner_view(
    body: dict[str, object], flag_on: bool, agent: bool, task_owner: str | None
) -> None:
    flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "automation_stale_tips" if flag_on else ""}
    )
    task = _make_scheduled_task("task_a", user_id=task_owner)
    task_store = _ScheduledTaskStore({task.id: task})
    conversation_store = _ConversationStore({SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id})
    client = TestClient(
        _build_app(
            feature_flags=flags,
            conversation_store=conversation_store,
            scheduled_task_store=task_store,
        )
    )
    headers = {ORCHESTRATION_SOURCE_HEADER: "agent"} if agent else None

    response = client.put("/v1/sessions/conv_a/read-state", json=body, headers=headers)

    assert response.status_code == 204, response.text
    assert task_store.access_calls == []
    should_check_access = (
        flag_on and not agent and body.get("viewed") is True and body["unread"] is False
    )
    expected_reads = [(task.id, True)] if should_check_access else []
    assert task_store.get_calls == expected_reads
    expected_label_reads = (
        [
            (
                "conv_a",
                (
                    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
                    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
                    SCHEDULED_TASK_RUN_LABEL_KEY,
                ),
            )
        ]
        if should_check_access
        else []
    )
    assert conversation_store.label_reads == expected_label_reads


def _build_item(user_id: str | None, conv: Conversation) -> object:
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
    ("startup", "live_status", "expected"),
    [
        ("pending", None, "running"),
        ("pending", "failed", "failed"),
        ("ready", None, "idle"),
        ("failed", None, "idle"),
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
