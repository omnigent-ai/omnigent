"""Guard runner event delivery, replay, authorization and database query budgets."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import httpx
import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI

from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.transports.ws_tunnel.event_delivery import (
    RunnerEventDispatcher,
    TunnelEventClient,
)
from omnigent.runner.transports.ws_tunnel.frames import (
    EVENT_INGEST_CAPABILITY,
    EventAckFrame,
    EventBatchFrame,
    EventReadyFrame,
    HelloFrame,
    RequestFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runtime import session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.routes import sessions as sessions_facade
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.helpers import create_test_agent

_RUNNER_ID = "runner-event-ingress"
_ITEM = {
    "type": "external_conversation_item",
    "data": {
        "source_id": "native-record-1",
        "item_type": "message",
        "response_id": "response-1",
        "item_data": {
            "role": "assistant",
            "agent": "claude-native-ui",
            "content": [{"type": "output_text", "text": "recovered after restart"}],
        },
    },
}


async def _connect(
    app: FastAPI, token: str | None = None, *, owner: str | None = None
) -> ApplicationCommunicator:
    runner_id = token_bound_runner_id(token) if token else _RUNNER_ID
    path = f"/v1/runners/{runner_id}/tunnel"
    headers = [(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(), token.encode())] if token else []
    if owner is not None:
        headers.append((b"x-forwarded-email", owner.encode()))
    comm = ApplicationCommunicator(
        app,
        {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
            "subprotocols": [],
        },
    )
    await comm.send_input({"type": "websocket.connect"})
    assert (await comm.receive_output(timeout=budget(2.0)))["type"] == "websocket.accept"
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_frame(
                HelloFrame(
                    runner_version="test",
                    frame_protocol_version=1,
                    capabilities=[EVENT_INGEST_CAPABILITY],
                )
            ),
        }
    )
    ready = await comm.receive_output(timeout=budget(2.0))
    assert isinstance(decode_frame(ready["text"]), EventReadyFrame)
    return comm


async def _read_ack(comm: ApplicationCommunicator) -> EventAckFrame:
    # Runner recovery RPCs share this socket with event acknowledgements.
    for _ in range(10):
        frame = decode_frame((await comm.receive_output(timeout=budget(3.0)))["text"])
        if isinstance(frame, EventAckFrame):
            return frame
    raise AssertionError("server never acknowledged the event batch")


async def _close(comm: ApplicationCommunicator) -> None:
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    with contextlib.suppress(asyncio.TimeoutError):
        await comm.wait(timeout=budget(2.0))


@pytest.mark.parametrize("factory", [False, True])
async def test_lost_ack_replays_without_duplicate_item(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
    tmp_path,
) -> None:
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201
    session_id = created.json()["id"]
    token = "local-runner-token" if factory else None
    store = SqlAlchemyConversationStore(db_uri)
    assert store.set_runner_id(session_id, token_bound_runner_id(token) if token else _RUNNER_ID)
    if factory:
        artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
        app = create_app(
            conversation_store=store,
            agent_store=app.state.agent_store,
            file_store=SqlAlchemyFileStore(db_uri),
            artifact_store=artifact_store,
            agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
            runner_tunnel_tokens=frozenset({"remote-runner-token"}),
        )
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
        store.set_conversation_project(session_id, "a" * 32)

    dispatcher = RunnerEventDispatcher()
    first = await _connect(app, token)
    first_open = True
    second: ApplicationCommunicator | None = None
    posting: asyncio.Task[httpx.Response] | None = None
    try:

        async def first_send(text: str) -> None:
            await first.send_input({"type": "websocket.receive", "text": text})

        dispatcher.ready(first_send)
        async with TunnelEventClient(
            base_url="http://server",
            event_dispatcher=dispatcher,
            transport=httpx.MockTransport(lambda _: httpx.Response(599)),
        ) as forwarder:
            posting = asyncio.create_task(
                forwarder.post(f"/v1/sessions/{session_id}/events", json=_ITEM)
            )
            ack = await _read_ack(first)
            assert ack.applied == 1
            # Server committed the item; the connection dropped before the
            # runner received the acknowledgement.
            dispatcher.disconnected()
            await _close(first)
            first_open = False

            second = await _connect(app, token)

            async def second_send(text: str) -> None:
                assert second is not None
                await second.send_input({"type": "websocket.receive", "text": text})

            dispatcher.ready(second_send)
            replay_ack = await _read_ack(second)
            assert replay_ack.applied == 1
            dispatcher.acknowledge(replay_ack)
            response = await asyncio.wait_for(posting, timeout=budget(3.0))
            assert response.status_code == 202
    finally:
        dispatcher.disconnected()
        if posting is not None:
            if not posting.done():
                posting.cancel()
            await asyncio.gather(posting, return_exceptions=True)
        try:
            if second is not None:
                await _close(second)
        finally:
            if first_open:
                await _close(first)

    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert [item["content"][0]["text"] for item in items] == ["recovered after restart"]


@pytest.mark.parametrize("factory", [False, True])
async def test_events_from_a_runner_the_session_moved_off_are_dropped_and_acknowledged(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """A superseded runner's late item is acknowledged, so its forwarder posts no failure."""
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201
    session_id = created.json()["id"]
    # The session now belongs to a replacement runner; the tunnel below is the old one.
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, "runner-replacement")

    token = "superseded-runner" if factory else None
    if factory:
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
        SqlAlchemyConversationStore(db_uri).set_conversation_project(session_id, "a" * 32)
    dispatcher = RunnerEventDispatcher()
    comm = await _connect(app, token)
    posting: asyncio.Task[httpx.Response] | None = None
    try:

        async def send(text: str) -> None:
            await comm.send_input({"type": "websocket.receive", "text": text})

        dispatcher.ready(send)
        async with TunnelEventClient(
            base_url="http://server",
            event_dispatcher=dispatcher,
            transport=httpx.MockTransport(lambda _: httpx.Response(599)),
        ) as forwarder:
            posting = asyncio.create_task(
                forwarder.post(f"/v1/sessions/{session_id}/events", json=_ITEM)
            )
            ack = await _read_ack(comm)
            assert ack == EventAckFrame(ack.id, 1)
            dispatcher.acknowledge(ack)
            response = await asyncio.wait_for(posting, timeout=budget(3.0))
            assert response.status_code == 202
    finally:
        dispatcher.disconnected()
        if posting is not None:
            if not posting.done():
                posting.cancel()
            await asyncio.gather(posting, return_exceptions=True)
        await _close(comm)

    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert items == []


