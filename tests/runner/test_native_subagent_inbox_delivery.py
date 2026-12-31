"""Native sub-agent completions must reach the parent inbox.

A native CLI sub-agent's completion is the forwarder's ``external_session_status:
idle`` (or ``failed``) event POSTed to the child's ``/events``. The runner turns
that into a ``sub_agent`` payload in the parent's async inbox (``sys_read_inbox``)
so the orchestrator wakes instead of busy-polling ``sys_session_get_history``.

Delivery is dropped whenever the runner's in-memory work entry for the child is
missing — a reconnect / restart wiped ``_subagent_work_by_child`` mid-turn, or a
``sys_session_create`` child never registered one (the server records a
``parent_session_id`` but no ``sub_agent_name``). The old code then returned
HTTP 204 and lost the completion. The fix rebuilds the entry from the server
snapshot before delivering, and returns 503 (so the forwarder retries) when
delivery still can't be confirmed on this runner.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, subagent_work
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)

# Reuse the proven runner-turn stubs from the sessions-native suite.
from tests.runner.helpers import NullServerClient, accept_subagent_turn

PARENT_SESSION_ID = "conv_parent_orchestrator"
CHILD_SESSION_ID = "conv_child_reviewer"


@pytest.fixture
def _clean_subagent_registry() -> Iterator[None]:
    """Snapshot and restore the process-wide sub-agent / inbox maps.

    The sub-agent work registry and inbox queues live in module-level dicts on
    ``omnigent.runner.app`` that otherwise leak across tests. Clear them before
    the test and restore the originals after.
    """
    saved = (
        dict(subagent_work._subagent_work_by_child),
        {k: set(v) for k, v in subagent_work._subagent_work_by_parent.items()},
        dict(subagent_work._session_inboxes_ref),
        set(subagent_work._drained_delivered_subagent_children),
        set(subagent_work._subagent_recovery_done),
        dict(subagent_work._subagent_recovery_locks),
        dict(subagent_work._children_reporting_start),
        dict(subagent_work._children_accepted_turns),
        {k: set(v) for k, v in subagent_work._pending_child_acceptances.items()},
        dict(subagent_work._subagent_wake_fences),
        dict(subagent_work._fenced_subagent_wakes),
    )
    subagent_work._subagent_work_by_child.clear()
    subagent_work._subagent_work_by_parent.clear()
    subagent_work._session_inboxes_ref.clear()
    subagent_work._drained_delivered_subagent_children.clear()
    subagent_work._subagent_recovery_done.clear()
    subagent_work._subagent_recovery_locks.clear()
    subagent_work._children_reporting_start.clear()
    subagent_work._children_accepted_turns.clear()
    subagent_work._pending_child_acceptances.clear()
    subagent_work._subagent_wake_fences.clear()
    subagent_work._fenced_subagent_wakes.clear()
    try:
        yield
    finally:
        subagent_work._subagent_work_by_child.clear()
        subagent_work._subagent_work_by_child.update(saved[0])
        subagent_work._subagent_work_by_parent.clear()
        subagent_work._subagent_work_by_parent.update(saved[1])
        subagent_work._session_inboxes_ref.clear()
        subagent_work._session_inboxes_ref.update(saved[2])
        subagent_work._drained_delivered_subagent_children.clear()
        subagent_work._drained_delivered_subagent_children.update(saved[3])
        subagent_work._subagent_recovery_done.clear()
        subagent_work._subagent_recovery_done.update(saved[4])
        subagent_work._subagent_recovery_locks.clear()
        subagent_work._subagent_recovery_locks.update(saved[5])
        subagent_work._children_reporting_start.clear()
        subagent_work._children_reporting_start.update(saved[6])
        subagent_work._children_accepted_turns.clear()
        subagent_work._children_accepted_turns.update(saved[7])
        subagent_work._pending_child_acceptances.clear()
        subagent_work._pending_child_acceptances.update(saved[8])
        subagent_work._subagent_wake_fences.clear()
        subagent_work._subagent_wake_fences.update(saved[9])
        subagent_work._fenced_subagent_wakes.clear()
        subagent_work._fenced_subagent_wakes.update(saved[10])


class _SnapshotServerClient(NullServerClient):
    """Server client whose ``GET /v1/sessions/{child}`` carries the sub-agent snapshot.

    Mirrors ``SessionResponse`` (server routes/sessions.py): the authoritative
    source the runner uses to rebuild a lost sub-agent work entry. The body is
    configurable so a test can model a declared sub-agent (``sub_agent_name``
    set), a ``sys_session_create`` child (``sub_agent_name`` null but
    ``parent_session_id`` set + ``agent_name``), or a top-level session (no
    parent). All other endpoints fall through to the empty-200 base.
    """

    def __init__(
        self, child_body: dict[str, Any], parent_body: dict[str, Any] | None = None
    ) -> None:
        """Configure the bodies returned for the child and parent session GETs."""
        self._child_body = child_body
        self._parent_body = parent_body

    class _Resp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

        def raise_for_status(self) -> None:
            return None

    async def get(self, url: str, **kwargs: Any) -> Any:
        del kwargs
        if url.rstrip("/").endswith(CHILD_SESSION_ID):
            return self._Resp(self._child_body)
        if self._parent_body is not None and url.rstrip("/").endswith(PARENT_SESSION_ID):
            return self._Resp(self._parent_body)
        if url.rstrip("/").endswith("/items"):
            return self._Resp({"data": [], "has_more": False})
        return self._Response()


DISPATCH_ID = "subagent_dispatch0001"
_CHILD_RESULT_ITEM: dict[str, Any] = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "review complete: LGTM"}],
}


def _child_summary(**overrides: Any) -> dict[str, Any]:
    """
    Build a terminal child-session summary as the sessions API returns it.

    :param overrides: Field overrides, e.g. ``current_task_status="failed"``.
    :returns: Child summary carrying an undrained dispatch id by default.
    """
    summary: dict[str, Any] = {
        "id": CHILD_SESSION_ID,
        "tool": "reviewer",
        "session_name": "review",
        "current_task_status": "completed",
        "labels": {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: DISPATCH_ID},
    }
    summary.update(overrides)
    return summary


class _RecoveryServerClient(NullServerClient):
    """Serve the durable child records that restart recovery reads."""

    def __init__(
        self,
        children: list[dict[str, Any]],
        *,
        child_items: list[dict[str, Any]] | None = None,
        failed_item_sessions: set[str] | None = None,
    ) -> None:
        """
        Configure the child list and transcript returned by the fake server.

        :param children: Parent's child-session summaries.
        :param child_items: Child transcript, newest first.
        :param failed_item_sessions: Session ids whose item read returns 503.
        """
        self.children = children
        self.child_items = [_CHILD_RESULT_ITEM] if child_items is None else child_items
        self.failed_item_sessions = failed_item_sessions or set()
        self.requests: list[tuple[str, dict[str, Any]]] = []

    class _Resp:
        """Minimal HTTP response carrying a JSON payload."""

        def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
            """
            Store one JSON response payload.

            :param payload: JSON object returned by :meth:`json`.
            :param status_code: HTTP status exposed to production code.
            """
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, Any]:
            """Return the configured JSON payload."""
            return self._payload

    async def get(self, url: str, **kwargs: Any) -> Any:
        """
        Return child summaries and transcripts for recovery reads.

        :param url: Requested sessions API path.
        :param kwargs: HTTP request options; ``params`` are recorded.
        :returns: Minimal response for the requested resource.
        """
        params = dict(kwargs.get("params") or {})
        self.requests.append((url, params))
        if url.endswith(f"/{PARENT_SESSION_ID}/child_sessions"):
            return self._Resp({"data": self.children, "has_more": False})
        if url.endswith("/items"):
            session_id = url.rstrip("/").split("/")[-2]
            if session_id in self.failed_item_sessions:
                return self._Resp({}, status_code=503)
            return self._Resp({"data": self.child_items, "has_more": False})
        return self._Resp({"data": [], "has_more": False})


def _child_snapshot(
    *,
    sub_agent_name: str | None,
    parent_session_id: str | None,
    agent_name: str | None = "cursor-native-ui",
) -> dict[str, Any]:
    """Build a child ``SessionResponse``-shaped body."""
    return {
        "id": CHILD_SESSION_ID,
        "agent_id": "ag_reviewer",
        "agent_name": agent_name,
        "sub_agent_name": sub_agent_name,
        "parent_session_id": parent_session_id,
        "created_at": 0,
        "workspace": None,
    }


def _parent_snapshot(*, parent_session_id: str | None) -> dict[str, Any]:
    """Build the parent's ``SessionResponse``-shaped body."""
    return {
        "id": PARENT_SESSION_ID,
        "agent_id": "ag_orchestrator",
        "agent_name": "claude-native-ui",
        "sub_agent_name": "explorer" if parent_session_id else None,
        "parent_session_id": parent_session_id,
        "created_at": 0,
        "workspace": None,
    }


