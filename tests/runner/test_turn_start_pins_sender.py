"""A turn names the stored input that started it, once, when the runner starts it."""

import asyncio
from typing import Any

import pytest

from omnigent.runner import create_runner_app
from omnigent.runner.tool_dispatch import _TURN_ACTOR_LABEL
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient

_SESSION_ID = "b4f6a4f0f2f74d76a2e4c0c9a8e0f9ab"
_AGENT_ID = "965906f5d9fb596610dda599a80faaee"


class _RecordingServerClient(NullServerClient):
    """Server fake that keeps every PATCH body the runner sends."""

    def __init__(self) -> None:
        self.patches: list[tuple[str, dict[str, object]]] = []

    async def patch(self, url: str, **kwargs: object) -> NullServerClient._Response:
        self.patches.append((url, kwargs.get("json")))  # type: ignore[arg-type]
        return await super().patch(url, **kwargs)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("turn_input_id", "expected_patches"),
    [
        pytest.param(
            "item-alice",
            [{"labels": {_TURN_ACTOR_LABEL: "item-alice"}}],
            id="queued-input-named",
        ),
        # Idle forwards and sub-agent wakes name no input and must not touch the label.
        pytest.param(None, [], id="unnamed-turn-leaves-label"),
    ],
)
async def test_turn_start_names_the_stored_input_once(
    turn_input_id: str | None,
    expected_patches: list[dict[str, object]],
) -> None:
    turn_finished = asyncio.Event()
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-turn"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-turn"}}),
        ],
        stream_finished=turn_finished,
    )

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(
            spec_version=1,
            name="plain-agent",
            executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        )

    server_client = _RecordingServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=server_client,  # type: ignore[arg-type]
    )
    body: dict[str, object] = {
        "type": "message",
        "role": "user",
        "agent_id": _AGENT_ID,
        "model": "plain-agent",
        "content": [{"type": "input_text", "text": "hello"}],
        "harness": "runner-test-default",
    }
    if turn_input_id is not None:
        body["turn_input_id"] = turn_input_id
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID},
        )
        assert created.status_code == 201
        # Production forwards without ``stream=true``, so the turn runs in the background.
        response = await client.post(f"/v1/sessions/{_SESSION_ID}/events", json=body)
        assert response.status_code == 202
        await asyncio.wait_for(turn_finished.wait(), timeout=10)

    actor_patches = [
        payload
        for url, payload in server_client.patches
        if url.endswith(f"/v1/sessions/{_SESSION_ID}")
        and isinstance(payload, dict)
        and _TURN_ACTOR_LABEL in (payload.get("labels") or {})
    ]
    assert actor_patches == expected_patches


class _GatedHarnessClient(_ScriptedHarnessClient):
    """Holds every streamed turn until *gate* is set, so later messages queue behind it."""

    def __init__(self, sse_frames: list[str], gate: asyncio.Event) -> None:
        super().__init__(sse_frames)
        self._gate = gate

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        """Return a stream context that waits on the gate before its frames arrive."""
        inner = super().stream(method, url, json=json, timeout=timeout)
        gate = self._gate

        class _GatedStreamCtx:
            status_code = 200

            async def __aenter__(self) -> Any:
                await gate.wait()
                return await inner.__aenter__()

            async def __aexit__(self, *exc: Any) -> None:
                return await inner.__aexit__(*exc)

        return _GatedStreamCtx()


@pytest.mark.asyncio
async def test_queued_turn_names_its_own_input() -> None:
    """A message queued behind a running turn names its own stored input when it starts."""
    gate = asyncio.Event()
    harness = _GatedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-turn"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-turn"}}),
        ],
        gate,
    )

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(
            spec_version=1,
            name="plain-agent",
            executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        )

    server_client = _RecordingServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=server_client,  # type: ignore[arg-type]
    )

    def message(text: str, input_id: str | None) -> dict[str, object]:
        body: dict[str, object] = {
            "type": "message",
            "role": "user",
            "agent_id": _AGENT_ID,
            "model": "plain-agent",
            "content": [{"type": "input_text", "text": text}],
            "harness": "runner-test-default",
        }
        if input_id is not None:
            body["turn_input_id"] = input_id
        return body

    def pinned_inputs() -> list[object]:
        return [
            payload["labels"][_TURN_ACTOR_LABEL]  # type: ignore[index]
            for url, payload in server_client.patches
            if url.endswith(f"/v1/sessions/{_SESSION_ID}")
            and isinstance(payload, dict)
            and _TURN_ACTOR_LABEL in (payload.get("labels") or {})
        ]

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
        )
        assert created.status_code == 201
        first = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("first", None)
        )
        assert first.status_code == 202
        queued = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("second", "item-bob")
        )
        assert queued.status_code == 202
        later = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("third", "item-carol")
        )
        assert later.status_code == 202
        # A sender-less system input queued last must not hide the last sender's input.
        system = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("sub-agent result", None)
        )
        assert system.status_code == 202
        gate.set()
        await poll_until_async(lambda: len(pinned_inputs()) == 1)

    assert pinned_inputs() == ["item-carol"]


class _FailingLabelServerClient(_RecordingServerClient):
    """Server fake that refuses every label PATCH, as a server without the pin would."""

    async def patch(self, url: str, **kwargs: object) -> object:
        self.patches.append((url, kwargs.get("json")))  # type: ignore[arg-type]

        class _Refused:
            status_code = 500
            text = "label write refused"

        return _Refused()


