"""The server persists a web user message under its client-minted stable id.

Persisting a send under its 32-hex ``stable_id`` makes the append idempotent on
retry and lets the client recognize its own send coming back when a network drop
swallowed the POST's acknowledgement. Adoption is limited to the send path:
seeded ``initial_items`` keep store-assigned ids.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from copy import deepcopy
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers

from omnigent.entities import NewConversationItem
from omnigent.entities.conversation import ConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._sessions.helpers import _stable_id_reuse_is_exact_retry
from omnigent.server.routes.sessions import _build_new_item
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_agent

_STABLE_ID = "0f" * 16  # 32 lowercase hex chars, the shape web clients mint
_TEXT = "summarize the deploy status"


def _user_message(stable_id: object = _STABLE_ID) -> dict[str, Any]:
    return {
        "role": "user",
        "content": [{"type": "input_text", "text": _TEXT}],
        "stable_id": stable_id,
    }


def test_build_new_item_adopts_web_send_stable_id_when_asked() -> None:
    """A user message's valid 32-hex ``stable_id`` becomes the item's stable id."""
    body = SessionEventInput(type="message", data=_user_message())

    item = _build_new_item(body, "resp_1", adopt_stable_id=True)

    assert item.stable_id == _STABLE_ID


@pytest.mark.parametrize(
    "data",
    [
        _user_message("abc123"),  # too short
        _user_message("0F" * 16),  # uppercase hex
        _user_message(42),  # not a string
        {
            "role": "assistant",
            "agent": "helper",
            "content": [{"type": "output_text", "text": "hello"}],
            "stable_id": _STABLE_ID,
        },
    ],
)
def test_build_new_item_ignores_unusable_stable_id(data: dict[str, Any]) -> None:
    """Anything but a user message's 32-hex id keeps the store-assigned id."""
    item = _build_new_item(
        SessionEventInput(type="message", data=data), "resp_1", adopt_stable_id=True
    )

    assert item.stable_id is None


def _persisted(text: str = _TEXT, created_by: str | None = "user_a") -> ConversationItem:
    """The item the store hands back when a send's stable id is already persisted."""
    message = _user_message()
    message["content"] = [{"type": "input_text", "text": text}]
    built = _build_new_item(
        SessionEventInput(type="message", data=message),
        "resp_0",
        created_by=created_by,
        adopt_stable_id=True,
    )
    return ConversationItem(
        id=_STABLE_ID,
        type=built.type,
        status="completed",
        response_id=built.response_id,
        created_at=1000,
        data=built.data,
        created_by=created_by,
        deduplicated=True,
    )


def _resend(text: str = _TEXT, created_by: str | None = "user_a") -> NewConversationItem:
    """The item built from a send that reuses the persisted stable id."""
    message = _user_message()
    message["content"] = [{"type": "input_text", "text": text}]
    return _build_new_item(
        SessionEventInput(type="message", data=message),
        "resp_1",
        created_by=created_by,
        adopt_stable_id=True,
    )


def test_stable_id_reuse_by_the_same_author_is_a_retry_only_when_the_body_matches() -> None:
    """An identical resend is the lost-ack retry; an edited one is a new message."""
    assert _stable_id_reuse_is_exact_retry(_persisted(), _resend()) is True
    assert _stable_id_reuse_is_exact_retry(_persisted(), _resend(f"{_TEXT}, but edited")) is False
    # Single-user mode: both sides carry no identity and still compare equal.
    assert _stable_id_reuse_is_exact_retry(_persisted(created_by=None), _resend(created_by=None))


def test_stable_id_reuse_by_another_author_is_refused() -> None:
    """A visible item id must never let someone else's prompt run under that item."""
    with pytest.raises(OmnigentError) as excinfo:
        _stable_id_reuse_is_exact_retry(
            _persisted(created_by="user_a"), _resend(created_by="user_b")
        )
    assert excinfo.value.code == ErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_saved_agent_retry_preserves_non_person_provenance(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    inputs = ManagedStartupInputs(store, HostRegistry())
    event = SessionEventInput(type="message", data=_user_message())
    saved = await inputs.enqueue(
        session_id,
        event,
        user_id="person@example.com",
        headers=Headers({ORCHESTRATION_SOURCE_HEADER: session_id}),
        first=False,
    )
    retried = await inputs.enqueue(
        session_id,
        event,
        user_id="person@example.com",
        headers=Headers(),
        first=False,
        user_authored=True,
    )
    assert retried.deduplicated and retried.id == saved.id
    assert not retried.data.startup_options.user_authored
    assert retried.data.startup_options.automatic is None
    event.data["startup_options"] = {"user_authored": True}
    assert not _build_new_item(event, "seed").data.startup_options.user_authored


def _stub_runner(
    monkeypatch: pytest.MonkeyPatch,
    forwarded: list[dict[str, Any]] | None = None,
    *,
    status: int = 202,
) -> httpx.AsyncClient:
    """Answer every forwarded turn with ``status``, recording each body in ``forwarded``."""

    def accept(request: httpx.Request) -> httpx.Response:
        if forwarded is not None:
            forwarded.append(json.loads(request.content))
        if status >= 400:
            return httpx.Response(status, json={"error": "no process manager"})
        return httpx.Response(status, json={"queued": True})

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(accept),
        base_url="http://runner",
    )

    async def get_runner_client(*_: Any, **__: Any) -> httpx.AsyncClient:
        return fake_runner

    monkeypatch.setattr("omnigent.server.routes.sessions._get_runner_client", get_runner_client)
    return fake_runner


