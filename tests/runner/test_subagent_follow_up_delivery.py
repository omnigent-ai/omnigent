"""A turn started directly in a sub-agent session must report back to its parent.

A dispatched sub-agent can end its turn with a question. When a person answers
it by sending a message in the sub-agent's own session, that turn has no parent
dispatch. The runner tracks it as a follow-up so its result reaches the parent's
inbox and wakes the parent through the same path as a dispatched result, once.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, subagent_work
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.runner.tool_dispatch import _drain_inbox
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient, _sse
from tests.runner.helpers import NullServerClient
from tests.runner.test_app_sessions_native_workflow_messages import _HandshakeHarnessClient

PARENT_ID = "conv_follow_up_parent"
CHILD_ID = "conv_follow_up_child"
QUESTION = "Which database should the migration target?"


@pytest.fixture(autouse=True)
def _clean_subagent_registry() -> Iterator[None]:
    """Isolate the process-wide sub-agent registry and inbox maps per test."""
    maps: list[Any] = [
        subagent_work._subagent_work_by_child,
        subagent_work._subagent_work_by_parent,
        subagent_work._session_inboxes_ref,
        subagent_work._drained_delivered_subagent_children,
        subagent_work._provisional_cancelled_subagent_work,
        subagent_work._child_session_parents,
        subagent_work._children_reporting_start,
        subagent_work._children_accepted_turns,
        subagent_work._pending_child_acceptances,
        subagent_work._in_flight_send_locks,
        subagent_work._dispatch_label_write_tails,
        subagent_work._dispatches_being_recorded,
    ]
    saved = [dict(m) if isinstance(m, dict) else set(m) for m in maps]
    for registry in maps:
        registry.clear()
    try:
        yield
    finally:
        for registry, original in zip(maps, saved, strict=True):
            registry.clear()
            registry.update(original)


class _FollowUpServerClient(NullServerClient):
    """Serve the child/parent snapshots and record wakes and label writes."""

    def __init__(
        self, *, parent_state: str = "live", child_labels: dict[str, str] | None = None
    ) -> None:
        """
        :param parent_state: ``"live"``, ``"archived"`` or ``"deleted"``.
        :param child_labels: The child session's labels.
        """
        self.parent_state = parent_state
        self.child_labels = child_labels or {}
        self.wake_posts: list[dict[str, Any]] = []
        self.label_patches: list[dict[str, Any]] = []
        # When set, the next dispatch-id write waits on this before it commits.
        self.stall_next_stamp: asyncio.Event | None = None
        self.stamp_stalled = asyncio.Event()
        # The child's newest persisted assistant text, read by restart recovery.
        self.child_latest_answer: str | None = None
        # When set, messages posted to the child are refused.
        self.refuse_child_posts = False

    async def get(self, url: str, **kwargs: Any) -> Any:
        """Return the child or parent session snapshot."""
        del kwargs
        if url.rstrip("/").endswith(f"/v1/sessions/{CHILD_ID}"):
            return httpx.Response(
                200,
                json={
                    "id": CHILD_ID,
                    "agent_id": "ag_worker",
                    "agent_name": "worker",
                    "sub_agent_name": "researcher",
                    "parent_session_id": PARENT_ID,
                    "title": "researcher:migration",
                    "labels": self.child_labels,
                    "created_at": 0,
                },
            )
        if url.endswith(f"/v1/sessions/{CHILD_ID}/items") and self.child_latest_answer:
            answer = {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": self.child_latest_answer}],
            }
            return httpx.Response(200, json={"data": [answer], "has_more": False})
        if url.endswith(f"/v1/sessions/{PARENT_ID}/child_sessions"):
            child = {
                "id": CHILD_ID,
                "current_task_status": "completed",
                "labels": dict(self.child_labels),
                "tool": "researcher",
                "session_name": "migration",
            }
            return httpx.Response(200, json={"data": [child], "has_more": False})
        if url.rstrip("/").endswith(f"/v1/sessions/{PARENT_ID}"):
            if self.parent_state == "deleted":
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(
                200,
                json={
                    "id": PARENT_ID,
                    "agent_id": "ag_orchestrator",
                    "archived": self.parent_state == "archived",
                    "created_at": 0,
                },
            )
        return httpx.Response(200, json={"data": [], "has_more": False})

    async def post(self, url: str, **kwargs: Any) -> Any:
        """Allow inbox policy reads and record parent wakes."""
        if url.endswith("/policies/evaluate"):
            return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})
        if url == f"/v1/sessions/{PARENT_ID}/events":
            self.wake_posts.append(kwargs["json"])
        if url == f"/v1/sessions/{CHILD_ID}/events" and self.refuse_child_posts:
            return httpx.Response(409, json={"detail": "busy"})
        return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    async def patch(self, url: str, **kwargs: Any) -> Any:
        """Commit runner-owned label writes to the child, in the order they land."""
        labels = kwargs["json"]["labels"]
        gate = self.stall_next_stamp
        if gate is not None and subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY in labels:
            self.stall_next_stamp = None
            self.stamp_stalled.set()
            await gate.wait()
        self.label_patches.append({"url": url, **kwargs["json"]})
        if url.rstrip("/").endswith(f"/v1/sessions/{CHILD_ID}"):
            self.child_labels.update(labels)
        return httpx.Response(200, json={})


def _child_turn_frames(text: str) -> list[str]:
    """Scripted claude-sdk harness stream for one child turn answering ``text``."""
    return [
        _sse({"type": "response.created", "response": {"id": "resp_child"}}),
        _sse({"type": "response.output_text.delta", "delta": text}),
        _sse({"type": "response.completed", "response": {"id": "resp_child"}}),
    ]


def _build_app(
    server: _FollowUpServerClient,
    harness_name: str,
    frames: list[str],
    harness: _ScriptedHarnessClient | None = None,
) -> tuple[Any, _ScriptedHarnessClient]:
    harness = harness or _ScriptedHarnessClient(frames)

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        executor = ExecutorSpec(type="omnigent", config={"harness": harness_name})
        # The child session names this sub-agent, so the parent spec declares it.
        researcher = AgentSpec(spec_version=1, name="researcher", executor=executor)
        return AgentSpec(spec_version=1, name="worker", executor=executor, sub_agents=[researcher])

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=server,  # type: ignore[arg-type]
    )
    return app, harness


def _seed_returned_dispatch(*, drained: bool) -> asyncio.Queue[dict[str, Any]]:
    """Deliver the child's original dispatch (its question) to the parent inbox."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[PARENT_ID] = inbox
    subagent_work.register_child_session(
        CHILD_ID,
        parent_session_id=PARENT_ID,
        title="researcher:migration",
        tool="researcher",
        session_name="migration",
    )
    subagent_work.register_subagent_work(
        parent_session_id=PARENT_ID,
        child_session_id=CHILD_ID,
        agent="researcher",
        title="migration",
        work_id="subagent_original",
    )
    ack = subagent_work.mark_subagent_work_terminal(CHILD_ID, status="completed", output=QUESTION)
    assert ack.delivered_now
    if drained:
        subagent_work.unregister_subagent_work(
            CHILD_ID, work_id="subagent_original", remember_drained_delivery=True
        )
        inbox.get_nowait()
    return inbox