async def _post_native_idle(
    *,
    child_body: dict[str, Any],
    seed_parent_inbox: bool,
    register_work: bool,
    output: str = "review complete: LGTM",
    parent_body: dict[str, Any] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """POST a native ``external_session_status: idle`` and return (http, inbox items).

    Models the forwarder reporting a finished native sub-agent turn.
    ``register_work`` seeds the in-memory work entry (the healthy case); leaving
    it ``False`` models a reconnect-wiped map or a ``sys_session_create`` child
    the dispatch never registered. ``seed_parent_inbox`` controls whether the
    parent's inbox queue is present on this runner. ``parent_body`` is the
    parent's session snapshot; when omitted the parent reads as top-level.
    """
    if seed_parent_inbox:
        subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    if register_work:
        subagent_work.register_subagent_work(
            parent_session_id=PARENT_SESSION_ID,
            child_session_id=CHILD_SESSION_ID,
            agent="reviewer",
            title="review",
        )

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return AgentSpec(
            spec_version=1,
            name="reviewer",
            executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        )

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SnapshotServerClient(child_body, parent_body),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            f"/v1/sessions/{CHILD_SESSION_ID}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "output": output},
            },
        )

    inbox = subagent_work._session_inboxes_ref.get(PARENT_SESSION_ID)
    items: list[dict[str, Any]] = []
    if inbox is not None:
        while not inbox.empty():
            items.append(inbox.get_nowait())
    return resp.status_code, items


class _WakeClient(_SnapshotServerClient):
    """Record wake messages while serving persisted child identity and results."""

    def __init__(
        self, child_body: dict[str, Any], *, origin: str, restart_status: str = "completed"
    ) -> None:
        """
        Serve ``child_body`` for the child and its result for every origin.

        :param origin: How the child's work registers, e.g. ``"restart"`` to list it
            among the parent's children for restart recovery.
        :param restart_status: The listed child's ``current_task_status``, e.g.
            ``"in_progress"`` for a child still running when the runner restarted.
        """
        super().__init__(child_body)
        self.origin = origin
        self.restart_status = restart_status
        self.wakes: list[dict[str, Any]] = []

    async def get(self, url: str, **kwargs: Any) -> Any:
        if url.endswith("/child_sessions"):
            labels = self._child_body["labels"]
            children = (
                [_child_summary(labels=labels, current_task_status=self.restart_status)]
                if self.origin == "restart"
                else []
            )
            return self._Resp({"data": children, "has_more": False})
        if url.endswith("/items"):
            return self._Resp({"data": [_CHILD_RESULT_ITEM], "has_more": False})
        return await super().get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        if url == f"/v1/sessions/{PARENT_SESSION_ID}/events":
            self.wakes.append(kwargs["json"])
        return await super().post(url, **kwargs)


def _wake_test_app(parent_harness: str, server: _WakeClient) -> Any:
    """
    Build a runner whose parent runs ``parent_harness`` and whose child is native.

    :param parent_harness: The parent's harness, e.g. ``"claude-native"``.
    :param server: Fake server client the runner reports to.
    :returns: The runner app.
    """

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del session_id
        child_harness = (
            "antigravity-native" if parent_harness == "antigravity-native" else "codex-native"
        )
        is_parent = agent_id == "ag_orchestrator"
        return AgentSpec(
            spec_version=1,
            name="orchestrator" if is_parent else "reviewer",
            executor=ExecutorSpec(
                type="omnigent",
                config={"harness": parent_harness if is_parent else child_harness},
            ),
        )

    return create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=server,  # type: ignore[arg-type]
    )


async def _register_child_work(
    client: httpx.AsyncClient, *, origin: str, labels: dict[str, str], wrapper: str | None
) -> None:
    """
    Register the child's work with the parent along one registration path.

    :param origin: ``"dispatch"``, ``"init-envelope"``, or ``"snapshot"`` and
        ``"restart"``, which the child's completion registers on its own.
    :param labels: Child session labels, carrying its dispatch id.
    :param wrapper: Child wrapper label, e.g. ``"codex-native-ui"``.
    """
    if origin == "init-envelope":
        from omnigent.runner.session_init_protocol import (
            SESSION_INIT_PAYLOAD_KEY,
            SESSION_INIT_PROTOCOL_VERSION,
            RunnerSessionInitEnvelope,
            RunnerSessionInitSnapshot,
        )

        envelope = RunnerSessionInitEnvelope(
            protocol_version=SESSION_INIT_PROTOCOL_VERSION,
            server_version="0.16.0",
            session_id=CHILD_SESSION_ID,
            agent_id="ag_reviewer",
            snapshot=RunnerSessionInitSnapshot(
                created_at=1,
                updated_at=1,
                parent_session_id=PARENT_SESSION_ID,
                labels=labels,
            ),
        )
        response = await client.post(
            "/v1/sessions",
            json={
                "session_id": CHILD_SESSION_ID,
                "agent_id": "ag_reviewer",
                SESSION_INIT_PAYLOAD_KEY: envelope.model_dump(mode="json"),
            },
        )
        assert response.status_code == 201, response.text
    if origin == "dispatch":
        subagent_work.register_subagent_work(
            parent_session_id=PARENT_SESSION_ID,
            child_session_id=CHILD_SESSION_ID,
            agent="reviewer",
            title="review",
            wrapper_label=wrapper,
        )


async def _post_child_idles(client: httpx.AsyncClient) -> None:
    """Report the child's finished turn twice; the duplicate must not deliver again."""
    for _ in range(2):
        response = await client.post(
            f"/v1/sessions/{CHILD_SESSION_ID}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "output": "review complete: LGTM"},
            },
        )
        assert response.status_code == 204, response.text
    # Yield to the scheduled wake POST, which completes against the in-memory client.
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["dispatch", "snapshot", "init-envelope", "restart"])
@pytest.mark.parametrize(
    ("parent_harness", "wrapper", "expects_wake"),
    [
        ("codex-native", None, True),
        ("codex-native", "codex-native-ui", True),
        ("codex-native", "codex-native-ui-subagent", False),
        ("claude-native", None, True),
        ("claude-native", "codex-native-ui", True),
        ("claude-native", "codex-native-ui-subagent", False),
        ("antigravity-native", "antigravity-native-ui", True),
        ("antigravity-native", "antigravity-native-ui-subagent", False),
    ],
)
async def test_parent_wake_follows_child_ownership(
    _clean_subagent_registry: None,
    monkeypatch: pytest.MonkeyPatch,
    parent_harness: str,
    origin: str,
    wrapper: str | None,
    expects_wake: bool,
) -> None:
    """Completion wakes follow child ownership across each registration path."""
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    labels = {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: DISPATCH_ID}
    if wrapper is not None:
        labels[WRAPPER_LABEL_KEY] = wrapper
    child_body = _child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID)
    child_body["labels"] = labels

    server = _WakeClient(child_body, origin=origin)
    app = _wake_test_app(parent_harness, server)
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json={"session_id": PARENT_SESSION_ID, "agent_id": "ag_orchestrator"},
        )
        assert response.status_code == 201, response.text
        await _register_child_work(client, origin=origin, labels=labels, wrapper=wrapper)
        await _post_child_idles(client)

    entry = subagent_work.get_subagent_work(CHILD_SESSION_ID)
    assert entry is not None
    assert entry.wrapper_label == wrapper
    inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
    assert inbox.qsize() == 1
    assert inbox.get_nowait()["output"] == "review complete: LGTM"
    if expects_wake:
        assert len(server.wakes) == 1
        assert "sys_read_inbox" in server.wakes[0]["data"]["content"][0]["text"]
    else:
        assert server.wakes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "parent_harness", "fenced", "accepted", "expects_wake"),
    [
        *(
            (origin, parent_harness, True, True, False)
            for origin in ("dispatch", "snapshot", "init-envelope", "restart")
            for parent_harness in ("codex-native", "claude-sdk")
        ),
        # An older server's interrupt carries no fence.
        ("dispatch", "codex-native", False, True, True),
        # With no terminal to stop, the parent's interrupt fails and leaves wakes on.
        ("dispatch", "claude-native", True, False, True),
    ],
)
async def test_interrupted_parent_keeps_sub_agent_results_without_waking(
    _clean_subagent_registry: None,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    parent_harness: str,
    fenced: bool,
    accepted: bool,
    expects_wake: bool,
) -> None:
    """A fenced interrupt keeps a sub-agent's result in the inbox without waking the parent."""
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    labels = {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: DISPATCH_ID}
    child_body = _child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID)
    child_body["labels"] = labels

    server = _WakeClient(child_body, origin=origin, restart_status="in_progress")
    app = _wake_test_app(parent_harness, server)
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json={"session_id": PARENT_SESSION_ID, "agent_id": "ag_orchestrator"},
        )
        assert response.status_code == 201, response.text
        await _register_child_work(client, origin=origin, labels=labels, wrapper=None)
        interrupt: dict[str, Any] = {"type": "interrupt"}
        if fenced:
            interrupt["fence_subagent_wakes"] = True
        response = await client.post(f"/v1/sessions/{PARENT_SESSION_ID}/events", json=interrupt)
        assert (response.status_code < 400) is accepted, response.text
        await _post_child_idles(client)

    inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
    assert inbox.qsize() == 1
    assert inbox.get_nowait()["output"] == "review complete: LGTM"
    assert len(server.wakes) == int(expects_wake)