@pytest.mark.timeout(180)
async def test_numbered_items_survive_tunnel_disconnect_stages(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Queue before ready, disconnect mid-run, and lose an applied ACK under load."""
    agent = await create_test_agent(client)
    session_ids: list[str] = []
    store = SqlAlchemyConversationStore(db_uri)
    for _ in range(4):
        created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
        assert created.status_code == 201
        session_id = created.json()["id"]
        assert store.set_runner_id(session_id, _RUNNER_ID)
        session_ids.append(session_id)

    dispatcher = RunnerEventDispatcher()
    received_acks = 0

    async def produce(part: int) -> None:
        session_id = session_ids[part]
        for number in range(part * 250 + 1, (part + 1) * 250 + 1):
            event = {
                "type": "external_conversation_item",
                "data": {
                    "source_id": f"number-{number}",
                    "item_type": "message",
                    "response_id": f"response-{number}",
                    "item_data": {
                        "role": "assistant",
                        "agent": "claude-native-ui",
                        "content": [{"type": "output_text", "text": str(number)}],
                    },
                },
            }
            ack = await dispatcher.submit(session_id, [event])
            assert ack.applied == 1, f"number {number} was not accepted: {ack!r}"
            await asyncio.sleep(0.005)

    producers = [asyncio.create_task(produce(part)) for part in range(4)]
    await asyncio.sleep(0)
    assert dispatcher.has_pending  # Started before the first tunnel was ready.
    current: ApplicationCommunicator | None = None
    pump_task: asyncio.Task[None] | None = None

    async def connect_and_pump(stop_after: int | None = None, lose_ack: bool = False) -> None:
        nonlocal current, pump_task, received_acks
        current = await _connect(app)
        comm = current

        async def send(text: str) -> None:
            await comm.send_input({"type": "websocket.receive", "text": text})

        dispatcher.ready(send)

        async def pump() -> None:
            nonlocal received_acks
            while True:
                message = await comm.receive_output(timeout=budget(30.0))
                if message.get("type") != "websocket.send":
                    continue
                frame = decode_frame(message["text"])
                if not isinstance(frame, EventAckFrame):
                    continue  # Runner recovery RPCs also share the tunnel.
                if frame.applied != 1:
                    dispatcher.acknowledge(frame)
                    continue  # Busy responses do not advance the source.
                received_acks += 1
                if received_acks == stop_after:
                    if not lose_ack:
                        dispatcher.acknowledge(frame)
                    dispatcher.disconnected()
                    return
                dispatcher.acknowledge(frame)

        pump_task = asyncio.create_task(pump())
        if stop_after is not None:
            await asyncio.wait_for(pump_task, timeout=budget(120.0))
            await _close(comm)
            current = None
            pump_task = None

    try:
        await connect_and_pump(stop_after=400)
        await connect_and_pump(stop_after=700, lose_ack=True)
        await connect_and_pump()
        await asyncio.wait_for(asyncio.gather(*producers), timeout=budget(120.0))
    finally:
        dispatcher.disconnected()
        for producer in producers:
            if not producer.done():
                producer.cancel()
        await asyncio.gather(*producers, return_exceptions=True)
        if pump_task is not None:
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)
        if current is not None:
            await _close(current)

    numbers: list[int] = []
    for session_id in session_ids:
        items = await client.get(f"/v1/sessions/{session_id}/items", params={"limit": 1000})
        items.raise_for_status()
        numbers.extend(int(item["content"][0]["text"]) for item in items.json()["data"])
    assert len(numbers) == 1000
    assert sorted(numbers) == list(range(1, 1001))


@pytest.mark.parametrize("split_run", [False, True])
async def test_http_delta_runs_have_a_fixed_read_budget(
    auth_client: httpx.AsyncClient, db_uri: str, split_run: bool
) -> None:
    # Guard authorization fan-out across mixed deltas and non-delta boundaries.
    agent = await create_test_agent(auth_client)
    created = await auth_client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201
    session_id = created.json()["id"]
    path = f"/v1/sessions/{session_id}/events"
    kinds = [
        "external_output_text_delta",
        "external_output_reasoning_delta",
        "external_tool_output_delta",
    ]
    events = [
        {"type": kinds[i % 3], "data": {"delta": str(i), "call_id": "call-live"}} for i in range(9)
    ]
    # Warm the existing permission cache, whose cost is separate from session hydration.
    assert (await auth_client.post(path, json=events[0])).status_code == 202
    if split_run:
        events.insert(4, {"type": "external_session_interrupted", "data": {}})
    stream = session_stream.subscribe(session_id, ready_event={"type": "session.heartbeat"})
    await anext(stream)
    try:
        with recorded_statements(db_uri) as statements:
            response = await auth_client.post(path, json=events)
        assert response.status_code == 202, response.text
        assert response.json() == [{"queued": False}] * len(events)
        received = [await asyncio.wait_for(anext(stream), timeout=budget(3)) for _ in events]
        assert [event.get("delta") for event in received] == [
            event["data"].get("delta") for event in events
        ]
        selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        labels = [sql for sql in selects if "FROM conversation_labels" in sql]
        print(f"HTTP split={split_run}: {len(selects)} SELECTs, {len(labels)} label reads")
        assert len(selects) == (7 if split_run else 2)
        assert len(labels) == int(split_run)
    finally:
        await stream.aclose()
    assert (await auth_client.get(f"/v1/sessions/{session_id}/items")).json()["data"] == []


async def test_tunnel_delta_budget_rechecks_binding_on_the_next_batch(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    # Guard both per-delta query fan-out and stale authorization after runner reassignment.
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201
    session_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    comm = await _connect(app)
    await asyncio.sleep(0)
    # Finish empty-runner recovery before binding; its setup reads are not delta reads.
    await asyncio.wait_for(
        asyncio.gather(
            *[
                task
                for task in asyncio.all_tasks()
                if task.get_name() == f"tunnel-recovery:{_RUNNER_ID}"
            ]
        ),
        timeout=budget(3),
    )
    assert store.set_runner_id(session_id, _RUNNER_ID)
    stream = session_stream.subscribe(session_id, ready_event={"type": "session.heartbeat"})
    await anext(stream)
    events = [{"type": "external_output_text_delta", "data": {"delta": str(i)}} for i in range(10)]
    try:
        with recorded_statements(db_uri) as statements:
            await comm.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_frame(EventBatchFrame("first", session_id, events)),
                }
            )
            assert await _read_ack(comm) == EventAckFrame("first", 10)
        assert [
            (await asyncio.wait_for(anext(stream), timeout=budget(3)))["delta"] for _ in events
        ] == [str(i) for i in range(10)]
        selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        print(f"tunnel: {len(selects)} SELECTs")
        assert len(selects) == 2
        assert not any("FROM conversation_labels" in sql for sql in selects)
        assert store.replace_runner_id(
            session_id, "replacement-runner", expected_runner_id=_RUNNER_ID
        )
        await comm.send_input(
            {
                "type": "websocket.receive",
                "text": encode_frame(EventBatchFrame("late", session_id, events)),
            }
        )
        # Superseded runners receive an ACK but their late previews are discarded.
        assert await _read_ack(comm) == EventAckFrame("late", 10)
        session_stream.publish(session_id, {"type": "session.heartbeat"})
        assert await asyncio.wait_for(anext(stream), timeout=budget(3)) == {
            "type": "session.heartbeat"
        }
    finally:
        await stream.aclose()
        await _close(comm)


_BATCH_GATE = "runner_event_batch_authorization"
_RUNNING_STATUS = {"type": "external_session_status", "data": {"status": "running"}}
_USAGE = {
    "type": "external_session_usage",
    "data": {
        "input_tokens": 15,
        "output_tokens": 8,
        "model": "example-model",
        "context_window": 200000,
    },
}
_ITEM_TYPE = "external_conversation_item"
_STATUS_TYPE = "external_session_status"
# The tunnel's owner: a user other than the single-user identity, so its grants decide access.
_TUNNEL_OWNER = "runner-owner@example.com"


def _text_delta(index: int) -> dict[str, Any]:
    return {"type": "external_output_text_delta", "data": {"delta": str(index)}}


def _transcript_item(index: int) -> dict[str, Any]:
    return {
        "type": _ITEM_TYPE,
        "data": {
            "source_id": f"native-record-{index}",
            "item_type": "message",
            "response_id": "response-1",
            "item_data": {
                "role": "assistant",
                "agent": "claude-native-ui",
                "content": [{"type": "output_text", "text": f"item {index}"}],
            },
        },
    }


def _set_batch_gate(app: FastAPI, on: bool) -> None:
    """Set the batch gate that the next runner batch and status event read."""
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": _BATCH_GATE if on else ""}
    )


async def _bound_tunnel(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, *, owner: str | None = None
) -> tuple[str, ApplicationCommunicator]:
    """A session bound to the test runner, and that runner's tunnel connected as ``owner``."""
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201
    session_id = created.json()["id"]
    comm = await _connect(app, owner=owner)
    await asyncio.sleep(0)
    # Finish empty-runner recovery before binding; its setup reads are not batch reads.
    await asyncio.wait_for(
        asyncio.gather(
            *[
                task
                for task in asyncio.all_tasks()
                if task.get_name() == f"tunnel-recovery:{_RUNNER_ID}"
            ]
        ),
        timeout=budget(3),
    )
    assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
    return session_id, comm


async def _read_ack_answering_forwards(
    comm: ApplicationCommunicator, forwarded: list[str]
) -> EventAckFrame:
    """Return a batch's ack, answering the status forwards the runner receives meanwhile."""
    for _ in range(20):
        frame = decode_frame((await comm.receive_output(timeout=budget(5.0)))["text"])
        if isinstance(frame, EventAckFrame):
            return frame
        if isinstance(frame, RequestFrame):
            forwarded.append(frame.path)
            for reply in (ResponseHeadFrame(frame.id, 204), ResponseEndFrame(frame.id)):
                await comm.send_input({"type": "websocket.receive", "text": encode_frame(reply)})
    raise AssertionError("server never acknowledged the event batch")


async def _send_batch(
    comm: ApplicationCommunicator,
    batch_id: str,
    session_id: str,
    events: list[dict[str, Any]],
    forwarded: list[str],
) -> EventAckFrame:
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_frame(EventBatchFrame(batch_id, session_id, events)),
        }
    )
    return await _read_ack_answering_forwards(comm, forwarded)