@pytest.mark.asyncio
async def test_web_send_persists_under_its_stable_id_and_dedupes_a_retry(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through the store: the persisted item's id IS the stable id, once."""
    forwarded: list[dict[str, Any]] = []
    fake_runner = _stub_runner(monkeypatch, forwarded)
    try:
        agent = await create_test_agent(client)
        create = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
        assert create.status_code == 201, create.text
        session_id = create.json()["id"]
        payload = {"type": "message", "data": _user_message()}

        first = await client.post(f"/v1/sessions/{session_id}/events", json=payload)
        assert first.status_code == 202, first.text
        # A client whose acknowledgement was lost retries with the same stable id.
        retry = await client.post(f"/v1/sessions/{session_id}/events", json=payload)
        assert retry.status_code == 202, retry.text
    finally:
        await fake_runner.aclose()

    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert [it["id"] for it in items if it["type"] == "message"] == [_STABLE_ID]
    # The retry is the same send, so it is still dispatched (its first forward
    # may have died) -- against the one persisted item, never a second copy.
    turns = [turn for turn in forwarded if turn.get("type") == "message"]
    assert [turn["persisted_item_id"] for turn in turns] == [_STABLE_ID, _STABLE_ID]


@pytest.mark.asyncio
async def test_runner_rejected_send_stays_persisted_without_delivery_acknowledgement(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused forward keeps the item (persist-before-forward) but acknowledges nothing.

    The web client leans on this split: a persisted item proves delivery only for a
    send whose acknowledgement was lost, never for one the server answered with an
    error -- that draft stays in the composer until a live ``session.input.consumed``.
    """
    consumed: list[str] = []
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._publish_input_consumed",
        lambda _session_id, item, *_args, **_kwargs: consumed.append(item.id),
    )
    fake_runner = _stub_runner(monkeypatch, status=501)
    try:
        agent = await create_test_agent(client)
        create = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
        assert create.status_code == 201, create.text
        session_id = create.json()["id"]
        refused = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "message", "data": _user_message()},
        )
    finally:
        await fake_runner.aclose()

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == ErrorCode.RUNNER_UNAVAILABLE
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert [it["id"] for it in items if it["type"] == "message"] == [_STABLE_ID]
    assert consumed == []
    # The snapshot records the refusal against this very item, so a client whose
    # 503 was lost can tell its own refused send from another message's rejection.
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["status"] == "failed"
    assert snapshot["last_task_error"]["code"] == "runner_rejected_event"
    assert snapshot["last_task_error"]["item_id"] == _STABLE_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_turn", "first_origin", "retry_origin", "edited", "deduplicated"),
    [
        pytest.param("running", None, None, True, False, id="edited-while-running"),
        pytest.param("completed", None, None, True, False, id="edited-after-completion"),
        pytest.param("completed", None, "automation:x", False, True, id="automation-tag-added"),
        pytest.param("completed", "automation:x", None, False, True, id="automation-tag-removed"),
        pytest.param(
            "completed", "automation:x", "automation:x", False, True, id="same-automation"
        ),
        pytest.param(
            "completed", "automation:x", "automation:y", False, False, id="different-automation"
        ),
        pytest.param("completed", "loop", "automation:x", False, False, id="loop-to-automation"),
        pytest.param("completed", "automation:x", "loop", False, False, id="automation-to-loop"),
    ],
)
async def test_web_send_reusing_a_stable_id_deduplicates_only_matching_bodies(
    app: FastAPI,
    db_uri: str,
    previous_turn: str,
    first_origin: str | None,
    retry_origin: str | None,
    edited: bool,
    deduplicated: bool,
) -> None:
    """Real intake dedupes optional stamps but executes changed bodies under a fresh id."""
    from omnigent.runner import create_runner_app
    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
    from omnigent.server.routes import sessions
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.polling import poll_until_async
    from tests.runner.conftest import (
        _BlockingHarnessClient,
        _FakeProcessManager,
        _ordered_user_texts,
        _sse,
    )
    from tests.runner.test_routing import _FakeWebSocket

    class ExecutionHarness(_BlockingHarnessClient):
        def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
            context = super().stream(method, url, json=json, timeout=timeout)
            # The runner can append to its history later; capture what execution received.
            self.posted_bodies[-1] = deepcopy(json)
            return context

    gate = asyncio.Event()
    harness = ExecutionHarness(
        [
            _sse({"type": "response.created", "response": {"id": "resp_test"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_test"}}),
        ],
        gate,
    )
    forwarded: list[dict[str, Any]] = []
    retry_text = f"{_TEXT}, but edited" if edited else _TEXT
    expected_texts = [_TEXT] if deduplicated else [_TEXT, retry_text]
    async with AsyncExitStack() as clients:
        client = await clients.enter_async_context(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        )
        receiver = create_runner_app(
            server_client=client,
            process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        )
        transport = httpx.ASGITransport(app=receiver)

        class RunnerStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"type":"session.heartbeat"}\n\n'
                await asyncio.Future()

        async def wire(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/stream"):
                return httpx.Response(
                    200, stream=RunnerStream(), headers={"content-type": "text/event-stream"}
                )
            if request.method == "POST" and request.url.path.endswith("/events"):
                forwarded.append(json.loads(request.content))
            return await transport.handle_async_request(request)

        runner = await clients.enter_async_context(
            httpx.AsyncClient(transport=httpx.MockTransport(wire), base_url="http://runner")
        )
        app.state.runner_router._clients["test-runner"] = runner
        app.state.tunnel_registry.register(
            "test-runner",
            _FakeWebSocket(),
            HelloFrame(
                runner_version="test",
                frame_protocol_version=1,
                harnesses=["claude-sdk"],
                envs=["os_sandbox"],
                capabilities=[],
            ),
        )
        try:
            agent = await create_test_agent(client)
            create = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
            assert create.status_code == 201, create.text
            session_id = create.json()["id"]
            assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, "test-runner")
            events = f"/v1/sessions/{session_id}/events"
            first_data = {**_user_message(), "origin": first_origin}
            first = await client.post(events, json={"type": "message", "data": first_data})
            assert first.status_code == 202, first.text
            await asyncio.wait_for(harness.post_seen.wait(), timeout=10)
            if previous_turn == "completed":
                gate.set()
                await poll_until_async(lambda: session_id not in receiver.state.active_turns)
            retry_data = {
                **_user_message(),
                "origin": retry_origin,
                "content": [{"type": "input_text", "text": retry_text}],
            }
            resend = await client.post(events, json={"type": "message", "data": retry_data})
            assert resend.status_code == 202, resend.text
            gate.set()
            await poll_until_async(
                lambda: (
                    session_id not in receiver.state.active_turns
                    and not receiver.state.session_message_buffers.get(session_id)
                )
            )
            assert [
                _ordered_user_texts(body)[-1] for body in harness.posted_bodies
            ] == expected_texts
            items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
            messages = [it for it in items if it["type"] == "message" and it["role"] == "user"]
            assert [m["content"][0]["text"] for m in messages] == expected_texts
            assert messages[0]["id"] == _STABLE_ID
            if not deduplicated:
                assert messages[1]["id"] != _STABLE_ID
            turns = [turn for turn in forwarded if turn.get("type") == "message"]
            assert [turn["persisted_item_id"] for turn in turns] == [
                messages[0]["id"],
                messages[-1]["id"],
            ]
            for alias_only in (False, True):
                retry_body = dict(turns[-1])
                if alias_only:
                    retry_body.pop("persisted_item_id")
                retry = await runner.post(events, json=retry_body)
                assert retry.status_code == 202, retry.text
                assert retry.json()["status"] == "duplicate"
            assert len(harness.posted_bodies) == len(expected_texts)
        finally:
            gate.set()
            tasks = [
                task
                for task in receiver.state.active_turns.values()
                if isinstance(task, asyncio.Task)
            ]
            tasks.extend(handle.task for handle in list(sessions._runner_relay_tasks.values()))
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await app.state.runner_router.aclose()


@pytest.mark.asyncio
async def test_seeded_user_message_keeps_a_store_assigned_id(client: httpx.AsyncClient) -> None:
    """``initial_items`` are not a send: a client id there is not adopted."""
    agent = await create_test_agent(client)

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [{"type": "message", "data": _user_message()}],
        },
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]

    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    message_ids = [it["id"] for it in items if it["type"] == "message"]
    assert len(message_ids) == 1
    assert message_ids != [_STABLE_ID]