async def _send_user_message(client: httpx.AsyncClient, text: str) -> None:
    response = await client.post(
        f"/v1/sessions/{CHILD_ID}/events",
        json={
            "type": "message",
            "agent_id": "ag_worker",
            "content": [{"type": "input_text", "text": text}],
        },
    )
    assert response.status_code == 202, response.text


async def _finish_turn(app: Any, harness_name: str, output: str) -> None:
    """Wait for the child's turn; a native child reports its end through its forwarder."""
    await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)
    if harness_name != "cursor-native":
        return
    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{CHILD_ID}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "output": output, "turn_outcome": "completed"},
            },
        )
        assert response.status_code == 204, response.text


def _inbox_items(inbox: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    items = [inbox.get_nowait() for _ in range(inbox.qsize())]
    for item in items:
        inbox.put_nowait(item)
    return items


@pytest.mark.asyncio
@pytest.mark.parametrize("harness_name", ["claude-sdk", "cursor-native"])
@pytest.mark.parametrize("drained", [True, False], ids=["drained", "undrained"])
async def test_user_turn_in_child_reaches_parent_once_as_follow_up(
    monkeypatch: pytest.MonkeyPatch, harness_name: str, drained: bool
) -> None:
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    monkeypatch.setattr(runner_app, "_resolve_native_spawn_env", AsyncMock(return_value={}))
    answer = "Migrated the schema to Postgres."
    server = _FollowUpServerClient()
    app, harness = _build_app(server, harness_name, _child_turn_frames(answer))
    inbox = _seed_returned_dispatch(drained=drained)
    prior = len(_inbox_items(inbox))

    async with _runner_client(app) as client:
        await _send_user_message(client, "Use Postgres.")
    await _finish_turn(app, harness_name, answer)
    await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)

    follow_ups = _inbox_items(inbox)[prior:]
    assert len(follow_ups) == 1
    [item] = follow_ups
    assert item["follow_up"] is True
    assert item["status"] == "completed"
    assert item["conversation_id"] == CHILD_ID
    assert item["work_id"] != "subagent_original"
    assert item["output"] == answer
    if harness_name == "claude-sdk":
        assert "Use Postgres." in str(harness.posted_bodies[-1])
    assert {
        "url": f"/v1/sessions/{CHILD_ID}",
        "labels": {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: item["work_id"]},
    } in server.label_patches
    wake_text = server.wake_posts[0]["data"]["content"][0]["text"]
    assert "follow-up turn started in its own session" in wake_text
    assert "waiting in inbox" in wake_text

    # A repeated terminal report for the same turn is not delivered again.
    app.state.mark_subagent_terminal_and_wake(CHILD_ID, status="completed", output=answer)
    await asyncio.sleep(0)
    assert len(_inbox_items(inbox)) == prior + 1
    assert len(server.wake_posts) == 1

    drained_text = await _drain_inbox(inbox, server_client=server, conversation_id=PARENT_ID)  # type: ignore[arg-type]
    assert "researcher:migration (follow-up turn started in its own session)" in drained_text
    assert subagent_work.get_subagent_work(CHILD_ID) is None