@pytest.mark.asyncio
async def test_native_completion_recovers_reconnect_wiped_work_entry(
    _clean_subagent_registry: None,
) -> None:
    """A declared native sub-agent still delivers after its work entry was lost.

    With no in-memory work entry (a reconnect wiped it mid-turn), the idle edge
    dropped silently on the old code. The fix rebuilds the entry from the
    snapshot's ``parent_session_id`` + ``sub_agent_name`` and delivers.
    """
    http, items = await _post_native_idle(
        child_body=_child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID),
        seed_parent_inbox=True,
        register_work=False,
    )

    assert items, (
        "native sub-agent reported idle but nothing was delivered to the parent "
        "inbox: the work entry was missing (reconnect-wiped) and the idle edge "
        f"was silently 204-acked. (http={http})"
    )
    payload = items[0]
    assert payload["type"] == "sub_agent"
    assert payload["conversation_id"] == CHILD_SESSION_ID
    assert payload["status"] == "completed"
    assert payload["output"] == "review complete: LGTM"


@pytest.mark.asyncio
async def test_sys_session_create_child_without_sub_agent_name_delivers(
    _clean_subagent_registry: None,
) -> None:
    """A ``sys_session_create`` child (no ``sub_agent_name``) still wakes the parent.

    The child has ``agent_name: cursor-native-ui`` but ``sub_agent_name: null``,
    and the dispatch never registered a work entry. The fix recovers the parent
    link from the snapshot (keying on ``parent_session_id``) and labels the work
    with the agent name.
    """
    http, items = await _post_native_idle(
        child_body=_child_snapshot(
            sub_agent_name=None,
            parent_session_id=PARENT_SESSION_ID,
            agent_name="cursor-native-ui",
        ),
        seed_parent_inbox=True,
        register_work=False,
    )

    assert items, (
        f"sys_session_create child reported idle but the parent inbox stayed empty. (http={http})"
    )
    assert items[0]["status"] == "completed"
    assert items[0]["agent"] == "cursor-native-ui"


@pytest.mark.asyncio
async def test_healthy_registered_work_entry_still_delivers(
    _clean_subagent_registry: None,
) -> None:
    """Control: the normal path (work entry present) keeps delivering.

    Guards against the fix regressing the common case where dispatch already
    registered the work entry on this runner.
    """
    http, items = await _post_native_idle(
        child_body=_child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID),
        seed_parent_inbox=True,
        register_work=True,
    )

    assert http == 204
    assert items and items[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_undeliverable_native_completion_returns_503_not_silent_204(
    _clean_subagent_registry: None,
) -> None:
    """A recoverable sub-agent whose parent inbox is elsewhere must 503, not 204.

    When the parent inbox is not on this runner (the parent lives on a different
    runner, or the runner restarted and lost it), delivery cannot be confirmed.
    The handler must return 503 so the forwarder retries and server-side recovery
    re-routes to the parent's runner — instead of a silent 204 that drops it.
    """
    http, items = await _post_native_idle(
        child_body=_child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID),
        seed_parent_inbox=False,
        register_work=False,
    )

    assert http == 503, (
        "an undeliverable native sub-agent completion was acked with "
        f"http={http}; expected 503 so the forwarder retries. Items={items!r}"
    )


@pytest.mark.asyncio
async def test_nested_subagent_parent_without_inbox_is_acked(
    _clean_subagent_registry: None,
) -> None:
    """A completion whose parent is itself a sub-agent is ACKed without an inbox.

    Claude Code sub-agents can fan out further, and the forwarder mirrors the
    grandchildren under the mid-level child. That parent is never initialized
    on the runner, so its inbox never exists and a 503 only made the forwarder
    retry every 30 s for the life of the runner; the result reaches the parent
    natively inside the Claude process. The entry stays terminal and
    undelivered so a parent that does run here later can still receive it.
    """
    http, items = await _post_native_idle(
        child_body=_child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID),
        seed_parent_inbox=False,
        register_work=False,
        parent_body=_parent_snapshot(parent_session_id="conv_top_level"),
    )

    assert http == 204
    assert items == []
    entry = subagent_work.get_subagent_work(CHILD_SESSION_ID)
    assert entry is not None
    assert entry.status == "completed"
    assert entry.delivered is False


@pytest.mark.asyncio
async def test_retained_result_is_delivered_when_parent_inbox_is_created(
    _clean_subagent_registry: None,
) -> None:
    """A result acknowledged without a parent inbox is delivered once the inbox exists.

    After the nested-parent 204 the forwarder never resends, so the runner must
    hand the retained result over itself when it creates the parent's inbox
    (session init or a drain), the way the pending retry used to the moment
    the inbox appeared. Delivered exactly once.
    """
    child_body = _child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return AgentSpec(
            spec_version=1,
            name="reviewer",
            executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        )

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SnapshotServerClient(  # type: ignore[arg-type]
            child_body, _parent_snapshot(parent_session_id="conv_top_level")
        ),
    )
    async with _runner_client(app) as client:
        acked = await client.post(
            f"/v1/sessions/{CHILD_SESSION_ID}/events",
            json={"type": "external_session_status", "data": {"status": "idle", "output": "x"}},
        )
        assert acked.status_code == 204
        assert PARENT_SESSION_ID not in subagent_work._session_inboxes_ref

        # The parent's inbox appears on this process; a second creation is a no-op.
        await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)
        await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)

    inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
    assert inbox.qsize() == 1
    delivered = inbox.get_nowait()
    assert delivered["task_id"] == CHILD_SESSION_ID
    assert delivered["status"] == "completed"
    entry = subagent_work.get_subagent_work(CHILD_SESSION_ID)
    assert entry is not None
    assert entry.delivered is True


