"""Guard runner event delivery, replay, authorization and database query budgets."""

from __future__ import annotations

import asyncio
import contextlib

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
    decode_frame,
    encode_frame,
)
from omnigent.runtime import session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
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


async def _connect(app: FastAPI, token: str | None = None) -> ApplicationCommunicator:
    runner_id = token_bound_runner_id(token) if token else _RUNNER_ID
    path = f"/v1/runners/{runner_id}/tunnel"
    comm = ApplicationCommunicator(
        app,
        {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(), token.encode())]
            if token
            else [],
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
        # One binding read per delta run. The interruption also reads the session and labels.
        assert len(selects) == (4 if split_run else 1)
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
        assert len(selects) == 1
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