@pytest.mark.asyncio
async def test_each_later_user_turn_is_its_own_follow_up() -> None:
    server = _FollowUpServerClient()
    app, _harness = _build_app(server, "claude-sdk", _child_turn_frames("done"))
    inbox = _seed_returned_dispatch(drained=True)

    async with _runner_client(app) as client:
        for count in (1, 2):
            await _send_user_message(client, f"follow-up {count}")
            await poll_until_async(lambda c=count: inbox.qsize() == c, timeout_s=5)
            await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)

    items = _inbox_items(inbox)
    assert [item["follow_up"] for item in items] == [True, True]
    assert items[0]["work_id"] != items[1]["work_id"]
    # The second result joins the parent's still-pending wake rather than adding one.
    assert len(server.wake_posts) == 1


@pytest.mark.asyncio
async def test_message_during_open_dispatch_is_carried_by_that_dispatch() -> None:
    server = _FollowUpServerClient()
    app, _harness = _build_app(server, "claude-sdk", _child_turn_frames("dispatch answer"))
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[PARENT_ID] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=PARENT_ID,
        child_session_id=CHILD_ID,
        agent="researcher",
        title="migration",
        work_id="subagent_open",
    )
    entry.status = "running"

    async with _runner_client(app) as client:
        await _send_user_message(client, "the dispatched task")
    await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)

    [item] = _inbox_items(inbox)
    assert item["work_id"] == "subagent_open"
    assert "follow_up" not in item
    assert server.label_patches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_state", ["archived", "deleted"])
async def test_gone_parent_is_not_handed_a_follow_up(parent_state: str) -> None:
    server = _FollowUpServerClient(parent_state=parent_state)
    app, harness = _build_app(server, "claude-sdk", _child_turn_frames("done"))
    inbox = _seed_returned_dispatch(drained=True)

    async with _runner_client(app) as client:
        await _send_user_message(client, "Use Postgres.")
    await poll_until_async(lambda: bool(harness.posted_bodies), timeout_s=5)
    await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)

    assert inbox.empty()
    assert server.wake_posts == []
    assert server.label_patches == []
    assert subagent_work.get_subagent_work(CHILD_ID) is None