@pytest.mark.asyncio
async def test_replayed_idle_after_drain_does_not_redeliver(
    _clean_subagent_registry: None,
) -> None:
    """The recovery must not re-deliver a child already delivered and drained.

    Guards the snapshot-recovery arm against a duplicate: once a completion was
    delivered and the parent drained it, the runner keeps a delivered tombstone.
    A replayed idle whose snapshot *does* carry a ``parent_session_id`` (the
    production shape) must NOT rebuild the work entry and re-enqueue — it stays a
    benign already-delivered 204. (The existing suite's dedup test uses a stub
    snapshot with no parent, so it would not catch a recovery-induced re-deliver.)
    """
    child_body = _child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID)
    # First completion delivers normally.
    http1, items1 = await _post_native_idle(
        child_body=child_body, seed_parent_inbox=True, register_work=True
    )
    assert http1 == 204
    assert len(items1) == 1  # drained by the helper

    # Mark the child delivered-and-drained, exactly as sys_read_inbox does.
    subagent_work.unregister_subagent_work(CHILD_SESSION_ID, remember_drained_delivery=True)
    assert subagent_work.get_subagent_work(CHILD_SESSION_ID) is None

    # Replay the idle — snapshot carries a parent, so a naive recovery would
    # rebuild the entry and re-deliver. The tombstone guard must prevent that.
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return AgentSpec(
            spec_version=1,
            name="reviewer",
            executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        )

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SnapshotServerClient(child_body),  # type: ignore[arg-type]
    )
    inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
    async with _runner_client(app) as client:
        replay = await client.post(
            f"/v1/sessions/{CHILD_SESSION_ID}/events",
            json={"type": "external_session_status", "data": {"status": "idle", "output": "x"}},
        )

    assert replay.status_code == 204
    assert inbox.qsize() == 0, "replayed idle re-delivered a duplicate to the parent inbox"


@pytest.mark.asyncio
async def test_top_level_session_idle_is_noop(
    _clean_subagent_registry: None,
) -> None:
    """A top-level session (no parent) idle edge stays a quiet 204 no-op.

    Ensures the recovery arm does not mis-classify a non-sub-agent sender as a
    sub-agent and start 503-ing or fabricating inbox deliveries.
    """
    http, items = await _post_native_idle(
        child_body=_child_snapshot(sub_agent_name=None, parent_session_id=None),
        seed_parent_inbox=True,
        register_work=False,
    )

    assert http == 204
    assert items == []


@pytest.mark.asyncio
async def test_runner_restart_recovers_undrained_terminal_child(
    _clean_subagent_registry: None,
) -> None:
    """A fresh runner rebuilds an undrained child result from the receipt gap.

    Nothing survives the process: no work entry, inbox item, or drained
    tombstone. The child carries a dispatch id but no delivered-id receipt,
    so initializing the parent must re-queue its result under that same id.
    """
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """
        Return the parent spec needed by the public initialization route.

        :param agent_id: Bound agent id supplied by initialization.
        :param session_id: Parent session id being initialized.
        :returns: Minimal parent agent specification.
        """
        del agent_id, session_id
        return AgentSpec(spec_version=1, name="orchestrator")

    server_client = _RecoveryServerClient([_child_summary()])
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json={"session_id": PARENT_SESSION_ID, "agent_id": "ag_orchestrator"},
        )

    assert response.status_code == 201
    inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
    assert inbox.qsize() == 1
    payload = inbox.get_nowait()
    assert payload["conversation_id"] == CHILD_SESSION_ID
    assert payload["status"] == "completed"
    assert payload["output"] == "review complete: LGTM"
    assert payload["work_id"] == DISPATCH_ID
    child_reads = [
        params
        for url, params in server_client.requests
        if url.endswith(f"/{CHILD_SESSION_ID}/items")
    ]
    assert child_reads == [{"limit": "100", "order": "desc"}]
    request_count = len(server_client.requests)
    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)
    assert len(server_client.requests) == request_count


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "labels",
    [
        {
            subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: DISPATCH_ID,
            subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY: DISPATCH_ID,
        },
        {},
    ],
)
async def test_runner_restart_skips_drained_and_unstamped_children(
    _clean_subagent_registry: None,
    labels: dict[str, str],
) -> None:
    """A matching receipt, or a child created before receipts, is not replayed.

    :param _clean_subagent_registry: Isolates module-level runner state.
    :param labels: Either a drained turn's labels or a legacy child's none.
    """
    subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    server_client = _RecoveryServerClient([_child_summary(labels=labels)])
    app = create_runner_app(server_client=server_client)  # type: ignore[arg-type]

    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)

    assert subagent_work._session_inboxes_ref[PARENT_SESSION_ID].empty()
    assert subagent_work.get_subagent_work(CHILD_SESSION_ID) is None
    assert not any(url.endswith("/items") for url, _ in server_client.requests)


@pytest.mark.asyncio
async def test_runner_restart_replays_continued_turn_with_stale_receipt(
    _clean_subagent_registry: None,
) -> None:
    """A receipt for an earlier turn cannot mask a continued child's new turn."""
    subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    labels = {
        subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: "subagent_turn2",
        subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY: "subagent_turn1",
    }
    app = create_runner_app(
        server_client=_RecoveryServerClient([_child_summary(labels=labels)]),  # type: ignore[arg-type]
    )

    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)

    payload = subagent_work._session_inboxes_ref[PARENT_SESSION_ID].get_nowait()
    assert payload["work_id"] == "subagent_turn2"
    assert payload["output"] == "review complete: LGTM"


@pytest.mark.asyncio
async def test_drain_before_session_init_still_recovers(
    _clean_subagent_registry: None,
) -> None:
    """A drain that runs before the session is initialized still recovers.

    After a reconnect the server can dispatch a pending message before it
    re-initializes the session on the replacement runner, so the parent has no
    inbox yet when ``sys_read_inbox`` runs. Recovery must create the inbox and
    queue the result rather than treat the missing inbox as nothing to do.
    """
    app = create_runner_app(
        server_client=_RecoveryServerClient([_child_summary()]),  # type: ignore[arg-type]
    )
    assert PARENT_SESSION_ID not in subagent_work._session_inboxes_ref

    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)

    payload = subagent_work._session_inboxes_ref[PARENT_SESSION_ID].get_nowait()
    assert payload["conversation_id"] == CHILD_SESSION_ID
    assert payload["output"] == "review complete: LGTM"


@pytest.mark.asyncio
async def test_runner_restart_recovers_text_less_final_turn_as_no_output(
    _clean_subagent_registry: None,
) -> None:
    """The newest assistant message wins even without text, as in live delivery.

    Walking past it to an older message would surface a previous turn's text
    as this turn's result.
    """
    subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    child_items = [
        {"type": "message", "role": "assistant", "content": []},
        _CHILD_RESULT_ITEM,
    ]
    app = create_runner_app(
        server_client=_RecoveryServerClient([_child_summary()], child_items=child_items),  # type: ignore[arg-type]
    )

    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)

    payload = subagent_work._session_inboxes_ref[PARENT_SESSION_ID].get_nowait()
    assert payload["status"] == "completed"
    assert payload["output"] == ""


@pytest.mark.asyncio
async def test_runner_restart_recovers_failed_child_error(
    _clean_subagent_registry: None,
) -> None:
    """A failed child replays its durable error without reading its transcript."""
    subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    server_client = _RecoveryServerClient(
        [
            _child_summary(
                current_task_status="failed",
                last_task_error={"code": "required_terminal_exited", "message": "pane died"},
            )
        ]
    )
    app = create_runner_app(server_client=server_client)  # type: ignore[arg-type]

    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)

    payload = subagent_work._session_inboxes_ref[PARENT_SESSION_ID].get_nowait()
    assert payload["status"] == "failed"
    assert payload["output"] == "pane died"
    assert not any(url.endswith("/items") for url, _ in server_client.requests)


@pytest.mark.asyncio
async def test_runner_restart_retries_after_child_history_read_failure(
    _clean_subagent_registry: None,
) -> None:
    """A failed transcript read leaves the scan unfinished so the drain retries it."""
    subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    server_client = _RecoveryServerClient(
        [_child_summary()], failed_item_sessions={CHILD_SESSION_ID}
    )
    app = create_runner_app(server_client=server_client)  # type: ignore[arg-type]

    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)
    assert subagent_work._session_inboxes_ref[PARENT_SESSION_ID].empty()
    assert PARENT_SESSION_ID not in subagent_work._subagent_recovery_done

    server_client.failed_item_sessions.clear()
    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)

    payload = subagent_work._session_inboxes_ref[PARENT_SESSION_ID].get_nowait()
    assert payload["conversation_id"] == CHILD_SESSION_ID
    assert PARENT_SESSION_ID in subagent_work._subagent_recovery_done