def _count_type(events: list[dict[str, Any]], event_type: str) -> int:
    return sum(event["type"] == event_type for event in events)


def _count_access_checks(monkeypatch: pytest.MonkeyPatch, session_id: str) -> list[str]:
    """Record each edit-access check the permission store runs on the session."""
    checks: list[str] = []
    resolve_access = SqlAlchemyPermissionStore.resolve_access

    def counted(store: Any, user_id: str | None, conversation_id: str) -> Any:
        if conversation_id == session_id:
            checks.append(conversation_id)
        return resolve_access(store, user_id, conversation_id)

    monkeypatch.setattr(SqlAlchemyPermissionStore, "resolve_access", counted)
    return checks


async def _settle() -> None:
    """Let background work that a batch started, or an earlier test left, finish first."""
    await asyncio.sleep(0.2)


def _read_counts(statements: list[str]) -> tuple[int, int]:
    """SELECTs and label reads among the statements a block ran."""
    selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    return len(selects), sum("FROM conversation_labels" in sql for sql in selects)


# Caches are warmed with one batch of every event kind before a scenario is measured.
_WARM_EVENTS = [_transcript_item(-1), _text_delta(-1), _USAGE, _RUNNING_STATUS]

# Each scenario's events, then its (SELECTs, label reads, edit-access checks) with the gate
# off (today's reads) and on.
_READ_BUDGET_SCENARIOS: dict[
    str, tuple[list[dict[str, Any]], tuple[int, int, int], tuple[int, int, int]]
] = {
    "text deltas": ([_text_delta(i) for i in range(10)], (2, 0, 1), (2, 0, 1)),
    "transcript items": ([_transcript_item(i) for i in range(10)], (60, 30, 0), (33, 21, 0)),
    "deltas and usage": (
        [event for i in range(5) for event in (_text_delta(i), _USAGE)],
        (25, 5, 10),
        (25, 5, 1),
    ),
    "items and deltas": (
        [event for i in range(5) for event in (_transcript_item(i), _text_delta(i))],
        (40, 15, 5),
        (23, 12, 1),
    ),
    "status events": ([_RUNNING_STATUS] * 5, (40, 10, 5), (25, 5, 1)),
    "items then status": (
        [_transcript_item(0), _transcript_item(1), _transcript_item(2), _RUNNING_STATUS],
        (26, 11, 1),
        (17, 8, 1),
    ),
}


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("scenario", list(_READ_BUDGET_SCENARIOS))
async def test_runner_batch_has_a_fixed_read_budget(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    on: bool,
) -> None:
    # Guard the session reads, label reads and edit-access checks a runner batch costs. The
    # gate changes no ack, persisted item or status forward.
    events, off_budget, on_budget = _READ_BUDGET_SCENARIOS[scenario]
    session_id, comm = await _bound_tunnel(auth_app, auth_client, db_uri, owner=_TUNNEL_OWNER)
    auth_app.state.permission_store.grant(_TUNNEL_OWNER, session_id, LEVEL_EDIT)
    _set_batch_gate(auth_app, on)
    stream = session_stream.subscribe(session_id, ready_event={"type": "session.heartbeat"})
    await anext(stream)
    try:
        await _send_batch(comm, "warm", session_id, _WARM_EVENTS, [])
        checks = _count_access_checks(monkeypatch, session_id)
        forwarded: list[str] = []
        await _settle()
        with recorded_statements(db_uri) as statements:
            ack = await _send_batch(comm, "budget", session_id, events, forwarded)
            await _settle()
        assert ack == EventAckFrame("budget", len(events))
        selects, labels = _read_counts(statements)
        print(
            f"runner batch {scenario!r} gate={on}: {selects} SELECTs, {labels} label reads, "
            f"{len(checks)} access checks"
        )
        assert (selects, labels, len(checks)) == (on_budget if on else off_budget)
        assert forwarded == [f"/v1/sessions/{session_id}/events"] * _count_type(
            events, _STATUS_TYPE
        )
    finally:
        await stream.aclose()
        await _close(comm)
    items = (await auth_client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert len(items) == 1 + _count_type(events, _ITEM_TYPE)


@pytest.mark.parametrize("on", [False, True])
async def test_session_rebound_mid_batch_is_refused_from_its_next_read(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    on: bool,
) -> None:
    # Events that reuse the read taken before the move still apply. The move is seen by the
    # next event that reads the session, and by the next batch.
    session_id, comm = await _bound_tunnel(app, client, db_uri)
    _set_batch_gate(app, on)
    read = SqlAlchemyConversationStore.get_conversation
    moved = False

    def move_after_first_read(store: Any, conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        nonlocal moved
        conversation = read(store, conversation_id, *args, **kwargs)
        if conversation_id == session_id and not moved:
            moved = True
            store.replace_runner_id(
                session_id, "runner-replacement", expected_runner_id=_RUNNER_ID
            )
        return conversation

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", move_after_first_read)
    forwarded: list[str] = []
    try:
        ack = await _send_batch(
            comm,
            "moved",
            session_id,
            [_transcript_item(0), _transcript_item(1), _RUNNING_STATUS],
            forwarded,
        )
        assert ack == EventAckFrame("moved", 3)
        assert forwarded == []
        later = await _send_batch(comm, "later", session_id, [_transcript_item(2)], forwarded)
        assert later == EventAckFrame("later", 1)
    finally:
        await _close(comm)
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert len(items) == (2 if on else 1)


@pytest.mark.parametrize("on", [False, True])
async def test_revoked_grant_takes_effect_on_the_next_batch(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, on: bool
) -> None:
    session_id, comm = await _bound_tunnel(auth_app, auth_client, db_uri, owner=_TUNNEL_OWNER)
    permissions = auth_app.state.permission_store
    permissions.grant(_TUNNEL_OWNER, session_id, LEVEL_EDIT)
    _set_batch_gate(auth_app, on)
    forwarded: list[str] = []
    try:
        granted = await _send_batch(comm, "granted", session_id, [_text_delta(0)], forwarded)
        assert granted == EventAckFrame("granted", 1)
        assert permissions.revoke(_TUNNEL_OWNER, session_id)
        revoked = await _send_batch(
            comm, "revoked", session_id, [_text_delta(1), _text_delta(2)], forwarded
        )
    finally:
        await _close(comm)
    assert revoked.applied == 0
    assert revoked.error is not None


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("level", [LEVEL_READ, None])
async def test_owner_without_edit_access_is_refused_for_non_transcript_events(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, on: bool, level: int | None
) -> None:
    session_id, comm = await _bound_tunnel(auth_app, auth_client, db_uri, owner=_TUNNEL_OWNER)
    if level is not None:
        auth_app.state.permission_store.grant(_TUNNEL_OWNER, session_id, level)
    _set_batch_gate(auth_app, on)
    forwarded: list[str] = []
    try:
        # A bound runner may mirror the transcript without edit access, as upstream allows.
        mirrored = await _send_batch(
            comm, "mirror", session_id, [_transcript_item(0), _transcript_item(1)], forwarded
        )
        assert mirrored == EventAckFrame("mirror", 2)
        refused = await _send_batch(
            comm,
            "refused",
            session_id,
            [_transcript_item(2), _text_delta(0), _text_delta(1)],
            forwarded,
        )
    finally:
        await _close(comm)
    assert refused.applied == 1
    assert refused.error == ("forbidden" if level is not None else "not_found")


@pytest.mark.parametrize("on", [False, True])
async def test_events_from_a_runner_the_session_is_not_bound_to_are_discarded(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, on: bool
) -> None:
    session_id, comm = await _bound_tunnel(app, client, db_uri)
    assert SqlAlchemyConversationStore(db_uri).replace_runner_id(
        session_id, "runner-replacement", expected_runner_id=_RUNNER_ID
    )
    _set_batch_gate(app, on)
    forwarded: list[str] = []
    try:
        ack = await _send_batch(
            comm, "unbound", session_id, [_transcript_item(0), _text_delta(0)], forwarded
        )
    finally:
        await _close(comm)
    assert ack == EventAckFrame("unbound", 2)
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert items == []


class _FailingBatchGateFlags(FeatureFlags):
    def enabled(self, feature: Feature) -> bool:
        if feature is Feature.RUNNER_EVENT_BATCH_AUTHORIZATION:
            raise RuntimeError("feature source unavailable")
        return super().enabled(feature)


async def test_a_failing_batch_gate_falls_back_to_the_per_run_reads(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_id, comm = await _bound_tunnel(auth_app, auth_client, db_uri, owner=_TUNNEL_OWNER)
    auth_app.state.permission_store.grant(_TUNNEL_OWNER, session_id, LEVEL_EDIT)
    auth_app.state.feature_flags = _FailingBatchGateFlags()
    events = [_transcript_item(0), _transcript_item(1), _transcript_item(2), _RUNNING_STATUS]
    stream = session_stream.subscribe(session_id, ready_event={"type": "session.heartbeat"})
    await anext(stream)
    try:
        await _send_batch(comm, "warm", session_id, _WARM_EVENTS, [])
        checks = _count_access_checks(monkeypatch, session_id)
        await _settle()
        with caplog.at_level(logging.WARNING), recorded_statements(db_uri) as statements:
            ack = await _send_batch(comm, "failing", session_id, events, [])
            await _settle()
    finally:
        await stream.aclose()
        await _close(comm)
    assert ack == EventAckFrame("failing", len(events))
    selects, labels = _read_counts(statements)
    assert (selects, labels, len(checks)) == _READ_BUDGET_SCENARIOS["items then status"][1]
    assert "runner_event_batch_authorization gate failed" in caplog.text


@pytest.mark.parametrize("on", [False, True])
async def test_status_after_transcript_items_reads_the_position_they_advanced(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    on: bool,
) -> None:
    session_id, comm = await _bound_tunnel(app, client, db_uri)
    _set_batch_gate(app, on)
    read = SqlAlchemyConversationStore.get_conversation
    positions: list[int] = []

    def record_position(store: Any, conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        conversation = read(store, conversation_id, *args, **kwargs)
        if conversation_id == session_id and conversation is not None:
            positions.append(conversation.next_position)
        return conversation

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", record_position)
    try:
        ack = await _send_batch(
            comm,
            "advanced",
            session_id,
            [_transcript_item(0), _transcript_item(1), _RUNNING_STATUS],
            [],
        )
    finally:
        await _close(comm)
    assert ack == EventAckFrame("advanced", 3)
    final = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert final is not None
    assert positions[-1] == final.next_position


@pytest.mark.parametrize("on", [False, True])
async def test_status_forward_routes_with_the_session_it_authorized(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    on: bool,
) -> None:
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201
    session_id = created.json()["id"]
    routed: list[dict[str, Any]] = []

    async def get_runner_client(session: str, runner_router: Any, **kwargs: Any) -> None:
        routed.append(kwargs)

    monkeypatch.setattr(sessions_facade, "_get_runner_client", get_runner_client)
    _set_batch_gate(app, on)
    response = await client.post(f"/v1/sessions/{session_id}/events", json=_RUNNING_STATUS)
    assert response.status_code == 202, response.text
    [kwargs] = routed
    if on:
        assert kwargs["conversation"].id == session_id
    else:
        assert "conversation" not in kwargs