@pytest.mark.asyncio
async def test_message_buffered_into_untracked_sdk_turn_starts_follow_up() -> None:
    """A person's queued message is the follow-up of the turn that takes it, not the one before."""
    server = _FollowUpServerClient()
    app, harness = _build_app(server, "claude-sdk", _child_turn_frames("done"))
    inbox = _seed_returned_dispatch(drained=True)
    untracked_turn = asyncio.get_running_loop().create_future()
    app.state.active_turns[CHILD_ID] = untracked_turn
    try:
        async with _runner_client(app) as client:
            response = await client.post(
                f"/v1/sessions/{CHILD_ID}/events",
                json={
                    "type": "message",
                    "agent_id": "ag_worker",
                    "content": [{"type": "input_text", "text": "Use Postgres."}],
                },
            )
        assert response.status_code == 202, response.text
        assert response.json()["status"] == "buffered"
        assert subagent_work.get_subagent_work(CHILD_ID) is None

        # The preceding framework turn fails; its error is not the person's follow-up.
        app.state.on_proxy_stream_end(
            CHILD_ID, error={"code": "harness_error", "message": "preceding turn crashed"}
        )
        await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)
        await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)
    finally:
        app.state.active_turns.pop(CHILD_ID, None)
        untracked_turn.cancel()

    assert "Use Postgres." in str(harness.posted_bodies[-1])
    [item] = _inbox_items(inbox)
    assert item["follow_up"] is True
    assert item["status"] == "completed"
    assert item["output"] == "done"
    await poll_until_async(lambda: bool(server.label_patches), timeout_s=5)
    assert server.child_labels[subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY] == item["work_id"]


@pytest.mark.asyncio
async def test_message_steered_into_untracked_sdk_turn_starts_follow_up_when_consumed() -> None:
    """A person's message the running turn takes mid-turn makes that turn the follow-up."""
    consumed_gate, completion_gate = asyncio.Event(), asyncio.Event()
    server = _FollowUpServerClient()
    harness = _HandshakeHarnessClient(consumed_gate, completion_gate)
    app, _harness = _build_app(server, "claude-sdk", [], harness=harness)
    inbox = _seed_returned_dispatch(drained=True)
    wake = subagent_work._format_subagent_wake_notice(
        agent="helper", title="lookup", status="completed", pending=None
    )

    try:
        async with _runner_client(app) as client:
            await _send_user_message(client, wake)
            await poll_until_async(lambda: CHILD_ID in app.state.live_response_id, timeout_s=5)
            await _send_user_message(client, "Use Postgres.")
            assert len(harness.patched_events) == 1
            assert subagent_work.get_subagent_work(CHILD_ID) is None

            consumed_gate.set()
            await poll_until_async(
                lambda: not app.state.session_message_buffers.get(CHILD_ID), timeout_s=5
            )
            entry = subagent_work.get_subagent_work(CHILD_ID)
            assert entry is not None and entry.follow_up and entry.status == "running"
            completion_gate.set()
            await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)
            await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)
    finally:
        consumed_gate.set()
        completion_gate.set()

    # The steered message ran in the framework turn; no second turn was started for it.
    assert len(harness.posted_bodies) == 1
    [item] = _inbox_items(inbox)
    assert item["follow_up"] is True
    assert item["work_id"] == entry.work_id
    assert item["status"] == "completed"


@pytest.mark.asyncio
async def test_stalled_older_stamp_cannot_hide_a_later_follow_up_from_recovery() -> None:
    """Every dispatch-id stamp commits in order, so recovery still finds the newest result."""
    from omnigent.runner.tool_dispatch import _send_to_existing_session

    stamp_key = subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY
    server = _FollowUpServerClient()
    release_first_stamp = asyncio.Event()
    server.stall_next_stamp = release_first_stamp
    app, harness = _build_app(server, "claude-sdk", _child_turn_frames("done"))
    inbox = _seed_returned_dispatch(drained=True)

    follow_up_ids: list[str] = []
    async with _runner_client(app) as client:
        for text in ("follow-up A", "follow-up B"):
            await _send_user_message(client, text)
            await poll_until_async(lambda: inbox.qsize() == 1, timeout_s=5)
            await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)
            await asyncio.wait_for(server.stamp_stalled.wait(), timeout=5)
            follow_up_ids.append(_inbox_items(inbox)[0]["work_id"])
            # The parent reads each follow-up while A's stamp is still stalled.
            await _drain_inbox(inbox, server_client=server, conversation_id=PARENT_ID)  # type: ignore[arg-type]

        # The parent's own later send queues its stamp behind the stalled one.
        send = asyncio.create_task(
            _send_to_existing_session(
                CHILD_ID, "do D", server_client=server, conversation_id=PARENT_ID
            )
        )
        await poll_until_async(
            lambda: CHILD_ID in subagent_work._dispatches_being_recorded, timeout_s=5
        )
        assert not send.done()
        # A person's message meanwhile belongs to D, not to a new follow-up.
        assert not subagent_work.subagent_follow_up_can_start(CHILD_ID)
        release_first_stamp.set()
        handle = json.loads(await asyncio.wait_for(send, timeout=5))
        assert handle["status"] == "launching"
        dispatch = subagent_work.get_subagent_work(CHILD_ID)
        assert dispatch is not None and not dispatch.follow_up
        # D's turn runs and finishes, but the parent has not read it before the restart.
        harness._sse_frames = _child_turn_frames("D result")
        await _send_user_message(client, "do D")
        await poll_until_async(lambda: inbox.qsize() == 1, timeout_s=5)

    # Every stamp lands in the order its dispatch started.
    stamps = [
        patch["labels"][stamp_key]
        for patch in server.label_patches
        if stamp_key in patch["labels"]
    ]
    assert stamps == [*follow_up_ids, dispatch.work_id]
    assert server.child_labels[stamp_key] == dispatch.work_id
    server.child_latest_answer = "D result"
    for registry in (
        subagent_work._subagent_work_by_child,
        subagent_work._subagent_work_by_parent,
        subagent_work._drained_delivered_subagent_children,
    ):
        registry.clear()
    recovered: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[PARENT_ID] = recovered
    woken: list[str] = []
    await subagent_work._recover_subagent_results_from_server(
        server_client=server,  # type: ignore[arg-type]
        parent_id=PARENT_ID,
        schedule_wake=lambda entry: woken.append(entry.work_id),
    )
    [item] = _inbox_items(recovered)
    assert item["work_id"] == dispatch.work_id
    assert item["output"] == "D result"
    assert woken == [dispatch.work_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "rejected"])
