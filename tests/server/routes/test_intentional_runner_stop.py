"""Runner-scoped stop intent, rollback, and sessions without a local relay."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from omnigent.host.frames import HostHelloFrame, HostStopRunnerFrame, decode_host_frame
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.server import session_live_state
from omnigent.server.host_registry import HostRegistry, WebSocketLike
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import common, helpers, orchestration
from omnigent.server.schemas import ElicitationRequestParams, ErrorDetail
from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.budgets import budget

_RUNNER = "runner-stopped"


@pytest.fixture
def family(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[SqlAlchemyConversationStore, dict[str, str]]]:
    monkeypatch.setattr(orchestration, "_RUNNER_STOP_STATUS_BATCH_SIZE", 2)
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    ids = {"parent": parent.id}
    store.set_runner_id(parent.id, _RUNNER)
    for name, status in (
        ("active", "running"),
        ("cold", "waiting"),
        ("finished", "idle"),
        ("failed", "failed"),
        ("elsewhere", "running"),
        ("grandchild", "running"),
    ):
        row = store.create_conversation(
            kind="sub_agent",
            parent_conversation_id=ids["active"] if name == "grandchild" else parent.id,
        )
        ids[name] = row.id
        store.set_runner_id(row.id, "runner-other" if name == "elsewhere" else _RUNNER)
        store.set_session_live_status(row.id, status)
        if name != "cold":
            sessions._session_status_cache[row.id] = status
    store.set_labels(ids["failed"], {"omnigent.last_task_error_code": "native_turn_error"})
    try:
        yield store, ids
    finally:
        # A failed test's traceback can keep a runner lock bound to its own event loop.
        for runner_id in (_RUNNER, "runner-other"):
            common._intentional_runner_stop_locks.pop(runner_id, None)
        for session_id in ids.values():
            sessions._intentional_stop_sessions.pop(session_id, None)
            sessions._session_status_cache.pop(session_id, None)
            sessions._session_active_response_cache.pop(session_id, None)
            sessions._runner_relay_tasks.pop(session_id, None)
            session_stream.close(session_id)


_PROMPT = ElicitationRequestParams(
    mode="form", message="Run command?", requestedSchema={"type": "object"}
)


class _HookRequest:
    """A hook long-poll whose client disconnect the test controls."""

    def __init__(self) -> None:
        self.disconnected = asyncio.Event()

    async def receive(self) -> dict[str, str]:
        await self.disconnected.wait()
        return {"type": "http.disconnect"}


def _wait_for_hook_prompt(
    request: _HookRequest,
    store: SqlAlchemyConversationStore,
    session_id: str,
    elicitation_id: str,
) -> asyncio.Task[object]:
    return asyncio.create_task(
        orchestration._publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=_PROMPT,
            timeout_s=300,
            conversation_store=store,
            elicitation_id=elicitation_id,
        )
    )


def _pending(session_id: str) -> set[str]:
    return {event["elicitation_id"] for event in pending_elicitations.snapshot_for(session_id)}


async def _collect_resolved(session_id: str, resolved: list[dict]) -> None:
    async for event in session_stream.subscribe(session_id):
        if event["type"] == "response.elicitation_resolved":
            resolved.append(event)


@pytest.mark.parametrize("handoff", ["stopped", "rebound", "rebound_after_ack", "failed"])
async def test_host_stop_ack_settles_late_native_activity(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    handoff: str,
) -> None:
    store, ids = family
    child_id = ids["active"]
    session_live_state.configure(store)
    hook_waits: list[asyncio.Task[object]] = []

    async def teardown(*_args, **_kwargs):
        # The relay ends before the native status forwarder finishes shutting down.
        sessions._intentional_stop_sessions.pop(child_id, None)
        helpers._publish_status(child_id, "idle")
        helpers._publish_status(child_id, "running")
        if handoff == "rebound":
            store.replace_runner_id(child_id, "runner-replacement")
        elif handoff == "failed":
            helpers._publish_status(child_id, "failed")
        # A hook of whichever runner now owns the session asks for approval.
        hook_waits.append(
            _wait_for_hook_prompt(_HookRequest(), store, child_id, "elicit_agy_late")
        )
        async with asyncio.timeout(budget(5.0)):
            while not _pending(child_id):
                await asyncio.sleep(0.01)
        return True

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    if handoff == "rebound_after_ack":
        loop = asyncio.get_running_loop()
        read_bindings = store.get_runner_ids

        async def replacement_hook_prompt() -> None:
            hook_waits.append(
                _wait_for_hook_prompt(_HookRequest(), store, child_id, "elicit_agy_replacement")
            )
            while "elicit_agy_replacement" not in _pending(child_id):
                await asyncio.sleep(0.01)

        def rebind_after_read(session_ids):
            bindings = read_bindings(session_ids)
            # A replacement runner takes over before the stop expires its prompts.
            store.replace_runner_id(child_id, "runner-replacement")
            asyncio.run_coroutine_threadsafe(replacement_hook_prompt(), loop).result(budget(5.0))
            return bindings

        monkeypatch.setattr(store, "get_runner_ids", rebind_after_read)
    try:
        assert await orchestration._stop_host_runner_intentionally(
            ids["parent"], "host", _RUNNER, None, store
        )
        await asyncio.wrap_future(session_live_state.submit("drain_test_writes", lambda: None))
        expected = {
            "stopped": "idle",
            "rebound": "running",
            "rebound_after_ack": "running",
            "failed": "failed",
        }[handoff]
        assert sessions._session_status_cache[child_id] == expected
        assert _pending(child_id) == {
            "rebound": {"elicit_agy_late"},
            "rebound_after_ack": {"elicit_agy_replacement"},
        }.get(handoff, set())
        assert store.get_conversation(child_id).live_status == expected
        if handoff == "stopped":
            await sessions._mark_runner_sessions_offline(
                [store.get_conversation(child_id)],
                ErrorDetail(code="runner_disconnected", message="Runner disappeared."),
                store,
            )
            assert sessions._session_status_cache[child_id] == "idle"
            assert not sessions._last_task_error_from_labels(
                store.get_conversation(child_id).labels
            )
    finally:
        for wait in hook_waits:
            wait.cancel()
        await asyncio.gather(*hook_waits, return_exceptions=True)
        await asyncio.wrap_future(session_live_state.submit("drain_test_writes", lambda: None))
        session_live_state.configure(None)


@pytest.mark.parametrize(
    ("hook", "stop"),
    [
        (hook, stop)
        for hook in ("parked", "severed")
        for stop in ("acknowledged", "unacknowledged", "binding_unavailable")
    ]
    + [("severed", "ancestor_lookup_fails")],
)
async def test_host_stop_ack_expires_the_stopped_runners_hook_prompts(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
    stop: str,
) -> None:
    store, ids = family
    child_id, other_id = ids["active"], ids["elsewhere"]
    prompt_ids = {child_id: "elicit_agy_stopped", other_id: "elicit_agy_other_runner"}
    requests = {session_id: _HookRequest() for session_id in prompt_ids}
    existing_clears = set(sessions._deferred_elicitation_clear_tasks)
    resolved: dict[str, list[dict]] = {child_id: [], ids["parent"]: []}
    collectors = [
        asyncio.create_task(_collect_resolved(session_id, events))
        for session_id, events in resolved.items()
    ]
    waits = {
        session_id: _wait_for_hook_prompt(requests[session_id], store, session_id, elicitation_id)
        for session_id, elicitation_id in prompt_ids.items()
    }
    # Prompts outside the hook registries, such as policy approvals, are not the runner's.
    session_stream.publish(
        child_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_policy_approval",
            "params": _PROMPT.model_dump(),
        },
    )

    async def teardown(*_args, **_kwargs):
        return stop != "unacknowledged"

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    if stop == "binding_unavailable":

        def unavailable(_session_ids):
            raise RuntimeError("store temporarily unavailable")

        monkeypatch.setattr(store, "get_runner_ids", unavailable)
    release_grace = asyncio.Event()
    if stop == "ancestor_lookup_fails":

        async def hold_grace(delay: float) -> None:
            if delay == sessions._HARNESS_ELICITATION_REPARK_GRACE_S:
                await release_grace.wait()
            else:
                await asyncio.sleep(delay)

        monkeypatch.setattr(
            orchestration, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": hold_grace})
        )
    try:
        async with asyncio.timeout(budget(5.0)):
            while _pending(ids["parent"]) != set(prompt_ids.values()):
                await asyncio.sleep(0.01)
        if stop == "ancestor_lookup_fails":
            lookup_ancestors = helpers._ancestor_session_ids
            failed_lookups: list[str] = []

            def flaky_ancestor_lookup(conv_store, session_id):
                if not failed_lookups:
                    failed_lookups.append(session_id)
                    raise RuntimeError("store temporarily unavailable")
                return lookup_ancestors(conv_store, session_id)

            monkeypatch.setattr(helpers, "_ancestor_session_ids", flaky_ancestor_lookup)
        if hook == "severed":
            for request in requests.values():
                request.disconnected.set()
            assert await asyncio.wait_for(asyncio.gather(*waits.values()), budget(5.0)) == [
                None,
                None,
            ]
            # The card outlives a severed hook so its retry can re-park it.
            assert _pending(child_id) == {prompt_ids[child_id], "elicit_policy_approval"}

        assert await orchestration._stop_host_runner_intentionally(
            ids["parent"], "host", _RUNNER, None, store
        ) is (stop != "unacknowledged")
        unanswered = {
            "type": "response.elicitation_resolved",
            "elicitation_id": prompt_ids[child_id],
            "reason": "unanswered",
        }
        if stop == "ancestor_lookup_fails":
            assert failed_lookups == [child_id]
            # The stop still settles its other sessions.
            for session_id in (ids["active"], ids["grandchild"]):
                assert sessions._session_status_cache[session_id] == "idle"
            assert _pending(child_id) == {"elicit_policy_approval"}
            assert _pending(ids["parent"]) == set(prompt_ids.values())
            # The kept re-park grace clear still reaches the ancestor.
            release_grace.set()
            async with asyncio.timeout(budget(5.0)):
                while prompt_ids[child_id] in _pending(ids["parent"]):
                    await asyncio.sleep(0.01)
            assert [
                event
                for event in resolved[ids["parent"]]
                if event["elicitation_id"] == prompt_ids[child_id]
            ] == [unanswered]
            return
        if stop != "acknowledged":
            # The runner may still answer its prompts unless the host confirmed it exited.
            assert _pending(child_id) == {prompt_ids[child_id], "elicit_policy_approval"}
            assert _pending(ids["parent"]) == set(prompt_ids.values())
            if hook == "parked":
                parked = sessions._harness_parked_elicitations[prompt_ids[child_id]]
                assert not parked.resolved_elsewhere.is_set()
            return
        if hook == "parked":
            assert await asyncio.wait_for(waits[child_id], budget(5.0)) is None
        assert _pending(child_id) == {"elicit_policy_approval"}
        assert _pending(ids["parent"]) == {prompt_ids[other_id]}
        assert _pending(other_id) == {prompt_ids[other_id]}
        async with asyncio.timeout(budget(5.0)):
            while not all(resolved.values()):
                await asyncio.sleep(0.01)
        for events in resolved.values():
            assert events == [unanswered]
    finally:
        release_grace.set()
        for task in (*waits.values(), *collectors):
            task.cancel()
        await asyncio.gather(*waits.values(), *collectors, return_exceptions=True)
        clears = set(sessions._deferred_elicitation_clear_tasks) - existing_clears
        for task in clears:
            task.cancel()
        await asyncio.gather(*clears, return_exceptions=True)


@pytest.mark.parametrize("outcome", ["delivered", "offline", "error", "cancelled"])
async def test_stop_marks_only_affected_active_sessions_and_rolls_back(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    store, ids = family
    expected = {ids[name] for name in ("parent", "active", "cold", "finished", "grandchild")}

    async def teardown(*_args, **_kwargs):
        assert set(sessions._intentional_stop_sessions) == expected
        if outcome == "error":
            raise RuntimeError("host stop failed")
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return outcome == "delivered"

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    call = orchestration._stop_host_runner_intentionally(
        ids["parent"], "host", _RUNNER, None, store
    )
    if outcome == "error":
        with pytest.raises(RuntimeError, match="host stop failed"):
            await call
    elif outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await call
    else:
        assert await call is (outcome == "delivered")
    assert set(sessions._intentional_stop_sessions) == (
        expected if outcome == "delivered" else set()
    )
    assert (
        store.get_conversation(ids["failed"]).labels["omnigent.last_task_error_code"]
        == "native_turn_error"
    )
    assert sessions._session_status_cache[ids["elsewhere"]] == "running"


@pytest.mark.parametrize("outcome", ["cancelled", "timeout", "rejected", "replaced", "stopped"])
async def test_stop_intent_tracks_actual_host_frame_handoff(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    store, ids = family
    registry = HostRegistry()
    conn = registry.register(
        "host",
        AsyncMock(spec=WebSocketLike),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="host"),
        owner=None,
    )
    if outcome == "timeout":
        monkeypatch.setattr(helpers, "_STOP_RUNNER_RESULT_TIMEOUT_S", 0.1)
    if outcome == "replaced":
        send = registry.send_text

        def reject_stale_connection(connection, frame):
            registry.deregister("host")
            send(connection, frame)

        monkeypatch.setattr(registry, "send_text", reject_stale_connection)
    stop = asyncio.create_task(
        orchestration._stop_host_runner_intentionally(
            ids["parent"], "host", _RUNNER, registry, store
        )
    )
    try:
        encoded = await asyncio.wait_for(conn.outbound_queue.get(), timeout=10)
        if outcome == "replaced":
            assert encoded is None
        else:
            assert encoded is not None
            frame = decode_host_frame(encoded.data)
            assert isinstance(frame, HostStopRunnerFrame)
            assert frame.runner_id == _RUNNER
            if outcome == "cancelled":
                stop.cancel()
            elif outcome in {"rejected", "stopped"}:
                conn.pending_stops.pop(frame.request_id).set_result(
                    {"status": "failed" if outcome == "rejected" else "stopped"}
                )
        if outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await stop
        else:
            assert await asyncio.wait_for(stop, timeout=10) is (outcome == "stopped")
        expected_stop = outcome in {"cancelled", "timeout", "stopped"}
        expected_markers = {
            ids[name] for name in ("parent", "active", "cold", "finished", "grandchild")
        }
        assert set(sessions._intentional_stop_sessions) == (
            expected_markers if expected_stop else set()
        )
        assert not conn.pending_stops
        error = ErrorDetail(code="runner_disconnected", message="Runner disappeared.")
        await sessions._mark_runner_sessions_offline(
            store.list_conversations_by_runner_id(_RUNNER), error, store
        )
        for name in ("active", "cold", "grandchild"):
            child_id = ids[name]
            assert sessions._session_status_cache[child_id] == (
                "idle" if expected_stop else "failed"
            )
            last_error = sessions._last_task_error_from_labels(
                store.get_conversation(child_id).labels
            )
            if expected_stop:
                assert last_error is None
            else:
                assert last_error["code"] == "runner_disconnected"
    finally:
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
        registry.deregister("host")


async def test_disconnect_sweep_settles_children_without_relays_and_consumes_intent(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, ids = family

    async def teardown(*_args, **_kwargs):
        return True

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    assert await orchestration._stop_host_runner_intentionally(
        ids["parent"], "host", _RUNNER, None, store
    )
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    await sessions._mark_runner_sessions_offline(
        store.list_conversations_by_runner_id(_RUNNER), error, store
    )
    for name in ("active", "cold", "grandchild"):
        assert sessions._session_status_cache[ids[name]] == "idle"
        assert (
            sessions._last_task_error_from_labels(store.get_conversation(ids[name]).labels) is None
        )
    assert not set(sessions._intentional_stop_sessions)
    assert sessions._session_status_cache[ids["finished"]] == "idle"
    assert sessions._session_status_cache[ids["failed"]] == "failed"

    # A later active turn losing its runner must still report the genuine failure.
    sessions._session_status_cache[ids["active"]] = "running"
    await sessions._mark_runner_sessions_offline(
        [store.get_conversation(ids["active"])], error, store
    )
    assert sessions._session_status_cache[ids["active"]] == "failed"
    assert (
        sessions._last_task_error_from_labels(store.get_conversation(ids["active"]).labels)["code"]
        == "runner_disconnected"
    )


async def test_sweep_leaves_intent_for_a_matching_live_relay(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
) -> None:
    store, ids = family
    child_id = ids["active"]
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    sessions._runner_relay_tasks[child_id] = sessions._RelayHandle(_RUNNER, task, gate)
    sessions._intentional_stop_sessions[child_id] = _RUNNER
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    try:
        await sessions._mark_runner_sessions_offline(
            [store.get_conversation(child_id)], error, store
        )
        assert sessions._intentional_stop_sessions.get(child_id) == _RUNNER
        assert sessions._session_status_cache[child_id] == "running"
        assert (
            sessions._last_task_error_from_labels(store.get_conversation(child_id).labels) is None
        )
        gate.set()
        await task
        await sessions._mark_runner_sessions_offline(
            [store.get_conversation(child_id)], error, store
        )
        assert child_id not in sessions._intentional_stop_sessions
        assert sessions._session_status_cache[child_id] == "idle"
    finally:
        gate.set()
        await task


@pytest.mark.parametrize("delivered", [True, False])
@pytest.mark.parametrize("first_page_succeeds", [False, True])
async def test_stop_uses_live_relay_binding_when_row_lookup_fails(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    delivered: bool,
    first_page_succeeds: bool,
) -> None:
    store, ids = family
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    sessions._runner_relay_tasks[ids["cold"]] = sessions._RelayHandle(_RUNNER, task, gate)
    sessions._runner_relay_tasks[ids["elsewhere"]] = sessions._RelayHandle(
        "runner-other", task, gate
    )

    first_page = sorted([(ids["active"], "running"), (ids["finished"], "idle")])
    cursors: list[str | None] = []
    expected = {ids["parent"], ids["cold"]}
    if first_page_succeeds:
        expected |= {ids["active"], ids["finished"]}

    def unavailable(_runner_id, *, after=None, **_kwargs):
        cursors.append(after)
        if first_page_succeeds and after is None:
            return first_page
        raise RuntimeError("store temporarily unavailable")

    async def teardown(*_args, **_kwargs):
        assert set(sessions._intentional_stop_sessions) == expected
        return delivered

    monkeypatch.setattr(store, "list_runner_session_statuses", unavailable)
    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    try:
        result = await orchestration._stop_host_runner_intentionally(
            ids["parent"], "host", _RUNNER, None, store
        )
        assert result is delivered
        assert cursors == ([None, first_page[-1][0]] if first_page_succeeds else [None])
        assert set(sessions._intentional_stop_sessions) == (expected if delivered else set())
    finally:
        gate.set()
        await task


async def test_idle_child_activity_during_teardown_settles_as_stopped(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exiting runner can still mirror activity into a child that was idle."""
    store, ids = family
    entered, release = asyncio.Event(), asyncio.Event()

    async def teardown(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return True

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    stop = asyncio.create_task(
        orchestration._stop_host_runner_intentionally(ids["parent"], "host", _RUNNER, None, store)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        child_id = ids["finished"]
        sessions._session_status_cache[child_id] = "running"
        release.set()
        assert await asyncio.wait_for(stop, timeout=10)
        error = ErrorDetail(
            code="runner_disconnected", message="Runner disconnected unexpectedly."
        )
        await sessions._mark_runner_sessions_offline(
            store.list_conversations_by_runner_id(_RUNNER), error, store
        )
        assert sessions._session_status_cache[ids["active"]] == "idle"
        assert sessions._session_status_cache[child_id] == "idle"
        assert (
            sessions._last_task_error_from_labels(store.get_conversation(child_id).labels) is None
        )
    finally:
        release.set()
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)


async def test_stop_burst_does_not_evict_other_pending_stops(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending stop intent must survive large concurrent bursts."""
    store, ids = family
    pending = {f"pending-stop-{i}": "runner-previous-stop" for i in range(16384)}
    sessions._intentional_stop_sessions.update(pending)
    expected = pending | {
        ids[name]: _RUNNER for name in ("parent", "active", "cold", "finished", "grandchild")
    }

    async def teardown(*_args, **_kwargs):
        assert dict(sessions._intentional_stop_sessions.items()) == expected
        return True

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    try:
        assert await orchestration._stop_host_runner_intentionally(
            ids["parent"], "host", _RUNNER, None, store
        )
        assert dict(sessions._intentional_stop_sessions.items()) == expected
    finally:
        for session_id in pending:
            sessions._intentional_stop_sessions.pop(session_id, None)


async def test_unconsumed_stop_expires_before_a_later_disconnect(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, ids = family
    now = time.monotonic()
    monkeypatch.setattr(common, "time", SimpleNamespace(monotonic=lambda: now))

    async def teardown(*_args, **_kwargs):
        return True

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    assert await orchestration._stop_host_runner_intentionally(
        ids["parent"], "host", _RUNNER, None, store
    )
    # No local relay or sweep consumes these markers after the runner moves away.
    now += RUNNER_LIVENESS_TTL_S + 1
    assert sessions._intentional_stop_sessions.get(ids["cold"]) == _RUNNER
    now += RUNNER_LIVENESS_TTL_S
    assert ids["cold"] not in sessions._intentional_stop_sessions

    # A later turn must still report a real disconnect after Stop's intent expires.
    store.set_session_live_status(ids["cold"], "running")
    sessions._session_status_cache[ids["cold"]] = "running"
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    await sessions._mark_runner_sessions_offline(
        [store.get_conversation(ids["cold"])], error, store
    )
    assert sessions._session_status_cache[ids["cold"]] == "failed"
    assert (
        sessions._last_task_error_from_labels(store.get_conversation(ids["cold"]).labels)["code"]
        == "runner_disconnected"
    )


@pytest.mark.parametrize("outcome", ["stopped", "timeout"])
async def test_repeated_stop_renews_retained_intent(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    store, ids = family
    now = time.monotonic()
    monkeypatch.setattr(common, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(helpers, "_STOP_RUNNER_RESULT_TIMEOUT_S", 0.1)
    registry = HostRegistry()
    conn = registry.register(
        "host",
        AsyncMock(spec=WebSocketLike),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="host"),
        owner=None,
    )
    first = asyncio.create_task(
        orchestration._stop_host_runner_intentionally(
            ids["parent"], "host", _RUNNER, registry, store
        )
    )
    second: asyncio.Task[bool] | None = None
    try:
        encoded = await asyncio.wait_for(conn.outbound_queue.get(), timeout=10)
        assert encoded is not None
        frame = decode_host_frame(encoded.data)
        assert isinstance(frame, HostStopRunnerFrame)
        assert frame.runner_id == _RUNNER
        assert not await asyncio.wait_for(first, timeout=10)
        assert not conn.pending_stops

        now += 2 * RUNNER_LIVENESS_TTL_S - 1
        if outcome == "stopped":
            monkeypatch.setattr(helpers, "_STOP_RUNNER_RESULT_TIMEOUT_S", 10.0)
        second = asyncio.create_task(
            orchestration._stop_host_runner_intentionally(
                ids["parent"], "host", _RUNNER, registry, store
            )
        )
        encoded = await asyncio.wait_for(conn.outbound_queue.get(), timeout=10)
        assert encoded is not None
        frame = decode_host_frame(encoded.data)
        assert isinstance(frame, HostStopRunnerFrame)
        assert frame.runner_id == _RUNNER
        now += 2
        if outcome == "stopped":
            conn.pending_stops.pop(frame.request_id).set_result({"status": "stopped"})
        assert await asyncio.wait_for(second, timeout=10) is (outcome == "stopped")
        assert not conn.pending_stops

        error = ErrorDetail(code="runner_disconnected", message="Runner disappeared.")
        await sessions._mark_runner_sessions_offline(
            store.list_conversations_by_runner_id(_RUNNER), error, store
        )
        for name in ("active", "cold", "grandchild"):
            child_id = ids[name]
            assert sessions._session_status_cache[child_id] == "idle"
            assert (
                sessions._last_task_error_from_labels(store.get_conversation(child_id).labels)
                is None
            )
    finally:
        pending = [first] if second is None else [first, second]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        registry.deregister("host")


@pytest.mark.parametrize("stopped_runner", [_RUNNER, "runner-replacement"])
async def test_stop_arriving_during_status_lookup_matches_the_departed_runner(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    stopped_runner: str,
) -> None:
    store, ids = family
    child_id = ids["cold"]
    snapshot = store.get_conversation(child_id)
    read = store.get_conversation
    entered, release = threading.Event(), threading.Event()

    def blocked_read(session_id: str):
        entered.set()
        assert release.wait(timeout=10), "test did not release the status lookup"
        return read(session_id)

    monkeypatch.setattr(store, "get_conversation", blocked_read)
    task = asyncio.create_task(
        orchestration._runner_disconnect_requires_failure(
            child_id, store, origin="runner_offline_sweep", snapshot=snapshot
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        sessions._intentional_stop_sessions[child_id] = stopped_runner
        release.set()
        assert await asyncio.wait_for(task, timeout=10) is (stopped_runner != _RUNNER)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=10)


@pytest.mark.parametrize("rebound", [False, True])
async def test_binding_lookup_failure_does_not_abort_offline_sweep(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    rebound: bool,
) -> None:
    store, ids = family
    child_id = ids["active"]
    snapshot = store.get_conversation(child_id)
    if rebound:
        store.replace_runner_id(child_id, "runner-replacement")
    sessions._intentional_stop_sessions[child_id] = "runner-replacement"
    sessions._intentional_stop_sessions[ids["cold"]] = _RUNNER
    lookup = store.get_runner_liveness
    attempts = 0

    def unavailable(session_id):
        nonlocal attempts
        if session_id != child_id:
            return lookup(session_id)
        attempts += 1
        raise RuntimeError("runner binding lookup unavailable")

    monkeypatch.setattr(store, "get_runner_liveness", unavailable)
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    await sessions._mark_runner_sessions_offline(
        [snapshot, store.get_conversation(ids["cold"]), store.get_conversation(ids["grandchild"])],
        error,
        store,
    )
    assert attempts == 3
    assert sessions._intentional_stop_sessions[child_id] == "runner-replacement"
    assert sessions._session_status_cache[child_id] == "running"
    assert store.get_conversation(child_id).live_status == "running"
    assert sessions._session_status_cache[ids["cold"]] == "idle"
    assert ids["cold"] not in sessions._intentional_stop_sessions
    assert sessions._session_status_cache[ids["grandchild"]] == "failed"
    assert (
        sessions._last_task_error_from_labels(store.get_conversation(ids["grandchild"]).labels)[
            "code"
        ]
        == "runner_disconnected"
    )

    monkeypatch.setattr(store, "get_runner_liveness", lookup)
    await sessions._mark_runner_sessions_offline([snapshot], error, store)
    if rebound:
        assert sessions._session_status_cache[child_id] == "running"
        assert sessions._intentional_stop_sessions[child_id] == "runner-replacement"
    else:
        assert sessions._session_status_cache[child_id] == "failed"
        assert child_id not in sessions._intentional_stop_sessions


@pytest.mark.parametrize("stopped_runner", [None, _RUNNER, "runner-replacement"])
@pytest.mark.parametrize("with_relay", [False, True])
async def test_old_runner_sweep_preserves_rebound_session(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    stopped_runner: str | None,
    with_relay: bool,
) -> None:
    store, ids = family
    child_id = ids["active"]
    old_row = store.get_conversation(child_id)
    store.replace_runner_id(child_id, "runner-replacement")
    replacement_error = {"omnigent.last_task_error_code": "replacement_error"}
    store.set_labels(child_id, replacement_error)
    if stopped_runner is not None:
        sessions._intentional_stop_sessions[child_id] = stopped_runner
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    if with_relay:
        sessions._runner_relay_tasks[child_id] = sessions._RelayHandle(
            "runner-replacement", task, gate
        )
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    try:
        await sessions._mark_runner_sessions_offline([old_row], error, store)
        assert sessions._session_status_cache[child_id] == "running"
        after = store.get_conversation(child_id)
        assert after.runner_id == "runner-replacement"
        assert after.live_status == "running"
        assert after.labels["omnigent.last_task_error_code"] == "replacement_error"
        if stopped_runner == _RUNNER:
            assert child_id not in sessions._intentional_stop_sessions
            # The old stop must not suppress a real crash of the replacement.
            await sessions._mark_runner_sessions_offline(
                [store.get_conversation(child_id)], error, store
            )
            assert sessions._session_status_cache[child_id] == "failed"
        elif stopped_runner is not None:
            assert sessions._intentional_stop_sessions.get(child_id) == "runner-replacement"
    finally:
        gate.set()
        await task


@pytest.mark.parametrize("rebound", [False, True])
async def test_offline_sweep_rechecks_runner_after_status_read(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    rebound: bool,
) -> None:
    store, ids = family
    child_id = ids["active"]
    snapshot = store.get_conversation(child_id)
    sessions._session_status_cache.pop(child_id)
    lookup = store.get_conversation

    def rebind_during_read(session_id):
        row = lookup(session_id)
        if rebound:
            store.replace_runner_id(session_id, "runner-replacement")
        return row

    monkeypatch.setattr(store, "get_conversation", rebind_during_read)
    await sessions._mark_runner_sessions_offline(
        [snapshot], ErrorDetail(code="runner_disconnected", message="Runner disappeared."), store
    )
    assert sessions._session_status_cache.get(child_id) == (None if rebound else "failed")
    after = lookup(child_id)
    assert after.runner_id == ("runner-replacement" if rebound else _RUNNER)
    assert bool(sessions._last_task_error_from_labels(after.labels)) is not rebound


@pytest.mark.parametrize("outcome", ["current", "rebound", "unavailable"])
async def test_offline_sweep_retries_uncertain_failure_ownership(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    store, ids = family
    child_id = ids["active"]
    snapshot = store.get_conversation(child_id)
    lookup = store.get_runner_liveness
    attempts = 0
    monkeypatch.setattr(orchestration, "_RUNNER_OFFLINE_RETRY_DELAYS_S", (0.0, 0.0))

    def uncertain_binding(session_id):
        nonlocal attempts
        attempts += 1
        if attempts == 1 or outcome == "unavailable":
            if outcome == "rebound":
                store.replace_runner_id(session_id, "runner-replacement")
            raise RuntimeError("runner binding temporarily unavailable")
        return lookup(session_id)

    monkeypatch.setattr(store, "get_runner_liveness", uncertain_binding)
    await sessions._mark_runner_sessions_offline(
        [snapshot], ErrorDetail(code="runner_disconnected", message="Runner disappeared."), store
    )
    assert attempts == (3 if outcome == "unavailable" else 2)
    assert sessions._session_status_cache[child_id] == (
        "failed" if outcome == "current" else "running"
    )
    assert bool(
        sessions._last_task_error_from_labels(store.get_conversation(child_id).labels)
    ) == (outcome == "current")


@pytest.mark.parametrize("read_phase", ["status", "binding"])
@pytest.mark.parametrize("activity", ["turn", "idle", "relay", "stop"])
async def test_offline_sweep_preserves_local_activity_during_ownership_check(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    read_phase: str,
    activity: str,
) -> None:
    store, ids = family
    child_id = ids["active"]
    snapshot = store.get_conversation(child_id)
    sessions._session_active_response_cache[child_id] = "old-turn"
    if read_phase == "status":
        sessions._session_status_cache.pop(child_id)
    method = "get_conversation" if read_phase == "status" else "get_runner_liveness"
    lookup = getattr(store, method)
    read_started = asyncio.Event()
    release_read = threading.Event()
    loop = asyncio.get_running_loop()

    def delayed_read(session_id):
        row = lookup(session_id)
        loop.call_soon_threadsafe(read_started.set)
        assert release_read.wait(10)
        return row

    monkeypatch.setattr(store, method, delayed_read)
    error = ErrorDetail(code="runner_disconnected", message="Runner disappeared.")
    sweep = asyncio.create_task(sessions._mark_runner_sessions_offline([snapshot], error, store))
    relay_gate = asyncio.Event()
    relay_task = None
    try:
        await asyncio.wait_for(read_started.wait(), timeout=10)
        if activity == "turn":
            sessions._publish_status(child_id, "running", response_id="new-turn")
        elif activity == "idle":
            sessions._publish_status(child_id, "idle")
        elif activity == "relay":
            relay_task = asyncio.create_task(relay_gate.wait())
            sessions._runner_relay_tasks[child_id] = sessions._RelayHandle(
                _RUNNER, relay_task, relay_gate
            )
        else:
            sessions._intentional_stop_sessions[child_id] = _RUNNER
        release_read.set()
        await asyncio.wait_for(sweep, timeout=10)
        assert sessions._session_status_cache.get(child_id) != "failed"
        assert not sessions._last_task_error_from_labels(store.get_conversation(child_id).labels)
        if activity == "turn":
            assert sessions._session_active_response_cache[child_id] == "new-turn"
    finally:
        release_read.set()
        if not sweep.done():
            sweep.cancel()
            await asyncio.gather(sweep, return_exceptions=True)
        relay_gate.set()
        if relay_task is not None:
            await relay_task


async def test_offline_sweep_preserves_status_change_without_a_turn_id(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, ids = family
    child_id = ids["active"]
    snapshot = store.get_conversation(child_id)
    lookup = store.get_runner_liveness
    loop = asyncio.get_running_loop()

    def change_status_during_read(session_id):
        row = lookup(session_id)
        loop.call_soon_threadsafe(sessions._publish_status, child_id, "waiting")
        return row

    monkeypatch.setattr(store, "get_runner_liveness", change_status_during_read)
    await sessions._mark_runner_sessions_offline(
        [snapshot], ErrorDetail(code="runner_disconnected", message="Runner disappeared."), store
    )
    assert sessions._session_status_cache[child_id] == "waiting"
    assert child_id not in sessions._session_active_response_cache
    assert not sessions._last_task_error_from_labels(store.get_conversation(child_id).labels)


@pytest.mark.parametrize("rebound", [False, True])
async def test_offline_sweep_retries_a_transient_binding_read(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    rebound: bool,
) -> None:
    store, ids = family
    child_id = ids["active"]
    snapshot = store.get_conversation(child_id)
    if rebound:
        store.replace_runner_id(child_id, "runner-replacement")
    sessions._intentional_stop_sessions[child_id] = "runner-replacement"
    sessions._intentional_stop_sessions[ids["cold"]] = _RUNNER
    lookup = store.get_runner_liveness
    attempts = 0

    def transient_failure(session_id):
        nonlocal attempts
        if session_id != child_id:
            return lookup(session_id)
        attempts += 1
        if attempts == 1:
            raise RuntimeError("runner binding temporarily unavailable")
        assert sessions._session_status_cache[ids["cold"]] == "idle"
        assert sessions._session_status_cache[ids["grandchild"]] == "failed"
        return lookup(session_id)

    monkeypatch.setattr(store, "get_runner_liveness", transient_failure)
    error = ErrorDetail(code="runner_disconnected", message="Runner disappeared.")
    await sessions._mark_runner_sessions_offline(
        [snapshot, store.get_conversation(ids["cold"]), store.get_conversation(ids["grandchild"])],
        error,
        store,
    )
    assert attempts == (2 if rebound else 3)
    if rebound:
        assert sessions._session_status_cache[child_id] == "running"
        assert sessions._intentional_stop_sessions[child_id] == "runner-replacement"
        assert not sessions._last_task_error_from_labels(store.get_conversation(child_id).labels)
    else:
        assert sessions._session_status_cache[child_id] == "failed"
        assert child_id not in sessions._intentional_stop_sessions
        assert (
            sessions._last_task_error_from_labels(store.get_conversation(child_id).labels)["code"]
            == "runner_disconnected"
        )


@pytest.mark.parametrize("recovery", ["idle", "failed", "rebound", "relay"])
async def test_offline_sweep_retries_a_transient_settlement_write(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    recovery: str,
) -> None:
    store, ids = family
    child_id = ids["active"]
    snapshot = store.get_conversation(child_id)
    settle = store.settle_intentionally_stopped_session
    failed = threading.Event()
    sessions._intentional_stop_sessions[child_id] = _RUNNER

    def transient_failure(*args):
        if not failed.is_set():
            failed.set()
            raise RuntimeError("metadata write temporarily unavailable")
        return settle(*args)

    monkeypatch.setattr(store, "settle_intentionally_stopped_session", transient_failure)
    error = ErrorDetail(code="runner_disconnected", message="Runner disappeared.")
    sweep = asyncio.create_task(sessions._mark_runner_sessions_offline([snapshot], error, store))
    relay = None
    relay_gate = asyncio.Event()
    try:
        assert await asyncio.to_thread(failed.wait, 10)
        if recovery == "failed":
            store.set_session_live_status(child_id, "failed")
            sessions._session_status_cache[child_id] = "failed"
        elif recovery == "rebound":
            store.replace_runner_id(child_id, "runner-replacement")
        elif recovery == "relay":
            relay = asyncio.create_task(relay_gate.wait())
            sessions._runner_relay_tasks[child_id] = sessions._RelayHandle(
                _RUNNER, relay, relay_gate
            )
        if recovery in {"failed", "rebound"}:
            store.set_labels(child_id, {"omnigent.last_task_error_code": "preserved"})
        await asyncio.wait_for(sweep, timeout=10)
        after = store.get_conversation(child_id)
        expected = "running" if recovery in {"rebound", "relay"} else recovery
        assert after.live_status == expected
        assert sessions._session_status_cache[child_id] == expected
        if recovery == "relay":
            assert sessions._intentional_stop_sessions[child_id] == _RUNNER
        else:
            assert child_id not in sessions._intentional_stop_sessions
        if recovery in {"failed", "rebound"}:
            assert after.labels["omnigent.last_task_error_code"] == "preserved"
        if recovery == "rebound":
            assert after.runner_id == "runner-replacement"
    finally:
        relay_gate.set()
        sweep.cancel()
        await asyncio.wait_for(asyncio.gather(sweep, return_exceptions=True), timeout=10)
        if relay is not None:
            await asyncio.wait_for(relay, timeout=10)


@pytest.mark.parametrize("handoff", ["unchanged", "rebind", "relay"])
async def test_stop_settlement_is_ordered_and_checks_the_current_binding(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    handoff: str,
) -> None:
    store, ids = family
    child_id = ids["active"]
    old_row = store.get_conversation(child_id)
    entered, release = threading.Event(), threading.Event()
    write_status = store.set_session_live_status

    def blocked_write(session_id, status):
        entered.set()
        assert release.wait(timeout=10), "test did not release the pending status write"
        write_status(session_id, status)

    monkeypatch.setattr(store, "set_session_live_status", blocked_write)
    session_live_state.configure(store)
    sessions._intentional_stop_sessions[child_id] = _RUNNER
    session_live_state.persist_live_status(child_id, "running")
    sweep = None
    relay = None
    relay_gate = asyncio.Event()
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        error = ErrorDetail(code="runner_disconnected", message="Runner disappeared.")
        sweep = asyncio.create_task(
            sessions._mark_runner_sessions_offline([old_row], error, store)
        )
        await asyncio.wait({sweep}, timeout=0.1)
        assert not sweep.done(), "Settlement must follow the pending status write"
        if handoff == "rebind":
            store.replace_runner_id(child_id, "runner-replacement")
            store.set_labels(child_id, {"omnigent.last_task_error_code": "replacement_error"})
        elif handoff == "relay":
            relay = asyncio.create_task(relay_gate.wait())
            sessions._runner_relay_tasks[child_id] = sessions._RelayHandle(
                _RUNNER, relay, relay_gate
            )
        release.set()
        await asyncio.wait_for(sweep, timeout=10)
        if relay is not None:
            assert sessions._session_status_cache[child_id] == "running"
            assert sessions._intentional_stop_sessions.get(child_id) == _RUNNER
            relay_gate.set()
            await asyncio.wait_for(relay, timeout=10)
            await sessions._mark_runner_sessions_offline([old_row], error, store)
        after = store.get_conversation(child_id)
        assert after.live_status == ("running" if handoff == "rebind" else "idle")
        assert sessions._session_status_cache[child_id] == after.live_status
        if handoff == "rebind":
            assert after.labels["omnigent.last_task_error_code"] == "replacement_error"
        else:
            # Settlement must not deduplicate away the next real running edge.
            session_live_state.persist_live_status(child_id, "running")
            await asyncio.wait_for(
                asyncio.wrap_future(session_live_state.submit("drain_test_writes", lambda: None)),
                timeout=10,
            )
            assert store.get_conversation(child_id).live_status == "running"
    finally:
        release.set()
        relay_gate.set()
        if relay is not None:
            await asyncio.wait_for(relay, timeout=10)
        if sweep is not None:
            await asyncio.wait_for(asyncio.gather(sweep, return_exceptions=True), timeout=10)
        await asyncio.wait_for(
            asyncio.wrap_future(session_live_state.submit("drain_test_writes", lambda: None)),
            timeout=10,
        )
        session_live_state.configure(None)


@pytest.mark.parametrize("recovery", ["idle", "failed", "rebound"])
async def test_failed_stop_settlement_preserves_intent_for_safe_reconciliation(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    recovery: str,
) -> None:
    store, ids = family
    child_id = ids["active"]
    old_row = store.get_conversation(child_id)
    settle = store.settle_intentionally_stopped_session
    sessions._intentional_stop_sessions[child_id] = _RUNNER
    attempts = 0

    def unavailable(*_args):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("metadata write temporarily unavailable")

    monkeypatch.setattr(store, "settle_intentionally_stopped_session", unavailable)
    error = ErrorDetail(code="runner_disconnected", message="Runner disappeared.")
    await sessions._mark_runner_sessions_offline([old_row], error, store)
    assert attempts == 3
    assert sessions._intentional_stop_sessions.get(child_id) == _RUNNER
    assert sessions._session_status_cache[child_id] == "running"
    assert store.get_conversation(child_id).live_status == "running"

    monkeypatch.setattr(store, "settle_intentionally_stopped_session", settle)
    if recovery == "failed":
        store.set_session_live_status(child_id, "failed")
        sessions._session_status_cache[child_id] = "failed"
    elif recovery == "rebound":
        store.replace_runner_id(child_id, "runner-replacement")
    if recovery != "idle":
        store.set_labels(child_id, {"omnigent.last_task_error_code": "preserved"})

    await sessions._mark_runner_sessions_offline([old_row], error, store)
    after = store.get_conversation(child_id)
    assert after.live_status == ("running" if recovery == "rebound" else recovery)
    assert sessions._session_status_cache[child_id] == after.live_status
    assert child_id not in sessions._intentional_stop_sessions
    if recovery != "idle":
        assert after.labels["omnigent.last_task_error_code"] == "preserved"
    if recovery == "rebound":
        assert after.runner_id == "runner-replacement"


@pytest.mark.parametrize("first_cancelled", [False, True])
@pytest.mark.parametrize("same_runner", [False, True])
async def test_overlapping_stop_failure_preserves_successful_stop(
    family: tuple[SqlAlchemyConversationStore, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    first_cancelled: bool,
    same_runner: bool,
) -> None:
    store, ids = family
    first_entered, release_first = asyncio.Event(), asyncio.Event()
    calls = 0

    async def teardown(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_entered.set()
            await release_first.wait()
            return False
        return True

    monkeypatch.setattr(sessions, "_stop_session_host_runner", teardown)
    first = asyncio.create_task(
        orchestration._stop_host_runner_intentionally(ids["parent"], "host", _RUNNER, None, store)
    )
    await asyncio.wait_for(first_entered.wait(), timeout=10)
    second_id = ids["parent"] if same_runner else ids["elsewhere"]
    second_runner = _RUNNER if same_runner else "runner-other"
    second = asyncio.create_task(
        orchestration._stop_host_runner_intentionally(
            second_id, "host", second_runner, None, store
        )
    )
    try:
        if same_runner:
            # Give the queued stop a chance to reach the held runner lock.
            await asyncio.wait({second}, timeout=1)
        else:
            # The first delivery stays held, so this completes only if the stop doesn't wait on it.
            done, _ = await asyncio.wait({second}, timeout=budget(10))
            assert done, "Stopping another runner must not wait for the first runner"
            assert not first.done()
        if first_cancelled:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            release_first.set()
            assert not await first
        assert await asyncio.wait_for(second, timeout=10)
        error = ErrorDetail(
            code="runner_disconnected", message="Runner disconnected unexpectedly."
        )
        await sessions._mark_runner_sessions_offline(
            store.list_conversations_by_runner_id(second_runner), error, store
        )
        child_id = ids["active"] if same_runner else ids["elsewhere"]
        assert sessions._session_status_cache[child_id] == "idle"
        assert (
            sessions._last_task_error_from_labels(store.get_conversation(child_id).labels) is None
        )
    finally:
        release_first.set()
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