@pytest.mark.asyncio
async def test_concurrent_recovery_scans_deliver_exactly_once(
    _clean_subagent_registry: None,
) -> None:
    """Session initialization racing a ``sys_read_inbox`` drain queues one result."""

    class _YieldingRecoveryServerClient(_RecoveryServerClient):
        """Yield to the event loop on every read, exposing the interleaving."""

        async def get(self, url: str, **kwargs: Any) -> Any:
            await asyncio.sleep(0)
            return await super().get(url, **kwargs)

    subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    app = create_runner_app(
        server_client=_YieldingRecoveryServerClient([_child_summary()]),  # type: ignore[arg-type]
    )

    await asyncio.gather(
        app.state.recover_undrained_subagent_results(PARENT_SESSION_ID),
        app.state.recover_undrained_subagent_results(PARENT_SESSION_ID),
    )

    assert subagent_work._session_inboxes_ref[PARENT_SESSION_ID].qsize() == 1


@pytest.mark.asyncio
async def test_routed_child_off_its_native_spec_still_delivers(
    _clean_subagent_registry: None,
) -> None:
    """A child routed onto an SDK harness delivers, though its spec says native.

    The Smart Routing shape: polly's ``claude_code`` worker declares
    ``claude-native``, but a routed child is forwarded ``harness_override`` and
    actually runs ``claude-sdk``. The runner read the harness off the cached
    SPEC, so the turn looked native and its completion was left to a native
    path that never runs — the parent waited forever while the pi sibling
    (whose spec harness is already non-native) was the only one to report.
    """
    subagent_work._session_inboxes_ref[PARENT_SESSION_ID] = asyncio.Queue()
    subagent_work.register_subagent_work(
        parent_session_id=PARENT_SESSION_ID,
        child_session_id=CHILD_SESSION_ID,
        agent="claude_code",
        title="joke-claude",
    )
    harness_client = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.output_text.delta", "delta": "knock knock"}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return AgentSpec(
            spec_version=1,
            name="claude_code",
            executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        )

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
    async with _runner_client(app) as client:
        resp = await client.post(
            f"/v1/sessions/{CHILD_SESSION_ID}/events",
            json={
                "type": "message",
                "agent_id": "ag_reviewer",
                "harness_override": "claude-sdk",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "tell me a joke"}],
                },
            },
        )
        assert resp.status_code in (200, 202), resp.text
        for _ in range(200):
            if not inbox.empty():
                break
            await asyncio.sleep(0.01)

    items: list[dict[str, Any]] = []
    while not inbox.empty():
        items.append(inbox.get_nowait())
    assert items, (
        "a routed child finished its turn but nothing reached the parent inbox: "
        "the runner read the harness off the spec (claude-native) instead of the "
        "forwarded harness_override (claude-sdk)"
    )
    assert items[0]["status"] == "completed"
    assert items[0]["conversation_id"] == CHILD_SESSION_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("harness_name", ["cursor-native", "claude-sdk"])
@pytest.mark.parametrize("error_code", [None, "runner_disconnected", "runner_failed_to_start"])
@pytest.mark.parametrize("previous_execution", ["new", "finished", "active", "messaged"])
async def test_recovered_child_continues_same_dispatch_before_delivering_result(
    _clean_subagent_registry: None,
    monkeypatch: pytest.MonkeyPatch,
    error_code: str | None,
    previous_execution: str,
    harness_name: str,
) -> None:
    """Parent initialization keeps the child pending; child init resumes its task once."""
    from unittest.mock import AsyncMock

    from omnigent.entities import Conversation
    from omnigent.runner.session_init_protocol import build_runner_session_init_payload
    from tests.runner.conftest import _sse

    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    monkeypatch.setattr(runner_app, "_resolve_native_spawn_env", AsyncMock(return_value={}))
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_recovered"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_recovered"}}),
        ]
    )
    started, release = asyncio.Event(), asyncio.Event()
    if previous_execution == "messaged":
        original = _ScriptedHarnessClient._StreamHandle.aiter_text

        async def gated_stream(handle: Any) -> Any:
            started.set()
            await release.wait()
            async for frame in original(handle):
                yield frame

        monkeypatch.setattr(_ScriptedHarnessClient._StreamHandle, "aiter_text", gated_stream)
    pm = _FakeProcessManager(harness)
    server = _RecoveryServerClient(
        [
            _child_summary(
                current_task_status="failed" if error_code else "in_progress",
                last_task_error={"code": error_code, "message": "runner lost"},
            )
        ]
    )

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        if agent_id == "ag_reviewer":
            return AgentSpec(
                spec_version=1,
                name="worker",
                executor=ExecutorSpec(type="omnigent", config={"harness": harness_name}),
            )
        return AgentSpec(spec_version=1, name="orchestrator")

    resources = runner_app.SessionResourceRegistry()
    app = create_runner_app(
        resource_registry=resources,
        process_manager=pm,
        spec_resolver=resolve,
        server_client=server,  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        parent = await client.post(
            "/v1/sessions", json={"session_id": PARENT_SESSION_ID, "agent_id": "ag_orchestrator"}
        )
        assert parent.status_code == 201, parent.text
        inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
        entry = subagent_work.get_subagent_work(CHILD_SESSION_ID)
        assert entry is not None and entry.work_id == DISPATCH_ID
        assert entry.status not in {"failed", "completed", "cancelled"}
        assert inbox.empty(), "runner crash was delivered as a finished child result"
        child = Conversation(
            id=CHILD_SESSION_ID,
            agent_id="ag_reviewer",
            runner_id="replacement",
            root_conversation_id=PARENT_SESSION_ID,
            parent_conversation_id=PARENT_SESSION_ID,
            created_at=0,
            updated_at=0,
        )
        payload = build_runner_session_init_payload(
            child,
            server_version="test",
            resume_interrupted_turn=True,
        )
        if previous_execution in {"finished", "active"}:
            # Runner A retains its old turn epoch while this child ran on B.
            app.state.begin_turn_slot(CHILD_SESSION_ID)
            app.state.active_turns.pop(CHILD_SESSION_ID)
        if previous_execution == "active":
            resources.note_external_session_status(CHILD_SESSION_ID, "running")
        if previous_execution == "messaged":
            message = await client.post(
                f"/v1/sessions/{CHILD_SESSION_ID}/events",
                json={
                    "type": "message",
                    "agent_id": "ag_reviewer",
                    "content": [{"type": "input_text", "text": "new user instruction"}],
                },
            )
            assert message.status_code == 202, message.text
            await asyncio.wait_for(started.wait(), timeout=5)
        for _ in range(2):
            result = await client.post("/v1/sessions", json=payload)
            assert result.status_code == 201
        if previous_execution == "active":
            assert not harness.posted_bodies, "a surviving native turn must not get another prompt"
        elif previous_execution == "messaged":
            assert len(harness.posted_bodies) == 1
            content = str(harness.posted_bodies[0]["content"])
            assert "new user instruction" in content
            assert "Continue the existing task" not in content
            release.set()
        else:
            for _ in range(100):
                if harness.posted_bodies:
                    break
                await asyncio.sleep(0.01)
            assert len(harness.posted_bodies) == 1, (
                "interrupted child must receive one continuation turn"
            )
            assert "Continue the existing task" in str(harness.posted_bodies[0]["content"])
        if harness_name == "cursor-native" or previous_execution == "active":
            # A surviving turn completes through its existing status forwarder.
            await client.post(
                f"/v1/sessions/{CHILD_SESSION_ID}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "done"},
                },
            )
        else:
            for _ in range(100):
                if not inbox.empty():
                    break
                await asyncio.sleep(0.01)
            assert "review complete: LGTM" in str(harness.posted_bodies[0]["content"])
        result = inbox.get_nowait()
        assert result["conversation_id"] == CHILD_SESSION_ID
        assert result["work_id"] == DISPATCH_ID
        assert result["status"] == "completed"
        turn = app.state.active_turns.get(CHILD_SESSION_ID)
        if turn is not None:
            await turn
        await client.post("/v1/sessions", json=payload)
        assert len(harness.posted_bodies) == (0 if previous_execution == "active" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", [None, "runner_disconnected", "runner_failed_to_start"])
async def test_recovered_pending_child_outlives_launch_timeout_and_delivers_original_result(
    _clean_subagent_registry: None, error_code: str | None
) -> None:
    """Recovery must await the original dispatch, including work on another live runner."""
    from unittest.mock import AsyncMock

    from omnigent.runner.tool_dispatch import _cleanup_drained_subagent_work, _drain_inbox

    child = _child_summary(
        runner_id="other-live-runner",
        current_task_status="failed" if error_code else "in_progress",
        last_task_error={"code": error_code, "message": "runner lost"},
    )
    server = _RecoveryServerClient([child])
    server.patch = AsyncMock(return_value=server._Resp({}))
    app = create_runner_app(server_client=server)  # type: ignore[arg-type]
    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)
    entry = subagent_work.get_subagent_work(CHILD_SESSION_ID)
    assert entry is not None and entry.work_id == DISPATCH_ID
    inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]

    assert (
        subagent_work.reap_stalled_subagent_launches(now=entry.created_at + 181, timeout_s=180)
        == []
    )
    assert inbox.empty()
    await _drain_inbox(inbox, server_client=server, conversation_id=PARENT_SESSION_ID)
    server.patch.assert_not_awaited()

    # No local child running edge: the server later records completion elsewhere.
    child.update(current_task_status="completed", last_task_error=None)
    reconciled = asyncio.Event()

    async def reconcile() -> None:
        await app.state.reconcile_pending_subagent_results()
        reconciled.set()

    sweep = asyncio.create_task(
        subagent_work.run_subagent_launch_reaper(interval_s=0.001, reconcile_pending=reconcile)
    )
    try:
        await asyncio.wait_for(reconciled.wait(), timeout=5)
    finally:
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep
    assert inbox.qsize() == 1
    payload = inbox.get_nowait()
    assert payload["work_id"] == DISPATCH_ID
    assert payload["conversation_id"] == CHILD_SESSION_ID
    assert payload["status"] == "completed"
    assert payload["output"] == "review complete: LGTM"
    await _cleanup_drained_subagent_work(payload, server_client=server)
    server.patch.assert_awaited_once_with(
        f"/v1/sessions/{CHILD_SESSION_ID}",
        json={"labels": {subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY: DISPATCH_ID}},
        timeout=30.0,
    )
    await app.state.reconcile_pending_subagent_results()
    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)
    assert inbox.empty()
    late = subagent_work.mark_subagent_work_terminal(
        CHILD_SESSION_ID, status="completed", output="review complete: LGTM"
    )
    assert late.delivered and not late.delivered_now
    assert inbox.empty()
    assert child["runner_id"] == "other-live-runner"