async def test_streaming_input_starts_follow_up_only_once_accepted(accepted: bool) -> None:
    server = _FollowUpServerClient()
    app, harness = _build_app(server, "claude-sdk", _child_turn_frames("done"))
    inbox = _seed_returned_dispatch(drained=True)
    body: dict[str, Any] = {
        "type": "message",
        "agent_id": "ag_worker",
        "content": [{"type": "input_text", "text": "Use Postgres."}],
    }
    if not accepted:
        body["spawn_env"] = "not-an-object"

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{CHILD_ID}/events", params={"stream": "true"}, json=body
        )

    if accepted:
        assert response.status_code == 200, response.text
        await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)
        [item] = _inbox_items(inbox)
        assert item["follow_up"] is True
        assert item["output"] == "done"
        return
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_input"
    for _ in range(5):
        await asyncio.sleep(0)
    assert harness.posted_bodies == []
    assert subagent_work.get_subagent_work(CHILD_ID) is None
    assert inbox.empty()
    assert server.wake_posts == []
    assert server.label_patches == []


class _RefusingHarnessClient(_ScriptedHarnessClient):
    """A harness that refuses every turn it is sent."""

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        super().stream(method, url, json=json, timeout=timeout)

        class _RefusedStream:
            status_code = 409

            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _RefusedStream()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False], ids=["streaming", "background"])
async def test_harness_refused_input_leaves_no_follow_up(streaming: bool) -> None:
    """A message the harness refuses neither reports upward nor survives a restart."""
    stamp_key = subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY
    receipt_key = subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY
    server = _FollowUpServerClient()
    harness = _RefusingHarnessClient([])
    app, _harness = _build_app(server, "claude-sdk", [], harness=harness)
    inbox = _seed_returned_dispatch(drained=True)

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{CHILD_ID}/events",
            params={"stream": "true"} if streaming else None,
            json={
                "type": "message",
                "agent_id": "ag_worker",
                "content": [{"type": "input_text", "text": "Use Postgres."}],
            },
        )
        assert response.status_code == (200 if streaming else 202), response.text
        await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)
    await poll_until_async(lambda: receipt_key in server.child_labels, timeout_s=5)

    assert len(harness.posted_bodies) == 1
    assert subagent_work.get_subagent_work(CHILD_ID) is None
    assert inbox.empty()
    assert server.wake_posts == []
    # The stamped id carries its receipt, so restart recovery has nothing to report.
    assert server.child_labels[receipt_key] == server.child_labels[stamp_key]
    assert subagent_work.undelivered_subagent_dispatch_id(server.child_labels) is None
    assert subagent_work.subagent_follow_up_can_start(CHILD_ID)