@pytest.mark.asyncio
async def test_queued_turn_does_not_start_when_its_pin_fails() -> None:
    """A queued turn whose sender cannot be recorded never runs under the previous sender."""
    gate = asyncio.Event()
    harness = _GatedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-turn"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-turn"}}),
        ],
        gate,
    )

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(
            spec_version=1,
            name="plain-agent",
            executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        )

    server_client = _FailingLabelServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=server_client,  # type: ignore[arg-type]
    )

    def message(text: str, input_id: str | None) -> dict[str, object]:
        body: dict[str, object] = {
            "type": "message",
            "role": "user",
            "agent_id": _AGENT_ID,
            "model": "plain-agent",
            "content": [{"type": "input_text", "text": text}],
            "harness": "runner-test-default",
        }
        if input_id is not None:
            body["turn_input_id"] = input_id
        return body

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
        )
        assert created.status_code == 201
        first = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("first", None)
        )
        assert first.status_code == 202
        queued = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("second", "item-bob")
        )
        assert queued.status_code == 202
        gate.set()
        await poll_until_async(lambda: len(server_client.patches) == 1)
        await asyncio.sleep(0.2)

    assert len(harness.posted_bodies) == 1


class _PreVersionPinServerClient(_RecordingServerClient):
    """Server fake answering as a server from before the pin: it refuses the label with 400."""

    async def patch(self, url: str, **kwargs: object) -> object:
        self.patches.append((url, kwargs.get("json")))  # type: ignore[arg-type]

        class _Refused:
            status_code = 400
            text = (
                '{"error":{"code":"invalid_input","message":"label \'omnigent.turn_actor\' '
                'is server-internal and cannot be set by clients"}}'
            )

        return _Refused()


@pytest.mark.asyncio
async def test_queued_turn_does_not_run_when_the_server_refuses_its_pin() -> None:
    """A named queued turn never runs when its pin is refused, whatever the server."""
    gate = asyncio.Event()
    harness = _GatedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-turn"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-turn"}}),
        ],
        gate,
    )

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(
            spec_version=1,
            name="plain-agent",
            executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        )

    server_client = _PreVersionPinServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=server_client,  # type: ignore[arg-type]
    )

    def message(text: str, input_id: str | None) -> dict[str, object]:
        body: dict[str, object] = {
            "type": "message",
            "role": "user",
            "agent_id": _AGENT_ID,
            "model": "plain-agent",
            "content": [{"type": "input_text", "text": text}],
            "harness": "runner-test-default",
        }
        if input_id is not None:
            body["turn_input_id"] = input_id
        return body

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
        )
        assert created.status_code == 201
        first = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("first", None)
        )
        assert first.status_code == 202
        queued = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("second", "item-bob")
        )
        assert queued.status_code == 202
        gate.set()
        await poll_until_async(lambda: len(server_client.patches) == 1)
        await asyncio.sleep(2)

    # The refused pin is not retried, and the queued turn never streams.
    assert len(server_client.patches) == 1
    assert len(harness.posted_bodies) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queued", "expected_inputs"),
    [
        pytest.param(
            [
                ("second", "turn_input_id", "item-bob"),
                ("sub-agent", "turn_input_unattributed_id", "item-sys"),
            ],
            ["item-bob"],
            id="human-then-system-keeps-the-human",
        ),
        pytest.param(
            [("sub-agent", "turn_input_unattributed_id", "item-sys")],
            ["item-sys"],
            id="system-alone-names-its-own-input",
        ),
    ],
)
async def test_merged_turn_names_the_last_human_input(
    queued: list[tuple[str, str, str]], expected_inputs: list[str]
) -> None:
    """A merged turn keeps the last human sender; a sender-less turn of its own names itself."""
    gate = asyncio.Event()
    harness = _GatedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-turn"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-turn"}}),
        ],
        gate,
    )

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(
            spec_version=1,
            name="plain-agent",
            executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        )

    server_client = _RecordingServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=server_client,  # type: ignore[arg-type]
    )

    def message(text: str, field: str | None, input_id: str | None) -> dict[str, object]:
        body: dict[str, object] = {
            "type": "message",
            "role": "user",
            "agent_id": _AGENT_ID,
            "model": "plain-agent",
            "content": [{"type": "input_text", "text": text}],
            "harness": "runner-test-default",
        }
        if field is not None and input_id is not None:
            body[field] = input_id
        return body

    def pinned_inputs() -> list[object]:
        return [
            payload["labels"][_TURN_ACTOR_LABEL]  # type: ignore[index]
            for url, payload in server_client.patches
            if url.endswith(f"/v1/sessions/{_SESSION_ID}")
            and isinstance(payload, dict)
            and _TURN_ACTOR_LABEL in (payload.get("labels") or {})
        ]

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
        )
        assert created.status_code == 201
        first = await client.post(
            f"/v1/sessions/{_SESSION_ID}/events", json=message("first", None, None)
        )
        assert first.status_code == 202
        for text, field, input_id in queued:
            queued_post = await client.post(
                f"/v1/sessions/{_SESSION_ID}/events", json=message(text, field, input_id)
            )
            assert queued_post.status_code == 202
        gate.set()
        await poll_until_async(lambda: len(pinned_inputs()) == len(expected_inputs))
        await asyncio.sleep(0.2)

    assert pinned_inputs() == expected_inputs