@pytest.mark.asyncio
@pytest.mark.parametrize("settle_reported_start", [False, True])
async def test_recovered_child_steered_after_restart_is_not_start_bounded(
    _clean_subagent_registry: None,
    settle_reported_start: bool,
) -> None:
    """A steer into a turn that survived the restart reports no new start, so it is not bounded."""
    server = _RecoveryServerClient([_child_summary(current_task_status="in_progress")])
    app = create_runner_app(server_client=server)  # type: ignore[arg-type]
    await app.state.recover_undrained_subagent_results(PARENT_SESSION_ID)
    entry = subagent_work.get_subagent_work(CHILD_SESSION_ID)
    assert entry is not None and entry.status == "waiting"
    if settle_reported_start:
        subagent_work.note_subagent_child_start_reported(
            CHILD_SESSION_ID, response_id="codex_previous"
        )
        subagent_work.note_subagent_child_turn_settled(
            CHILD_SESSION_ID, response_id="codex_previous"
        )

    # What a codex-native steer's clean delivery end does to the reused entry.
    subagent_work.mark_subagent_work_started(CHILD_SESSION_ID)
    accept_subagent_turn(
        CHILD_SESSION_ID,
        thread_id="thread_recovered",
        response_id="codex_recovered",
        now=entry.created_at,
    )

    assert (
        subagent_work.reap_stalled_subagent_launches(now=entry.created_at + 900, timeout_s=180)
        == []
    )
    assert entry.status == "running"
    assert subagent_work._session_inboxes_ref[PARENT_SESSION_ID].empty()


def _wake_candidate(
    child_session_id: str,
    *,
    wrapper_label: str | None,
    completed_at: float | None,
    status: str = "completed",
) -> subagent_work._SubagentWorkEntry:
    return subagent_work._SubagentWorkEntry(
        parent_session_id=PARENT_SESSION_ID,
        child_session_id=child_session_id,
        work_id=f"subagent_{child_session_id}",
        agent="reviewer",
        title="review",
        wrapper_label=wrapper_label,
        completed_at=completed_at,
        status=status,
    )


@pytest.mark.parametrize(
    ("wrapper", "status", "expects_wake"),
    [
        ("codex-native-ui-subagent", "completed", False),
        ("antigravity-native-ui-subagent", "completed", False),
        ("antigravity-native-ui-subagent", "failed", True),
        ("antigravity-native-ui-subagent", "cancelled", True),
    ],
)
def test_stranded_wake_rescue_follows_native_child_outcome(
    wrapper: str, status: str, expects_wake: bool
) -> None:
    """A native completion must not shadow an independent child's stranded wake."""
    independent = _wake_candidate(
        "conv_worker", wrapper_label="codex-native-ui", completed_at=100.0
    )
    native_child = _wake_candidate(
        "conv_native", wrapper_label=wrapper, status=status, completed_at=200.0
    )

    picked = subagent_work.latest_wake_eligible_subagent_work([independent, native_child])

    assert picked is (native_child if expects_wake else independent)