@pytest.mark.asyncio
async def test_follow_ups_wake_a_parent_not_initialized_since_restart() -> None:
    """Each follow-up reaches a parent this runner has no inbox for, without parent activity."""
    server = _FollowUpServerClient(
        child_labels={
            subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: "subagent_original",
            subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY: "subagent_original",
        }
    )
    app, _harness = _build_app(server, "claude-sdk", _child_turn_frames("done"))
    assert PARENT_ID not in subagent_work._session_inboxes_ref

    async with _runner_client(app) as client:
        # A person opens only the child, so the restarted runner initializes only it.
        init = await client.post(
            "/v1/sessions",
            json=build_runner_session_init_payload(
                _restarted_child_session(), server_version="test"
            ),
        )
        assert init.status_code == 201, init.text
        assert PARENT_ID not in subagent_work._session_inboxes_ref
        for count in (1, 2):
            await _send_user_message(client, f"follow-up {count}")
            await poll_until_async(
                lambda c=count: (
                    (inbox := subagent_work._session_inboxes_ref.get(PARENT_ID)) is not None
                    and inbox.qsize() == c
                ),
                timeout_s=5,
            )
            await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)

    items = _inbox_items(subagent_work._session_inboxes_ref[PARENT_ID])
    assert [item["follow_up"] for item in items] == [True, True]
    assert items[0]["work_id"] != items[1]["work_id"]
    await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)
    wake_text = server.wake_posts[0]["data"]["content"][0]["text"]
    assert "follow-up turn started in its own session" in wake_text


@pytest.mark.asyncio
async def test_runtime_stamped_question_answer_reaches_parent_as_follow_up() -> None:
    """A person's question-card answer, relayed by the runner, is reported upward."""
    from omnigent.entities.conversation import RUNTIME_MESSAGE_ORIGIN
    from omnigent.runner import pending_approvals
    from omnigent.runner.journal_tools import _answer_notice

    notice = _answer_notice(
        "plan",
        [{"question": "Which database?", "recommended": None}],
        pending_approvals.Verdict(approved=True, content={"Which database?": "Postgres"}),
    )
    server = _FollowUpServerClient()
    app, harness = _build_app(server, "claude-sdk", _child_turn_frames("Migrated."))
    inbox = _seed_returned_dispatch(drained=True)

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{CHILD_ID}/events",
            json={
                "type": "message",
                "agent_id": "ag_worker",
                "origin": RUNTIME_MESSAGE_ORIGIN,
                "content": [{"type": "input_text", "text": notice}],
            },
        )
        assert response.status_code == 202, response.text
    await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)

    assert "the user answered your question" in str(harness.posted_bodies[-1])
    [item] = _inbox_items(inbox)
    assert item["follow_up"] is True
    assert item["output"] == "Migrated."


def _peer_session_message(text: str) -> dict[str, Any]:
    """The runner body the server forwards for another session's ``sys_session_message``."""
    from omnigent.server.session_orchestration import orchestration_message

    event = orchestration_message("9" * 32, text)
    return {"type": event.type, "agent_id": "ag_worker", **event.data}


def _legacy_peer_session_message(text: str) -> dict[str, Any]:
    """The same forward from an older server, which sends no ``origin``."""
    body = _peer_session_message(text)
    body.pop("origin", None)
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["sub_agent_wake", "peer_session_message", "legacy_peer_session_message"]
)
async def test_framework_turn_in_child_does_not_report_to_parent(source: str) -> None:
    """A child woken by its own sub-agent or messaged by another agent does not wake its parent."""
    if source == "sub_agent_wake":
        notice = subagent_work._format_subagent_wake_notice(
            agent="helper", title="lookup", status="completed", pending=None
        )
        body = {
            "type": "message",
            "agent_id": "ag_worker",
            "content": [{"type": "input_text", "text": notice}],
        }
        sent = "finished (completed)"
    else:
        sent = "Please re-run the migration check."
        if source == "peer_session_message":
            body = _peer_session_message(sent)
        else:
            body = _legacy_peer_session_message(sent)
    server = _FollowUpServerClient()
    app, harness = _build_app(server, "claude-sdk", _child_turn_frames("handled"))
    inbox = _seed_returned_dispatch(drained=True)

    async with _runner_client(app) as client:
        response = await client.post(f"/v1/sessions/{CHILD_ID}/events", json=body)
        assert response.status_code == 202, response.text
    await poll_until_async(lambda: bool(harness.posted_bodies), timeout_s=5)
    await poll_until_async(lambda: CHILD_ID not in app.state.active_turns, timeout_s=5)

    # The child still runs the message as an ordinary turn.
    assert sent in str(harness.posted_bodies[-1])
    assert subagent_work.get_subagent_work(CHILD_ID) is None
    assert inbox.empty()
    assert server.wake_posts == []
    assert server.label_patches == []


@pytest.mark.parametrize(
    ("status", "delivered", "launch_timed_out", "confirmed", "native", "expected"),
    [
        ("running", False, False, False, False, False),
        ("completed", False, False, False, False, False),
        ("failed", True, True, False, False, False),
        ("completed", True, False, False, False, True),
        ("cancelled", True, False, False, False, True),
        # A native child may still correct an optimistic cancellation.
        ("cancelled", True, False, False, True, False),
        ("cancelled", True, False, True, True, True),
    ],
)
def test_follow_up_only_starts_without_an_owning_dispatch(
    status: str,
    delivered: bool,
    launch_timed_out: bool,
    confirmed: bool,
    native: bool,
    expected: bool,
) -> None:
    assert subagent_work.subagent_follow_up_can_start(CHILD_ID, native=native)
    entry = subagent_work.register_subagent_work(
        parent_session_id=PARENT_ID, child_session_id=CHILD_ID, agent="a", title="t"
    )
    entry.status, entry.delivered = status, delivered
    entry.launch_timed_out, entry.cancellation_confirmed = launch_timed_out, confirmed
    assert subagent_work.subagent_follow_up_can_start(CHILD_ID, native=native) is expected
    follow_up = subagent_work.start_subagent_follow_up(
        subagent_work.SubagentFollowUpTarget(
            parent_session_id=PARENT_ID,
            child_session_id=CHILD_ID,
            agent="a",
            title="t",
            native=native,
        )
    )
    assert (follow_up is not None) is expected
    assert (subagent_work.get_subagent_work(CHILD_ID) is entry) is not expected


def test_drained_native_optimistic_cancellation_blocks_follow_up() -> None:
    subagent_work._session_inboxes_ref[PARENT_ID] = asyncio.Queue()
    entry = subagent_work.register_subagent_work(
        parent_session_id=PARENT_ID, child_session_id=CHILD_ID, agent="a", title="t"
    )
    subagent_work.mark_subagent_work_terminal(CHILD_ID, status="cancelled", output=None)
    subagent_work.unregister_subagent_work(
        CHILD_ID, work_id=entry.work_id, remember_drained_delivery=True
    )
    assert not subagent_work.subagent_follow_up_can_start(CHILD_ID, native=True)
    assert subagent_work.subagent_follow_up_can_start(CHILD_ID, native=False)


def _restarted_child_session() -> Conversation:
    """The child as a restarted runner's session initialization describes it."""
    return Conversation(
        id=CHILD_ID,
        agent_id="ag_worker",
        runner_id="runner_restarted",
        root_conversation_id=PARENT_ID,
        parent_conversation_id=PARENT_ID,
        created_at=0,
        updated_at=0,
    )


@pytest.mark.asyncio
async def test_lost_outstanding_dispatch_is_resumed_not_reported_as_follow_up() -> None:
    """After a runner restart, a redelivered parent send keeps its dispatch id."""
    server = _FollowUpServerClient(
        child_labels={subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: "subagent_lost"}
    )
    app, _harness = _build_app(server, "claude-sdk", _child_turn_frames("dispatch answer"))
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[PARENT_ID] = inbox

    async with _runner_client(app) as client:
        # The restarted runner knows the child only from its initialization.
        init = await client.post(
            "/v1/sessions",
            json=build_runner_session_init_payload(
                _restarted_child_session(), server_version="test"
            ),
        )
        assert init.status_code == 201, init.text
        await _send_user_message(client, "the dispatched task")
    await poll_until_async(lambda: len(server.wake_posts) == 1, timeout_s=5)

    [item] = _inbox_items(inbox)
    assert item["work_id"] == "subagent_lost"
    assert "follow_up" not in item
    assert server.label_patches == []
    # The child's identity comes from its "<agent>:<title>" session title.
    wake_text = server.wake_posts[0]["data"]["content"][0]["text"]
    assert "sub-agent researcher/migration finished (completed)" in wake_text