def test_stranded_wake_rescue_has_nothing_for_a_codex_only_parent() -> None:
    """A parent whose only entries are Codex-owned threads owes no inbox wake."""
    entries = [
        _wake_candidate(
            "conv_thread_a", wrapper_label="codex-native-ui-subagent", completed_at=100.0
        ),
        _wake_candidate(
            "conv_thread_b", wrapper_label="codex-native-ui-subagent", completed_at=200.0
        ),
    ]

    assert subagent_work.latest_wake_eligible_subagent_work(entries) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delivery_state",
    [
        "ready",
        "disabled_during_reload",
        "side_chat",
        "wake_expired",
        "wake_disabled",
        "wake_server_disabled",
    ],
)
async def test_child_question_queues_and_wakes_without_completing_child(
    _clean_subagent_registry: None,
    delivery_state: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import time
    import uuid

    from omnigent.runner.tool_dispatch import _drain_inbox

    posted = asyncio.Event()
    notices = []
    reload_spec = False
    resolving = asyncio.Event()
    release_resolver = asyncio.Event()
    delivery_ready = asyncio.Event()
    rate_limited = asyncio.Event()
    wake_attempts: list[dict[str, Any]] = []
    clock = [time.time()]
    if delivery_state in ("wake_expired", "wake_disabled", "wake_server_disabled"):
        monkeypatch.setattr(time, "time", lambda: clock[0])

    async def wake_transport(request: httpx.Request) -> httpx.Response:
        wake_attempts.append(json.loads(request.content))
        if len(wake_attempts) == 1:
            await delivery_ready.wait()
            if delivery_state == "wake_expired":
                clock[0] += 61
            elif delivery_state == "wake_disabled":
                response = await client.post(
                    f"/v1/sessions/{PARENT_SESSION_ID}/events",
                    json={**payload, "child_questions_to_parent": False},
                )
                assert response.status_code == 204
            rate_limited.set()
            return httpx.Response(429, headers={"Retry-After": "0.01"})
        if delivery_state == "wake_server_disabled" and "question_wake" in wake_attempts[-1]:
            from omnigent.runtime import child_questions_stamp

            assert child_questions_stamp() is True
            return httpx.Response(409, json={"error": {"question_wake_not_run": True}})
        notices.append(wake_attempts[-1])
        posted.set()
        return httpx.Response(200, json={"queued": True})

    class QuestionServer(_SnapshotServerClient):
        async def post(self, url: str, **kwargs: Any) -> Any:
            if url == f"/v1/sessions/{PARENT_SESSION_ID}/events":
                if delivery_state in ("wake_expired", "wake_disabled", "wake_server_disabled"):
                    async with httpx.AsyncClient(
                        transport=httpx.MockTransport(wake_transport),
                        base_url="http://example.com",
                    ) as peer:
                        return await peer.post(url, **kwargs)
                notices.append(kwargs["json"])
                posted.set()
            return await super().post(url, **kwargs)

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        if reload_spec:
            resolving.set()
            await release_resolver.wait()
        return AgentSpec(
            spec_version=1,
            name="parent",
            executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        )

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),
        spec_resolver=resolver,
        server_client=QuestionServer(
            _child_snapshot(sub_agent_name="worker", parent_session_id=PARENT_SESSION_ID),
            {"agent_id": "parent", "harness": "claude-sdk"},
        ),
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions", json={"session_id": PARENT_SESSION_ID, "agent_id": "parent"}
        )
        assert response.status_code == 201
        entry = subagent_work.register_subagent_work(
            parent_session_id=PARENT_SESSION_ID,
            child_session_id=CHILD_SESSION_ID,
            agent="worker",
            title="question",
        )
        subagent_work.mark_subagent_work_started(CHILD_SESSION_ID)
        payload = {
            "type": "child_question",
            "child_questions_to_parent": True,
            "generation": uuid.uuid4().hex,
            "conversation_id": CHILD_SESSION_ID,
            "elicitation_id": "question",
            "parent_deadline": time.time() + 60,
            "questions": [{"question": "Color?", "options": [{"label": "Blue"}]}],
        }
        for _ in range(2):
            response = await client.post(f"/v1/sessions/{PARENT_SESSION_ID}/events", json=payload)
            assert response.status_code == 200
            assert response.json() == {
                "child_question": payload["generation"],
                "parent_answerable_questions": True,
            }
        if delivery_state in ("wake_expired", "wake_disabled", "wake_server_disabled"):
            subagent_work.register_subagent_work(
                parent_session_id=PARENT_SESSION_ID,
                child_session_id="conv_other_child",
                agent="analyst",
                title="analysis",
            )
            completion = app.state.mark_subagent_terminal_and_wake(
                "conv_other_child", status="completed", output="Analysis complete"
            )
            assert completion.delivered_now and notices == []
        delivery_ready.set()
        if delivery_state in ("wake_expired", "wake_disabled", "wake_server_disabled"):
            await asyncio.wait_for(rate_limited.wait(), 5)
            wake_tasks = [
                task
                for task in asyncio.all_tasks()
                if getattr(task.get_coro(), "__qualname__", "").endswith(
                    "._post_subagent_wake_notice"
                )
            ]
            assert len(wake_tasks) == 1
            await asyncio.wait_for(asyncio.gather(*wake_tasks), 5)
            await asyncio.wait_for(posted.wait(), 5)
            assert len(wake_attempts) == (3 if delivery_state == "wake_server_disabled" else 2)
            assert wake_attempts[0]["data"]["stable_id"] != wake_attempts[-1]["data"]["stable_id"]
            assert wake_attempts[0]["question_wake"] == {
                "conversation_id": CHILD_SESSION_ID,
                "elicitation_id": "question",
                "generation": payload["generation"],
                "expires_at": payload["parent_deadline"],
            }
            notice = notices[0]["data"]["content"][0]["text"]
            assert "analysis" in notice and "asks a question" not in notice
        await asyncio.wait_for(posted.wait(), 3)
        assert len(notices) == 1
        inbox = subagent_work._session_inboxes_ref[PARENT_SESSION_ID]
        assert inbox.qsize() == 1
        if delivery_state in ("wake_expired", "wake_disabled", "wake_server_disabled"):
            drained = await _drain_inbox(inbox)
            assert "conv_other_child completed" in drained and "Blue" not in drained
            assert subagent_work.get_subagent_work(CHILD_SESSION_ID) is entry
            assert entry.status == "running" and not entry.delivered
            return
        if delivery_state == "side_chat":
            from omnigent.entities import Conversation
            from omnigent.harnesses.codex_native import app_server, bridge
            from omnigent.server import feature_flags
            from omnigent.server.routes._sessions.common import (
                _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
            )
            from omnigent.server.routes._sessions.orchestration import (
                _forward_codex_side_chat_turn,
            )
            from omnigent.server.schemas import SessionEventInput
            from tests.runner.test_app_sessions_native_events_lifecycle import (
                _RecordingCodexAppServerClient,
            )

            side_parent_id = "conv_side_parent"
            monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridge")
            bridge.write_bridge_state(
                bridge.bridge_dir_for_bridge_id(side_parent_id),
                bridge.CodexNativeBridgeState(
                    session_id=side_parent_id,
                    socket_path="ws://example.com/app-server",
                    thread_id="thread_parent",
                    codex_home=str(tmp_path / "codex-home"),
                ),
            )
            peer = _RecordingCodexAppServerClient("ws://example.com/app-server", "runner")
            monkeypatch.setattr(app_server, "client_for_transport", lambda *args, **kwargs: peer)
            monkeypatch.setattr(feature_flags, "_serving_feature_flags", None)
            side_child = Conversation(
                id="conv_side_child",
                created_at=0,
                updated_at=0,
                root_conversation_id=side_parent_id,
                parent_conversation_id=side_parent_id,
                labels={_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: "thread_side"},
            )
            side_turn = SessionEventInput(
                type="message", data={"content": [{"type": "input_text", "text": "Follow up"}]}
            )

            async def standalone_runner(request: httpx.Request) -> httpx.Response:
                # The runner process receives only the wire stamp, not the server provider.
                feature_flags.serve_feature_flags(None)
                return await client.post(request.url.path, json=json.loads(request.content))

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(standalone_runner), base_url="http://example.com"
            ) as server_to_runner:
                for legacy in (False, True, False):
                    if legacy:
                        response = await client.post(
                            f"/v1/sessions/{side_parent_id}/events",
                            json={
                                "type": "message",
                                "content": side_turn.data["content"],
                                "codex_side_thread_id": "thread_side",
                            },
                        )
                        assert response.status_code == 202, response.text
                        assert await _drain_inbox(inbox) == "Inbox is empty — no completed tasks."
                        assert inbox.qsize() == 1
                    else:
                        feature_flags.serve_feature_flags(
                            lambda: feature_flags.FeatureFlags(
                                enabled_features=frozenset(
                                    {feature_flags.Feature.CHILD_QUESTIONS_TO_PARENT}
                                )
                            )
                        )
                        await _forward_codex_side_chat_turn(
                            side_child, side_turn, server_to_runner
                        )
                        from omnigent.runner.tool_dispatch import _ungranted_tool_reason

                        assert (
                            _ungranted_tool_reason(
                                "sys_session_answer_question", await resolver("parent")
                            )
                            is None
                        )
                assert [method for method, _ in peer.requests] == ["turn/start"] * 3
        assert "Blue" in await _drain_inbox(inbox)
        assert subagent_work.get_subagent_work(CHILD_SESSION_ID) is entry
        assert entry.status == "running" and not entry.delivered
        try:
            if delivery_state == "disabled_during_reload":
                reload_spec = True
                response = await client.post(
                    f"/v1/sessions/{PARENT_SESSION_ID}/events",
                    json={
                        "type": "message",
                        "agent_id": "parent",
                        "agent_revision": uuid.uuid4().hex,
                        "harness_override": "claude-sdk",
                        "content": [{"type": "text", "text": "Continue"}],
                    },
                )
                assert response.status_code == 202
                await asyncio.wait_for(resolving.wait(), 3)
            payload["generation"] = uuid.uuid4().hex
            async with asyncio.timeout(3):
                response = await client.post(
                    f"/v1/sessions/{PARENT_SESSION_ID}/events",
                    json={**payload, "child_questions_to_parent": False},
                )
                assert response.status_code == 204
                response = await client.post(
                    f"/v1/sessions/{PARENT_SESSION_ID}/events",
                    json={
                        key: value
                        for key, value in payload.items()
                        if key != "child_questions_to_parent"
                    },
                )
                assert response.status_code == 204
            assert inbox.empty() and len(notices) == 1
        finally:
            release_resolver.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(("fenced", "expected_status"), [(True, "idle"), (False, "waiting")])
async def test_interrupted_parent_does_not_wait_on_its_sub_agents(
    _clean_subagent_registry: None,
    monkeypatch: pytest.MonkeyPatch,
    fenced: bool,
    expected_status: str,
) -> None:
    """After a fenced interrupt, the parent's turns end idle while a sub-agent still runs."""
    monkeypatch.setattr(runner_app, "_server_version", "0.21.0")
    subagent_work.register_subagent_work(
        parent_session_id=PARENT_SESSION_ID,
        child_session_id=CHILD_SESSION_ID,
        agent="reviewer",
        title="review",
    )
    harness_client = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.output_text.delta", "delta": "Stopped."}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return AgentSpec(
            spec_version=1,
            name="orchestrator",
            executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        )

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json={"session_id": PARENT_SESSION_ID, "agent_id": "ag_orchestrator"},
        )
        assert response.status_code == 201, response.text
        interrupt: dict[str, Any] = {"type": "interrupt"}
        if fenced:
            interrupt["fence_subagent_wakes"] = True
        response = await client.post(f"/v1/sessions/{PARENT_SESSION_ID}/events", json=interrupt)
        assert response.status_code < 400, response.text
        queue = runner_app._session_event_queues_ref.get(PARENT_SESSION_ID)
        _drain_session_event_queue(queue)
        response = await client.post(
            f"/v1/sessions/{PARENT_SESSION_ID}/events",
            json={
                "type": "message",
                "agent_id": "ag_orchestrator",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Stop."}]},
            },
        )
        assert response.status_code in (200, 202), response.text
        statuses: list[str] = []
        for _ in range(200):
            statuses += [
                event["status"]
                for event in _drain_session_event_queue(queue)
                if event.get("type") == "session.status"
            ]
            if statuses and statuses[-1] != "running":
                break
            await asyncio.sleep(0.01)

    assert statuses[-1] == expected_status, statuses


_OWN_CHILD_ID = "1a9cf84a190d53d5e9b6ec4e9c534f31"
_OTHER_SESSION_ID = "e3099fa95ced5bb8786b79a131429c78"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "executor_name", "output", "lifts"),
    [
        ("sys_session_send", {}, "_execute_subagent_tool", '{"session_id": "conv_child"}', True),
        (
            "sys_session_message",
            {"session_id": _OWN_CHILD_ID},
            "_execute_session_message",
            '{"queued": true}',
            True,
        ),
        ("sys_session_create", {}, "_execute_session_create", '{"session_id": "c"}', True),
        (
            "sys_session_send",
            {},
            "_execute_subagent_tool",
            "Error: unknown agent 'reviewer'",
            False,
        ),
        (
            "sys_session_message",
            {"session_id": _OWN_CHILD_ID},
            "_execute_session_message",
            '{"error": "refused"}',
            False,
        ),
        (
            "sys_session_message",
            {"session_id": "lead"},
            "_execute_session_message",
            '{"queued": true}',
            False,
        ),
        (
            "sys_session_message",
            {"session_id": _OTHER_SESSION_ID},
            "_execute_session_message",
            '{"queued": true}',
            False,
        ),
        (
            "sys_session_create",
            {"placement": "same_host"},
            "_execute_session_create",
            '{"conversation_id": "c"}',
            False,
        ),
        ("sys_session_list", {}, "_execute_session_query_tool", '{"data": []}', False),
    ],
)
async def test_only_new_sub_agent_work_lifts_the_wake_fence(
    _clean_subagent_registry: None,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, str],
    executor_name: str,
    output: str,
    lifts: bool,
) -> None:
    """Successfully giving the parent's own sub-agent work lifts its fence; other calls keep it."""
    from omnigent.runner import tool_dispatch

    monkeypatch.setattr(tool_dispatch, executor_name, AsyncMock(return_value=output))
    monkeypatch.setitem(
        subagent_work._child_session_parents,
        _OWN_CHILD_ID,
        subagent_work._ChildParentMeta(
            parent_id=PARENT_SESSION_ID, title="reviewer:a", tool="reviewer", session_name="a"
        ),
    )
    subagent_work.fence_subagent_wakes(PARENT_SESSION_ID)

    await tool_dispatch.execute_tool(
        tool_name=tool_name, arguments=json.dumps(arguments), conversation_id=PARENT_SESSION_ID
    )

    assert subagent_work.subagent_wakes_fenced(PARENT_SESSION_ID) is not lifts


@pytest.mark.asyncio
async def test_send_overtaken_by_an_interrupt_keeps_the_wake_fence(
    _clean_subagent_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A send that started before the interrupt fenced the parent does not lift that fence."""
    from omnigent.runner import tool_dispatch

    async def send_interrupted_midway(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        subagent_work.fence_subagent_wakes(PARENT_SESSION_ID)
        return '{"session_id": "conv_child"}'

    monkeypatch.setattr(tool_dispatch, "_execute_subagent_tool", send_interrupted_midway)

    await tool_dispatch.execute_tool(
        tool_name="sys_session_send", arguments="{}", conversation_id=PARENT_SESSION_ID
    )

    assert subagent_work.subagent_wakes_fenced(PARENT_SESSION_ID)


def test_withdrawing_one_interrupts_fence_keeps_the_others(
    _clean_subagent_registry: None,
) -> None:
    """A failed interrupt withdraws only its own fence, even when withdrawn twice."""
    withdraw_first = subagent_work.fence_subagent_wakes(PARENT_SESSION_ID)
    withdraw_second = subagent_work.fence_subagent_wakes(PARENT_SESSION_ID)

    withdraw_first()
    withdraw_first()
    assert subagent_work.subagent_wakes_fenced(PARENT_SESSION_ID)
    withdraw_second()
    assert not subagent_work.subagent_wakes_fenced(PARENT_SESSION_ID)


def test_held_wake_runs_once_no_fence_remains(_clean_subagent_registry: None) -> None:
    """A wake the fence held back runs when the last fence goes, unless it predates the send."""
    woken: list[str] = []
    withdraw_first = subagent_work.fence_subagent_wakes(PARENT_SESSION_ID)
    withdraw_second = subagent_work.fence_subagent_wakes(PARENT_SESSION_ID)
    subagent_work.hold_fenced_subagent_wake(PARENT_SESSION_ID, lambda: woken.append("held"))
    withdraw_first()
    assert woken == []
    withdraw_second()
    assert woken == ["held"]

    subagent_work.fence_subagent_wakes(PARENT_SESSION_ID)
    subagent_work.hold_fenced_subagent_wake(PARENT_SESSION_ID, lambda: woken.append("earlier"))
    dispatched_at = subagent_work.next_subagent_wake_order()
    subagent_work.lift_subagent_wake_fence(PARENT_SESSION_ID, dispatched_at=dispatched_at)
    assert woken == ["held"]
    assert PARENT_SESSION_ID not in subagent_work._fenced_subagent_wakes


@pytest.mark.asyncio
async def test_interrupt_that_raises_withdraws_its_wake_fence(
    _clean_subagent_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt that fails with an exception leaves the parent's wakes on."""
    from omnigent.runner.native.interrupt import NativeInterruptRunner

    monkeypatch.setattr(
        NativeInterruptRunner, "interrupt", AsyncMock(side_effect=RuntimeError("stop failed"))
    )
    child_body = _child_snapshot(sub_agent_name="reviewer", parent_session_id=PARENT_SESSION_ID)
    child_body["labels"] = {}
    app = _wake_test_app("claude-sdk", _WakeClient(child_body, origin="dispatch"))
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json={"session_id": PARENT_SESSION_ID, "agent_id": "ag_orchestrator"},
        )
        assert response.status_code == 201, response.text
        with pytest.raises(RuntimeError, match="stop failed"):
            await client.post(
                f"/v1/sessions/{PARENT_SESSION_ID}/events",
                json={"type": "interrupt", "fence_subagent_wakes": True},
            )

    assert not subagent_work.subagent_wakes_fenced(PARENT_SESSION_ID)