@pytest.mark.parametrize("recovery", ["none", "delivered", "drained"])
def test_queued_resumed_dispatch_rechecks_ownership_after_recovery(recovery: str) -> None:
    """A dispatch recovery delivers between intake and consumption is not reused."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[PARENT_ID] = inbox
    # Intake resolved the lost dispatch D while the message waited behind a turn.
    target = subagent_work.SubagentFollowUpTarget(
        parent_session_id=PARENT_ID,
        child_session_id=CHILD_ID,
        agent="a",
        title="t",
        resumed_dispatch_id="subagent_D",
    )
    if recovery != "none":
        recovered = subagent_work.register_subagent_work(
            parent_session_id=PARENT_ID,
            child_session_id=CHILD_ID,
            agent="a",
            title="t",
            work_id="subagent_D",
        )
        subagent_work.mark_subagent_work_terminal(CHILD_ID, status="completed", output="D")
        assert recovered.delivered
        if recovery == "drained":
            subagent_work.unregister_subagent_work(
                CHILD_ID, work_id="subagent_D", remember_drained_delivery=True
            )

    entry = subagent_work.start_subagent_follow_up(target)

    assert entry is not None and entry.status == "running"
    if recovery == "none":
        assert entry.work_id == "subagent_D" and not entry.follow_up
        return
    assert entry.work_id != "subagent_D" and entry.follow_up
    # Draining D's receipt no longer matches, so the person's turn stays tracked.
    subagent_work.unregister_subagent_work(CHILD_ID, work_id="subagent_D")
    assert subagent_work.get_subagent_work(CHILD_ID) is entry


@pytest.mark.asyncio
async def test_parent_steer_into_running_follow_up() -> None:
    """The parent's own send adopts a running follow-up, which now answers that send."""
    from omnigent.runner.tool_dispatch import _send_to_in_flight_child

    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[PARENT_ID] = inbox
    follow_up = subagent_work.start_subagent_follow_up(
        subagent_work.SubagentFollowUpTarget(
            parent_session_id=PARENT_ID, child_session_id=CHILD_ID, agent="a", title="t"
        )
    )
    assert follow_up is not None and follow_up.follow_up
    server = _FollowUpServerClient()

    async def steer() -> str:
        return await _send_to_in_flight_child(
            CHILD_ID,
            "also check the indexes",
            server_client=server,  # type: ignore[arg-type]
            conversation_id=PARENT_ID,
            agent="a",
            title="t",
            child_display_title="a:t",
            wrapper_label=None,
        )

    # A send the server refuses leaves the follow-up as it was.
    server.refuse_child_posts = True
    assert (await steer()).startswith("Error:")
    assert subagent_work.get_subagent_work(CHILD_ID) is follow_up and follow_up.follow_up

    server.refuse_child_posts = False
    await steer()
    entry = subagent_work.get_subagent_work(CHILD_ID)
    assert entry is follow_up
    assert entry.parent_session_id == PARENT_ID
    assert entry.follow_up is False

    # Its one result reaches the parent as the reply to that send.
    subagent_work.mark_subagent_work_terminal(CHILD_ID, status="completed", output="indexed")
    [item] = _inbox_items(inbox)
    assert item["work_id"] == follow_up.work_id
    assert "follow_up" not in item
    drained_text = await _drain_inbox(inbox, server_client=server, conversation_id=PARENT_ID)  # type: ignore[arg-type]
    assert "indexed" in drained_text
    assert "follow-up turn started in its own session" not in drained_text


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {
                "content": [
                    {
                        "type": "input_text",
                        "text": subagent_work._format_subagent_wake_notice(
                            agent="a", title="t", status="completed", pending=1, follow_up=True
                        ),
                    }
                ]
            },
            True,
        ),
        ({"content": "[System: timer timer_1 fired]"}, True),
        ({"is_meta": True, "content": [{"type": "input_text", "text": "note"}]}, True),
        ({"content": [{"type": "input_text", "text": "Use Postgres."}]}, False),
        # Another session's message and a /loop run carry an origin; no person sent them.
        (_peer_session_message("Use Postgres."), True),
        ({"origin": "loop", "content": [{"type": "input_text", "text": "check CI"}]}, True),
        # An older server sends another session's message without an origin.
        (_legacy_peer_session_message("Use Postgres."), True),
        (
            {"content": '[System: the user answered your question on task "plan"]\nQ: db?'},
            False,
        ),
        # The runner relays a person's answer; the server stamps it with the runtime origin.
        (
            {
                "origin": "runtime",
                "content": '[System: the user dismissed your question on task "plan"]',
            },
            False,
        ),
        (
            {
                "origin": "session_message",
                "content": '[System: the user answered your question on task "plan"]',
            },
            True,
        ),
        (
            {
                "content": [
                    {"type": "input_file", "file_id": "file_1"},
                    {"type": "input_text", "text": "See the attached schema."},
                ]
            },
            False,
        ),
    ],
)
def test_framework_message_detection(body: dict[str, Any], expected: bool) -> None:
    assert subagent_work.is_framework_message(body) is expected
