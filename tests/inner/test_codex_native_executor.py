"""Tests for the native Codex TUI executor bridge."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import json
import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosedError, InvalidMessage

import omnigent.inner.codex_native_executor as codex_native_executor
from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
from omnigent.harnesses.codex_native.bridge import (
    CODEX_APP_SERVER_STOPPED,
    CODEX_STARTUP_PENDING_CODE,
    CodexNativeBridgeState,
    CodexSteeredInput,
    acknowledge_steered_input,
    clear_active_turn_id_if_matches,
    clear_bridge_startup_error,
    clear_bridge_state,
    end_startup_pending,
    read_bridge_state,
    read_codex_config_effort,
    read_codex_config_model,
    record_app_server_stopped,
    take_steered_inputs,
    update_active_turn_id,
    write_bridge_startup_error,
    write_bridge_startup_timeout,
    write_bridge_state,
)
from omnigent.harnesses.codex_native.shell_input import native_shell_authorization
from omnigent.inner.codex_native_executor import CodexNativeExecutor
from omnigent.inner.executor import (
    ExecutorConfig,
    ExecutorError,
    ExecutorWait,
    InjectionDeliveryAmbiguous,
    NativeTurnAcceptance,
    TextChunk,
    TurnComplete,
)
from omnigent.inner.native_attachments import attachment_cache_dir
from omnigent.native.input_diagnostics import input_delivery_scope
from tests.harnesses.codex_native.forwarder._support import _deliver_to_parent, _RecordingClient

# A 1x1 transparent PNG, base64-encoded — a real decodable image small
# enough to embed, used to prove image blocks are materialized to disk
# rather than inlined as text.
_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
)
_PNG_DATA_URI = f"data:image/png;base64,{_PNG_B64}"


class _FakeCodexNativeClient:
    """
    Fake Codex app-server client for native executor tests.

    Accepts both call shapes ``client_for_transport`` produces — a
    positional unix ``socket_path`` Path or a ``ws_url`` keyword — so
    tests can drive either transport. ``created`` records
    ``(socket_path, ws_url, client_name)`` per construction so a test
    can assert which transport branch the executor took.

    :param socket_path: Unix app-server socket path, e.g.
        ``Path("/tmp/app-server.sock")``. ``None`` for ws transports.
    :param ws_url: Loopback WebSocket URL, e.g.
        ``"ws://127.0.0.1:9876"``. ``None`` for unix transports.
    :param client_name: JSON-RPC client name, e.g.
        ``"omnigent-codex-native"``.
    """

    requests: list[tuple[str, dict[str, Any]]] = []
    created: list[tuple[Path | None, str | None, str]] = []
    next_turn = 1
    native_active_turn_id: str | None = None

    def __init__(
        self,
        socket_path: Path | None = None,
        *,
        ws_url: str | None = None,
        client_name: str = "omnigent",
    ) -> None:
        """
        Initialize one fake client connection.

        :param socket_path: Unix app-server socket path, or ``None``.
        :param ws_url: Loopback WebSocket URL, or ``None``.
        :param client_name: JSON-RPC client name.
        """
        self.socket_path = socket_path
        self.ws_url = ws_url
        self.client_name = client_name
        self.connected = False
        self.closed = False
        type(self).created.append((socket_path, ws_url, client_name))

    async def connect(self) -> None:
        """
        Mark this fake client as connected.

        :returns: None.
        """
        self.connected = True

    async def close(self) -> None:
        """
        Mark this fake client as closed.

        :returns: None.
        """
        self.closed = True

    def discard_transport(self) -> None:
        """The failed fake connection is no longer usable before cleanup/reconnect."""
        self.connected = False

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """
        Capture a Codex JSON-RPC request and return a canned response.

        :param method: JSON-RPC method, e.g. ``"turn/start"``.
        :param params: JSON-RPC params.
        :returns: Codex-shaped response payload.
        """
        type(self).requests.append((method, params))
        if method == "model/list":
            return {"result": {"data": [], "nextCursor": None}}
        if method == "turn/start":
            turn_id = f"turn_{type(self).next_turn}"
            type(self).next_turn += 1
            return {"result": {"turn": {"id": turn_id}}}
        if method == "turn/steer":
            if params["input"] == []:
                active_turn = type(self).native_active_turn_id
                expected_turn = params["expectedTurnId"]
                message = (
                    f"expected active turn id `{expected_turn}` but found `{active_turn}`"
                    if active_turn is not None
                    else "no active turn to steer"
                )
                raise CodexAppServerResponseError({"code": -32600, "message": message})
            return {"result": {"turnId": "turn_steered"}}
        return {"result": {}}

    async def iter_events(self) -> Any:
        """
        Fail if the executor waits on Codex terminal notifications.

        The native executor is only an injection bridge. The
        separate forwarder owns Codex status and transcript events.

        :returns: Async iterator that raises on first consumption.
        """
        raise AssertionError("native executor must not wait for Codex turn events")
        yield {}


def _collect_turn_events(
    executor: CodexNativeExecutor, text: str, *, shell_authorized: bool = False
) -> list[Any]:
    """
    Run one native executor turn and collect its events.

    :param executor: Native Codex executor under test.
    :param text: User text to send, e.g. ``"hello"``.
    :param shell_authorized: Whether the test's trusted delivery authorizes this shell body.
    :returns: Events yielded by :meth:`CodexNativeExecutor.run_turn`.
    """

    async def run() -> list[Any]:
        """
        Collect the async turn iterator.

        :returns: Events yielded by the turn.
        """
        command = codex_native_executor._shell_command_from_content(text)
        with native_shell_authorization(command if shell_authorized else None):
            return [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": [{"type": "input_text", "text": text}]}],
                    [],
                    "",
                )
            ]

    return asyncio.run(run())


@pytest.mark.asyncio
async def test_side_command_attachment_is_undelivered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _FakeCodexNativeClient.requests = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "/side explain this"},
                        {"type": "input_image", "image_url": _PNG_DATA_URI},
                    ],
                }
            ],
            [],
            "",
        )
    ]
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert "attachments" in error.message
    assert error.undelivered is True
    assert error.preserve_session is True
    assert _FakeCodexNativeClient.requests == []
    assert codex_native_executor.side_chat.peek_side_chat_requests(tmp_path) == []


@pytest.fixture
def draining_client(monkeypatch: pytest.MonkeyPatch):
    # The external RPC peer is scripted; the executor and bridge files stay real.
    class _DrainingClient(_FakeCodexNativeClient):
        requests = []
        created = []
        next_turn = 1
        connections = 0
        closes = 0
        accepted_inputs: list[object] = []
        delivery_errors: list[BaseException] = [
            CodexAppServerResponseError(
                {"code": -32600, "message": "Server is draining; retry after reconnecting"}
            )
        ]
        connect_errors: list[BaseException | None] = []
        on_reconnect: Callable[[], None] | None = None
        on_refusal: Callable[[], None] | None = None

        async def connect(self) -> None:
            type(self).connections += 1
            if type(self).connections > 1 and type(self).on_reconnect is not None:
                type(self).on_reconnect()
            if type(self).connect_errors:
                error = type(self).connect_errors.pop(0)
                if error is not None:
                    raise error
            await super().connect()

        async def close(self) -> None:
            type(self).closes += 1
            await super().close()

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method in {"turn/start", "turn/steer"} and type(self).delivery_errors:
                error = type(self).delivery_errors.pop(0)
                if isinstance(error, _ReplyLost):
                    await super().request(method, params)
                    type(self).accepted_inputs.append(params["input"])
                else:
                    type(self).requests.append((method, params))
                if type(self).on_refusal is not None:
                    type(self).on_refusal()
                raise error
            result = await super().request(method, params)
            if method in {"turn/start", "turn/steer"}:
                type(self).accepted_inputs.append(params["input"])
            return result

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _DrainingClient
    )
    return _DrainingClient


class _ReplyLost(ConnectionResetError):
    """Codex accepted the request, then the connection dropped before its reply."""


def _compact_steer_refusal() -> CodexAppServerResponseError:
    return CodexAppServerResponseError(
        {
            "code": -32600,
            "message": "cannot steer a compact turn",
            "data": {"codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "compact"}}},
        }
    )


@pytest.mark.parametrize("next_turn_id", [None, "turn_new"], ids=["completed", "superseded"])
@pytest.mark.parametrize("live_injection", [False, True], ids=["run-turn", "live-steer"])
async def test_compact_steer_waits_for_settlement_before_delivering_once(
    draining_client,
    next_turn_id: str | None,
    live_injection: bool,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    state = read_bridge_state(tmp_path)
    assert state is not None
    refused = asyncio.Event()
    draining_client.delivery_errors = [_compact_steer_refusal()]
    draining_client.on_refusal = refused.set
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def send():
        if live_injection:
            return await executor.enqueue_session_message("main", "queued input")
        return [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "queued input"}], [], ""
            )
        ]

    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)
    with input_delivery_scope({"input_stable_id": "a" * 32}, response_id="resp_delivery"):
        delivery = asyncio.create_task(send())
    try:
        await asyncio.wait_for(refused.wait(), 2)
        await asyncio.sleep(0)
        assert not delivery.done(), "a temporary compaction refusal must keep the input pending"
        assert len(draining_client.requests) == 1
        write_bridge_state(tmp_path, replace(state, active_turn_id=next_turn_id))
        result = await asyncio.wait_for(delivery, 2)
        if live_injection:
            assert result is True
        else:
            assert [type(event) for event in result] == [TurnComplete]
    finally:
        delivery.cancel()
        await asyncio.gather(delivery, return_exceptions=True)

    assert draining_client.accepted_inputs == [[{"type": "text", "text": "queued input"}]]
    assert [method for method, _params in draining_client.requests] == [
        "turn/steer",
        "turn/start" if next_turn_id is None else "turn/steer",
    ]
    if next_turn_id is not None:
        assert draining_client.requests[-1][1]["expectedTurnId"] == next_turn_id
    assert draining_client.connections == 1
    records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None)
        in {"codex_native_compaction_wait", "codex_native_delivery_finished"}
    ]
    assert [record.attributes["outcome"] for record in records] == [
        "rpc_rejected_compacting",
        "waiting",
        "settled",
        "rpc_accepted",
    ]
    assert all(record.attributes["input_stable_id"] == "a" * 32 for record in records)
    assert all(record.attributes["response_id"] == "resp_delivery" for record in records)
    assert all("queued input" not in repr(record.attributes) for record in records)


def test_compact_steer_timeout_keeps_input_undelivered_and_bridge_turn(
    draining_client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    draining_client.delivery_errors = [_compact_steer_refusal()]
    monkeypatch.setattr(
        codex_native_executor, "_COMPACTION_WAIT_TIMEOUT_SECONDS", 0.01, raising=False
    )

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "queued input")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert failure.code == "codex_compacting"
    assert len(draining_client.requests) == 1
    assert draining_client.accepted_inputs == []
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_compact"


@pytest.mark.parametrize("live_injection", [False, True], ids=["run-turn", "live-steer"])
@pytest.mark.parametrize(
    ("settlement", "after_seconds"),
    [
        ("completed", 70.0),
        ("superseded", 150.0),
        ("session_id", 75.0),
        ("thread_id", 75.0),
        ("socket_path", 75.0),
        ("codex_home", 75.0),
        ("missing", 75.0),
        ("cancelled", 75.0),
        ("never", 240.0),
    ],
)
async def test_compact_steer_retains_input_past_one_minute(
    draining_client,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    live_injection: bool,
    settlement: str,
    after_seconds: float,
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    original = read_bridge_state(tmp_path)
    assert original is not None
    draining_client.delivery_errors = [_compact_steer_refusal()]
    elapsed_seconds = 0.0

    async def advance_compaction(seconds: float) -> None:
        nonlocal elapsed_seconds
        elapsed_seconds += seconds
        if elapsed_seconds >= after_seconds:
            if settlement == "cancelled":
                raise asyncio.CancelledError
            if settlement == "missing":
                (tmp_path / "state.json").unlink()
            elif settlement in {"completed", "superseded"}:
                write_bridge_state(
                    tmp_path,
                    replace(
                        original,
                        active_turn_id=None if settlement == "completed" else "turn_new",
                    ),
                )
            elif settlement != "never":
                write_bridge_state(
                    tmp_path, replace(original, **{settlement: "replacement"}, active_turn_id=None)
                )
        await asyncio.sleep(0)

    # Advance only the executor's clock; the real test loop and RPC peer remain intact.
    executor_asyncio = SimpleNamespace(**vars(asyncio))
    executor_asyncio.sleep = advance_compaction
    executor_asyncio.get_running_loop = lambda: SimpleNamespace(time=lambda: elapsed_seconds)
    monkeypatch.setattr(codex_native_executor, "asyncio", executor_asyncio)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def send():
        if live_injection:
            return await executor.enqueue_session_message("main", "queued input")
        return [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "queued input"}], [], ""
            )
        ]

    if settlement == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await send()
    else:
        result = await send()
        delivered = settlement in {"completed", "superseded"}
        if live_injection:
            assert result is delivered
        elif delivered:
            assert [type(event) for event in result] == [TurnComplete]
        else:
            [failure] = result
            assert isinstance(failure, ExecutorError)
            assert failure.undelivered is True
            assert failure.preserve_session is True
            if settlement == "never":
                assert failure.code == "codex_compacting"
            else:
                assert "changed" in failure.message

    assert elapsed_seconds == after_seconds
    assert draining_client.closes == 1
    delivered = settlement in {"completed", "superseded"}
    assert draining_client.accepted_inputs == (
        [[{"type": "text", "text": "queued input"}]] if delivered else []
    )
    assert len(draining_client.requests) == (2 if delivered else 1)
    if settlement == "completed":
        assert draining_client.requests[-1][0] == "turn/start"
    elif settlement == "superseded":
        assert draining_client.requests[-1][1]["expectedTurnId"] == "turn_new"
    elif settlement in {"never", "cancelled"}:
        assert read_bridge_state(tmp_path) == original
    elif settlement == "missing":
        assert read_bridge_state(tmp_path) is None
    else:
        current = read_bridge_state(tmp_path)
        assert current is not None and getattr(current, settlement) == "replacement"


@pytest.mark.parametrize(
    "changed_field", ["session_id", "thread_id", "socket_path", "codex_home", "missing"]
)
@pytest.mark.parametrize(
    ("delivery", "change_stage"),
    [
        ("start", "connect"),
        ("steer", "connect"),
        ("live-steer", "connect"),
        ("start", "thread/settings/update"),
        ("start", "model/list"),
    ],
)
async def test_delivery_does_not_submit_after_bridge_binding_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_field: str,
    delivery: str,
    change_stage: str,
) -> None:
    """Connection and settings awaits can outlive the owned session binding."""
    _seed_bridge(tmp_path, active_turn_id=None if delivery == "start" else "turn_existing")
    original = read_bridge_state(tmp_path)
    assert original is not None
    replacement = (
        None
        if changed_field == "missing"
        else replace(original, **{changed_field: "replacement"}, active_turn_id="turn_new")
    )

    def change_binding() -> None:
        if replacement is None:
            (tmp_path / "state.json").unlink()
        else:
            write_bridge_state(tmp_path, replacement)

    class RotatingClient(_FakeCodexNativeClient):
        requests = []
        created = []

        async def connect(self) -> None:
            await super().connect()
            if change_stage == "connect":
                change_binding()

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            response = await super().request(method, params)
            if method == change_stage:
                change_binding()
            return response

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", RotatingClient
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    if delivery == "live-steer":
        assert await executor.enqueue_session_message("main", "keep this input") is False
    else:
        config = (
            ExecutorConfig(
                model="example-model",
                extra={"reasoning_effort": "low"} if change_stage == "model/list" else {},
            )
            if change_stage != "connect"
            else None
        )
        [failure] = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "keep this input"}], [], "", config
            )
        ]
        assert isinstance(failure, ExecutorError)
        assert failure.undelivered is True
        assert failure.preserve_session is True
        assert "changed" in failure.message
    assert all(method not in {"turn/start", "turn/steer"} for method, _ in RotatingClient.requests)
    assert read_bridge_state(tmp_path) == replacement


@pytest.mark.parametrize("changed_field", ["session_id", "thread_id", "socket_path", "missing"])
def test_compact_steer_never_resends_after_bridge_owner_change(
    draining_client, changed_field: str, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    state = read_bridge_state(tmp_path)
    assert state is not None
    draining_client.delivery_errors = [_compact_steer_refusal()]

    def rotate_bridge() -> None:
        if changed_field == "missing":
            (tmp_path / "state.json").unlink()
        else:
            write_bridge_state(
                tmp_path, replace(state, active_turn_id=None, **{changed_field: "replacement"})
            )

    draining_client.on_refusal = rotate_bridge

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "queued input")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert "changed" in failure.message
    assert len(draining_client.requests) == 1
    assert draining_client.accepted_inputs == []


async def test_compact_steer_wait_cancellation_propagates_without_resubmission(
    draining_client, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    refused = asyncio.Event()
    draining_client.delivery_errors = [_compact_steer_refusal()]
    draining_client.on_refusal = refused.set
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    delivery = asyncio.create_task(executor.enqueue_session_message("main", "queued input"))
    try:
        await asyncio.wait_for(refused.wait(), 2)
        await asyncio.sleep(0)
        assert not delivery.done()
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delivery
    finally:
        delivery.cancel()
        await asyncio.gather(delivery, return_exceptions=True)
    assert len(draining_client.requests) == 1
    assert draining_client.closes == 1


@pytest.mark.parametrize("reply_lost", [True, False], ids=["reply-lost", "refused-again"])
@pytest.mark.parametrize("live_injection", [False, True], ids=["run-turn", "live-steer"])
async def test_compact_steer_second_submission_failure_is_bounded(
    draining_client, reply_lost: bool, live_injection: bool, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    state = read_bridge_state(tmp_path)
    assert state is not None
    second = _ReplyLost("reply lost") if reply_lost else _compact_steer_refusal()
    draining_client.delivery_errors = [_compact_steer_refusal(), second]
    draining_client.on_refusal = lambda: write_bridge_state(
        tmp_path, replace(state, active_turn_id="turn_new")
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    if live_injection and reply_lost:
        # The runner must not resend input Codex may already hold.
        with pytest.raises(InjectionDeliveryAmbiguous):
            await executor.enqueue_session_message("main", "queued input")
    elif live_injection:
        assert await executor.enqueue_session_message("main", "queued input") is False
    else:
        [failure] = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "queued input"}], [], ""
            )
        ]
        assert isinstance(failure, ExecutorError)
        assert failure.undelivered is not reply_lost

    assert len(draining_client.requests) == 2
    assert draining_client.accepted_inputs == (
        [[{"type": "text", "text": "queued input"}]] if reply_lost else []
    )


class _OneInjectionCtx:
    """Turn context that hands the adapter one live injection and records what it emits."""

    def __init__(self, injection: Any) -> None:
        self._injection: Any = injection
        self.emitted: list[Any] = []
        self.response_id = "resp_injection"
        self.session_id = "session_injection"
        self.cancelled = asyncio.Event()

    async def next_injection(self, timeout: float | None = None) -> Any:
        del timeout
        if self._injection is None:
            await asyncio.sleep(3600)
        injection, self._injection = self._injection, None
        return injection

    def emit(self, event: Any) -> None:
        self.emitted.append(event)


async def test_live_resubmission_with_lost_reply_is_consumed_not_resent(
    draining_client, tmp_path: Path
) -> None:
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent

    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    state = read_bridge_state(tmp_path)
    assert state is not None
    draining_client.delivery_errors = [_compact_steer_refusal(), _ReplyLost("reply lost")]
    draining_client.on_refusal = lambda: write_bridge_state(
        tmp_path, replace(state, active_turn_id="turn_new")
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="main")
    ctx = _OneInjectionCtx(
        CreateResponseRequest(model="m", input="queued input", injection_id="inj_compact")
    )

    watcher = asyncio.create_task(adapter._watch_injections(ctx, executor))  # type: ignore[arg-type]
    try:
        for _ in range(200):
            if ctx.emitted:
                break
            await asyncio.sleep(0.01)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)

    # The consumed marker makes the runner drop its buffered copy instead of resending it.
    assert [type(event) for event in ctx.emitted] == [InjectionConsumedEvent]
    assert ctx.emitted[0].injection_id == "inj_compact"
    assert draining_client.accepted_inputs == [[{"type": "text", "text": "queued input"}]]


@pytest.mark.parametrize(
    ("active_turn_id", "live_injection"),
    [(None, False), ("turn_existing", False), ("turn_existing", True)],
    ids=["start", "steer", "live-steer"],
)
def test_draining_delivery_reconnects_and_accepts_input_once(
    draining_client,
    active_turn_id: str | None,
    live_injection: bool,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)

    with input_delivery_scope({"input_stable_id": "a" * 32}):
        if live_injection:
            assert asyncio.run(executor.enqueue_session_message("main", "synthetic input"))
        else:
            events = _collect_turn_events(executor, "synthetic input")
            assert [type(event) for event in events] == [TurnComplete]

    assert draining_client.accepted_inputs == [[{"type": "text", "text": "synthetic input"}]]
    assert draining_client.connections == 2
    assert draining_client.closes == 2
    assert len(draining_client.requests) == 2
    assert draining_client.requests[0] == draining_client.requests[1]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == ("turn_steered" if active_turn_id else "turn_1")
    outcomes = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_native_delivery_finished"
    ]
    assert [attrs["outcome"] for attrs in outcomes] == ["rpc_rejected_draining", "rpc_accepted"]
    assert len({attrs["native_rpc_attempt_id"] for attrs in outcomes}) == 2
    assert all(attrs["input_stable_id"] == "a" * 32 for attrs in outcomes)
    assert all(
        "synthetic input" not in repr(getattr(record, "attributes", {}))
        for record in caplog.records
    )


@pytest.mark.parametrize("live_injection", [False, True], ids=["run-turn", "live-steer"])
def test_accepted_steer_keeps_unchanged_state_when_disk_is_full(
    draining_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_injection: bool
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_steered")
    before = read_bridge_state(tmp_path)
    draining_client.delivery_errors = []

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge.tempfile.mkstemp", disk_full)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    if live_injection:
        assert asyncio.run(executor.enqueue_session_message("main", "synthetic input"))
    else:
        assert [type(event) for event in _collect_turn_events(executor, "synthetic input")] == [
            TurnComplete
        ]

    assert draining_client.accepted_inputs == [[{"type": "text", "text": "synthetic input"}]]
    assert len(draining_client.requests) == 1
    assert draining_client.requests[0][0] == "turn/steer"
    assert read_bridge_state(tmp_path) == before


@pytest.mark.parametrize("stage", ["initialize", "delivery"])
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["start", "steer"])
def test_draining_app_server_that_stops_unreplaced_keeps_input_undelivered(
    draining_client,
    stage: str,
    active_turn_id: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    monkeypatch.setattr(codex_native_executor, "_CODEX_DRAIN_REPLACEMENT_WAIT_SECONDS", 0.0)
    drain = draining_client.delivery_errors[0]
    if stage == "initialize":
        draining_client.delivery_errors = []
        draining_client.connect_errors = [drain, ConnectionRefusedError()]
    else:
        draining_client.delivery_errors = [drain, drain]
        draining_client.connect_errors = [None, None, ConnectionRefusedError()]
    record_app_server_stopped(tmp_path)

    *held, failure = _collect_turn_events(
        CodexNativeExecutor(bridge_dir=tmp_path), "keep this input"
    )

    assert all(isinstance(event, ExecutorWait) for event in held)
    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert failure.code == CODEX_APP_SERVER_STOPPED.code
    assert draining_client.accepted_inputs == []
    assert len(draining_client.requests) == (0 if stage == "initialize" else 2)
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == active_turn_id


@pytest.mark.parametrize("replacement", ["accepts", "refuses"])
@pytest.mark.parametrize("stage", ["initialize", "delivery"])
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["start", "steer"])
async def test_draining_refusal_holds_input_for_the_replacement_app_server(
    draining_client,
    replacement: str,
    stage: str,
    active_turn_id: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    drained = read_bridge_state(tmp_path)
    assert drained is not None
    drain = draining_client.delivery_errors[0]
    monkeypatch.setattr(codex_native_executor, "_BRIDGE_STATE_SLOW_POLL_SECONDS", 0.01)
    if stage == "initialize":
        draining_client.delivery_errors = []
        draining_client.connect_errors = [drain]
    else:
        draining_client.delivery_errors = [drain, drain]
    if replacement == "refuses":
        draining_client.delivery_errors += [drain, drain]
    replacement_socket = str(tmp_path / "replacement.sock")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    events = []
    async for event in executor.run_turn(
        [{"role": "user", "content": [{"type": "input_text", "text": "keep this input"}]}], [], ""
    ):
        if len(events) == 2:
            # Codex finished its active turn and exited.
            record_app_server_stopped(tmp_path)
        if len(events) == 4:
            # The runner's relaunch clears the stopped server's state before starting another.
            clear_bridge_state(tmp_path)
        if len(events) == 6:
            write_bridge_state(
                tmp_path, replace(drained, socket_path=replacement_socket, active_turn_id=None)
            )
        events.append(event)

    *held, outcome = events
    assert len(held) > 6
    assert all(isinstance(event, ExecutorWait) for event in held)
    assert draining_client.created[-1][0] == Path(replacement_socket)
    assert draining_client.requests[-1][0] == "turn/start"
    if replacement == "accepts":
        assert isinstance(outcome, TurnComplete)
        assert draining_client.accepted_inputs == [[{"type": "text", "text": "keep this input"}]]
    else:
        assert isinstance(outcome, ExecutorError)
        assert outcome.undelivered is True
        assert outcome.code == CODEX_APP_SERVER_STOPPED.code
        assert draining_client.accepted_inputs == []


def _drain_hold_clock(
    monkeypatch: pytest.MonkeyPatch, steps: dict[float, Callable[[], None]]
) -> Callable[[], float]:
    """Advance only the executor's clock, running each step once its time is reached."""
    elapsed_seconds = 0.0

    async def advance(seconds: float) -> None:
        nonlocal elapsed_seconds
        elapsed_seconds += seconds
        for due in sorted(at for at in steps if at <= elapsed_seconds):
            steps.pop(due)()
        assert elapsed_seconds < 600, "the drain hold outlived its deadline"
        await asyncio.sleep(0)

    executor_asyncio = SimpleNamespace(**vars(asyncio))
    executor_asyncio.sleep = advance
    executor_asyncio.get_running_loop = lambda: SimpleNamespace(time=lambda: elapsed_seconds)
    monkeypatch.setattr(codex_native_executor, "asyncio", executor_asyncio)
    return lambda: elapsed_seconds


@pytest.mark.parametrize(
    ("replacement", "ended_at"),
    [("stalls", 61.0), ("stalls-with-budget", 126.0), ("launch-ends", 12.0)],
)
async def test_drain_hold_deadline_runs_from_the_stop_through_replacement_startup(
    draining_client,
    replacement: str,
    ended_at: float,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_existing")
    draining_client.connect_errors = [draining_client.delivery_errors[0]]
    draining_client.delivery_errors = []

    def relaunch() -> None:
        clear_bridge_state(tmp_path)
        write_bridge_startup_error(
            tmp_path, "Codex is still starting.", code=CODEX_STARTUP_PENDING_CODE
        )
        if replacement == "stalls-with-budget":
            write_bridge_startup_timeout(tmp_path, 120.0)

    steps = {1.0: lambda: record_app_server_stopped(tmp_path), 10.0: relaunch}
    if replacement == "launch-ends":
        steps[12.0] = lambda: end_startup_pending(tmp_path)
    clock = _drain_hold_clock(monkeypatch, steps)

    *held, failure = [
        event
        async for event in CodexNativeExecutor(bridge_dir=tmp_path).run_turn(
            [{"role": "user", "content": "keep this input"}], [], ""
        )
    ]

    # One deadline from the stop: 60s, or the relaunch's advertised 120s plus grace.
    assert clock() == ended_at
    assert all(isinstance(event, ExecutorWait) for event in held)
    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert failure.code == CODEX_APP_SERVER_STOPPED.code
    assert draining_client.connections == 1
    assert draining_client.accepted_inputs == []


async def test_stop_during_drain_hold_never_delivers_the_held_input(
    draining_client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Stop that lands as the replacement becomes ready ends the turn before it is sent."""
    _seed_bridge(tmp_path, active_turn_id="turn_existing")
    drained = read_bridge_state(tmp_path)
    assert drained is not None
    draining_client.connect_errors = [draining_client.delivery_errors[0]]
    draining_client.delivery_errors = []
    stopped = False

    def replacement_ready_and_stop() -> None:
        nonlocal stopped
        write_bridge_state(
            tmp_path,
            replace(drained, socket_path=str(tmp_path / "replacement.sock"), active_turn_id=None),
        )
        stopped = True

    _drain_hold_clock(
        monkeypatch,
        {
            1.0: lambda: record_app_server_stopped(tmp_path),
            5.0: lambda: clear_bridge_state(tmp_path),
            8.0: replacement_ready_and_stop,
        },
    )
    turn = CodexNativeExecutor(bridge_dir=tmp_path).run_turn(
        [{"role": "user", "content": "keep this input"}], [], ""
    )
    events = []
    async for event in turn:
        events.append(event)
        if stopped:
            break
    await turn.aclose()

    assert events and all(isinstance(event, ExecutorWait) for event in events)
    assert draining_client.connections == 1
    assert draining_client.accepted_inputs == []


_PROJECT_CONFIG_REFUSAL = (
    "failed to load configuration: Failed to read project hooks config file "
    "/workspace/project/.codex/config.toml: Not a directory (os error 20)"
)


@pytest.mark.parametrize(
    ("rpc_code", "data", "message", "failure_code"),
    [
        (
            -32600,
            {"type": "modelProviderMismatch", "currentModelProvider": "gateway"},
            "provider unavailable",
            "codex_provider_changed",
        ),
        (
            -32600,
            {"type": "modelProviderNotConfigured", "modelProvider": "previous"},
            "provider unavailable",
            "codex_provider_changed",
        ),
        (
            -32600,
            {
                "type": "modelProviderPolicyConflict",
                "modelProvider": "previous",
                "requiredModelProvider": "gateway",
            },
            "provider not allowed",
            "codex_provider_changed",
        ),
        (-32600, {"type": "modelProviderMismatch"}, "provider unavailable", None),
        (
            -32600,
            {"type": "anotherError", "currentModelProvider": "gateway"},
            "provider unavailable",
            None,
        ),
        (
            -32603,
            {"type": "modelProviderMismatch", "currentModelProvider": "gateway"},
            "provider unavailable",
            None,
        ),
        (-32600, {}, _PROJECT_CONFIG_REFUSAL, "codex_project_config_invalid"),
        (-32603, {}, _PROJECT_CONFIG_REFUSAL, None),
        (-32600, {}, "other failure: " + _PROJECT_CONFIG_REFUSAL, None),
        (
            -32600,
            {},
            _PROJECT_CONFIG_REFUSAL.replace("Not a directory (os error 20)", "permission denied"),
            None,
        ),
        (
            -32600,
            {},
            _PROJECT_CONFIG_REFUSAL.replace("/.codex/config.toml", "/unrelated.toml"),
            None,
        ),
    ],
    ids=[
        "mismatch",
        "missing-provider",
        "policy-conflict",
        "missing-detail",
        "unrelated-type",
        "internal-error",
        "project-config",
        "config-internal-error",
        "config-quoted-error",
        "config-other-cause",
        "config-other-path",
    ],
)
@pytest.mark.parametrize(
    ("active_turn_id", "refusal_stage"),
    [(None, "turn_input"), ("turn_existing", "turn_input"), (None, "settings_update")],
    ids=["start", "steer", "settings"],
)
def test_configuration_refusal_retains_input_without_changing_routing(
    draining_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rpc_code: int,
    data: dict[str, str],
    message: str,
    failure_code: str | None,
    active_turn_id: str | None,
    refusal_stage: str,
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    before = read_bridge_state(tmp_path)
    error = CodexAppServerResponseError({"code": rpc_code, "message": message, "data": data})
    draining_client.delivery_errors = [error]

    if refusal_stage == "settings_update":
        request = draining_client.request

        async def reject_settings(self, method, params):
            if method == "thread/settings/update":
                draining_client.requests.append((method, params))
                raise error
            return await request(self, method, params)

        monkeypatch.setattr(draining_client, "request", reject_settings)

        async def run():
            return [
                event
                async for event in CodexNativeExecutor(bridge_dir=tmp_path).run_turn(
                    [{"role": "user", "content": "keep this input"}],
                    [],
                    "",
                    ExecutorConfig(model="model-new"),
                )
            ]

        [failure] = asyncio.run(run())
    else:
        [failure] = _collect_turn_events(
            CodexNativeExecutor(bridge_dir=tmp_path), "keep this input"
        )

    expected_code = failure_code or (
        "codex_settings_update_failed" if refusal_stage == "settings_update" else None
    )

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is (expected_code is not None)
    assert failure.preserve_session is (expected_code is not None)
    assert failure.retryable is False
    assert failure.code == expected_code
    if failure_code is not None:
        assert failure.remediation is not None
        if failure_code == "codex_provider_changed":
            assert "provider" in failure.remediation
            assert "restart" in failure.remediation.lower()
        else:
            assert ".codex" in failure.remediation
            assert "directory" in failure.remediation
    assert draining_client.accepted_inputs == []
    assert draining_client.connections == draining_client.closes == 1
    assert [method for method, _ in draining_client.requests] == [
        "thread/settings/update"
        if refusal_stage == "settings_update"
        else "turn/steer"
        if active_turn_id
        else "turn/start"
    ]
    assert read_bridge_state(tmp_path) == before


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ConnectionResetError("reply lost"), id="ambiguous-socket-loss"),
        pytest.param(
            CodexAppServerResponseError({"code": -32603, "message": "failed to submit input"}),
            id="unrelated-rpc-error",
        ),
    ],
)
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["start", "steer"])
def test_error_after_draining_retry_stays_ambiguous(
    draining_client, error: BaseException, active_turn_id: str | None, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    draining_client.delivery_errors.append(error)

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "do not duplicate")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is False
    assert failure.code == (
        "codex_delivery_unconfirmed" if isinstance(error, ConnectionResetError) else None
    )
    assert failure.preserve_session is isinstance(error, ConnectionResetError)
    assert failure.retryable is False
    assert draining_client.connections == 2
    assert len(draining_client.requests) == 2
    assert draining_client.accepted_inputs == []


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            CodexAppServerResponseError(
                {"code": -32603, "message": "Server is draining; retry after reconnecting"}
            ),
            id="different-rpc-code",
        ),
        pytest.param(
            CodexAppServerResponseError({"code": -32600, "message": "Server is draining"}),
            id="different-rpc-message",
        ),
        pytest.param(
            RuntimeError("Server is draining; retry after reconnecting"), id="unstructured-error"
        ),
    ],
)
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["start", "steer"])
def test_similar_draining_errors_are_not_retried(
    draining_client, error: BaseException, active_turn_id: str | None, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    draining_client.delivery_errors = [error]

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "do not duplicate")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is False
    assert draining_client.connections == 1
    assert len(draining_client.requests) == 1
    assert draining_client.accepted_inputs == []


@pytest.mark.parametrize(
    ("data", "expected_message"),
    [
        pytest.param(
            {"input_error_code": "input_too_large", "max_chars": 1048576, "actual_chars": 1271319},
            "This message is too long for Codex (1,271,319 characters; the limit is "
            "1,048,576), so it was not delivered.",
            id="with-sizes",
        ),
        pytest.param(
            {"input_error_code": "input_too_large"},
            "This message is too long for Codex, so it was not delivered.",
            id="without-sizes",
        ),
    ],
)
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["start", "steer"])
def test_input_too_large_refusal_is_undelivered(
    draining_client,
    data: dict[str, object],
    expected_message: str,
    active_turn_id: str | None,
    tmp_path: Path,
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    draining_client.delivery_errors = [
        CodexAppServerResponseError(
            {
                "code": -32602,
                "message": "Input exceeds the maximum length of 1048576 characters.",
                "data": data,
            }
        )
    ]

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "huge paste")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert failure.preserve_session is True
    assert failure.code == "codex_input_too_large"
    assert failure.message == expected_message
    assert len(draining_client.requests) == 1
    assert draining_client.accepted_inputs == []
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == active_turn_id


def test_other_invalid_params_error_is_not_undelivered(draining_client, tmp_path: Path) -> None:
    _seed_bridge(tmp_path)
    draining_client.delivery_errors = [
        CodexAppServerResponseError(
            {"code": -32602, "message": "invalid params", "data": {"input_error_code": "other"}}
        )
    ]

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is False
    assert failure.code is None


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ConnectionRefusedError("server stopped"), id="refused-connection"),
        pytest.param(RuntimeError("initialize rejected"), id="initialize-error"),
    ],
)
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["start", "steer"])
def test_draining_reconnect_failure_preserves_input(
    draining_client, error: BaseException, active_turn_id: str | None, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    draining_client.connect_errors = [None, error]

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "keep this input")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert failure.code == CODEX_APP_SERVER_STOPPED.code
    assert draining_client.connections == 2
    assert draining_client.closes == 2
    assert len(draining_client.requests) == 1
    assert draining_client.accepted_inputs == []


@pytest.mark.parametrize("changed_field", ["session_id", "thread_id", "socket_path", "missing"])
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["start", "steer"])
def test_draining_reconnect_does_not_resend_after_bridge_change(
    draining_client, active_turn_id: str | None, changed_field: str, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    state = read_bridge_state(tmp_path)
    assert state is not None

    def rotate_bridge() -> None:
        if changed_field == "missing":
            (tmp_path / "state.json").unlink()
        else:
            write_bridge_state(tmp_path, replace(state, **{changed_field: "replacement"}))

    draining_client.on_reconnect = rotate_bridge

    [failure] = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "keep this input")

    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert "changed" in failure.message
    assert draining_client.connections == 2
    assert len(draining_client.requests) == 1
    assert draining_client.accepted_inputs == []


def test_initialize_draining_returns_live_steer_to_the_runner(
    draining_client, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_existing")
    draining_client.connect_errors = [draining_client.delivery_errors[0]]
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    assert asyncio.run(executor.enqueue_session_message("main", "keep this input")) is False
    assert draining_client.connections == 1
    assert draining_client.closes == 1
    assert draining_client.requests == []
    assert draining_client.accepted_inputs == []


def test_cancellation_during_draining_reconnect_propagates_and_closes_client(
    draining_client, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path)
    draining_client.connect_errors = [None, asyncio.CancelledError()]

    with pytest.raises(asyncio.CancelledError):
        _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "keep this input")

    assert draining_client.connections == 2
    assert draining_client.closes == 2
    assert len(draining_client.requests) == 1
    assert draining_client.accepted_inputs == []


@pytest.mark.parametrize("new_turn_id", [None, "turn_new"], ids=["completed", "superseded"])
@pytest.mark.parametrize("live_injection", [False, True], ids=["run-turn", "live-steer"])
def test_draining_retry_preserves_stale_steer_recovery(
    draining_client, new_turn_id: str | None, live_injection: bool, tmp_path: Path
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_old")
    state = read_bridge_state(tmp_path)
    assert state is not None
    draining_client.on_reconnect = lambda: write_bridge_state(
        tmp_path, replace(state, active_turn_id=new_turn_id)
    )
    message = (
        "no active turn to steer"
        if new_turn_id is None
        else "expected active turn id `turn_old` but found `turn_new`"
    )
    draining_client.delivery_errors.append(
        CodexAppServerResponseError({"code": -32600, "message": message})
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    if live_injection:
        assert asyncio.run(executor.enqueue_session_message("main", "synthetic input"))
    else:
        events = _collect_turn_events(executor, "synthetic input")
        assert [type(event) for event in events] == [TurnComplete]

    assert draining_client.accepted_inputs == [[{"type": "text", "text": "synthetic input"}]]
    assert [method for method, _params in draining_client.requests] == [
        "turn/steer",
        "turn/steer",
        "turn/start" if new_turn_id is None else "turn/steer",
    ]
    if new_turn_id is not None:
        assert draining_client.requests[-1][1]["expectedTurnId"] == new_turn_id
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == ("turn_1" if new_turn_id is None else "turn_steered")


@pytest.mark.parametrize(
    ("active_turn_id", "refusal_kind"),
    [(None, "draining"), ("turn_existing", "draining"), ("turn_compact", "compacting")],
    ids=["start-draining", "steer-draining", "steer-compacting"],
)
async def test_native_refusal_recovers_with_real_client(
    active_turn_id: str | None, refusal_kind: str, tmp_path: Path
) -> None:
    """Exercise the executor and real RPC client against a rejecting network peer."""
    connections = 0
    requests: list[tuple[int, dict[str, Any]]] = []
    accepted_inputs: list[object] = []

    async def handle(websocket: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        connection_number = connections
        async for raw in websocket:
            request = json.loads(raw)
            if "id" not in request:
                continue
            response: dict[str, Any] = {"id": request["id"], "result": {}}
            if request["method"] in {"turn/start", "turn/steer"}:
                requests.append((connection_number, request))
                if len(requests) == 1:
                    response = {
                        "id": request["id"],
                        "error": _compact_steer_refusal().error
                        if refusal_kind == "compacting"
                        else {
                            "code": -32600,
                            "message": "Server is draining; retry after reconnecting",
                        },
                    }
                    if refusal_kind == "compacting":
                        current = read_bridge_state(tmp_path)
                        assert current is not None
                        write_bridge_state(tmp_path, replace(current, active_turn_id=None))
                else:
                    accepted_inputs.append(request["params"]["input"])
                    response["result"] = (
                        {"turn": {"id": "turn_accepted"}}
                        if request["method"] == "turn/start"
                        else {"turnId": "turn_accepted"}
                    )
            await websocket.send(json.dumps(response))

    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        _seed_bridge(tmp_path, active_turn_id=active_turn_id)
        state = read_bridge_state(tmp_path)
        assert state is not None
        write_bridge_state(tmp_path, replace(state, socket_path=f"ws://127.0.0.1:{port}"))
        executor = CodexNativeExecutor(bridge_dir=tmp_path)
        async with asyncio.timeout(5):
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "synthetic input"}], [], ""
                )
            ]

    assert [type(event) for event in events] == [TurnComplete]
    assert connections == (1 if refusal_kind == "compacting" else 2)
    assert [number for number, _request in requests] == [
        1,
        1 if refusal_kind == "compacting" else 2,
    ]
    if refusal_kind == "compacting":
        assert [request["method"] for _number, request in requests] == ["turn/steer", "turn/start"]
    else:
        assert requests[0][1]["params"] == requests[1][1]["params"]
    assert accepted_inputs == [[{"type": "text", "text": "synthetic input"}]]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == "turn_accepted"
    assert isinstance(events[0], TurnComplete)
    assert events[0].native_acceptance == NativeTurnAcceptance(
        session_id=state.session_id,
        thread_id=state.thread_id,
        response_id="codex_turn_accepted",
    )


@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"])
@pytest.mark.parametrize(
    "rpc_reply",
    [
        None,
        {},
        {"result": {"turn": {"id": ""}, "turnId": ""}},
        {"result": {"turn": {"id": 7}, "turnId": 7}},
        {"result": []},
    ],
    ids=["turn-id", "missing-result", "empty-id", "invalid-id", "invalid-result"],
)
def test_codex_delivery_records_input_and_accepted_native_turn(
    active_turn_id: str | None,
    rpc_reply: dict[str, Any] | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1

    class _DeliveryReplyClient(_FakeCodexNativeClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            reply = await super().request(method, params)
            if method in {"turn/start", "turn/steer"} and rpc_reply is not None:
                return rpc_reply
            return reply

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _DeliveryReplyClient
    )
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)
    identity = {
        "input_stable_id": "a" * 32,
        "pending_id": "pending_" + "b" * 32,
        "delivery_attempt_id": "c" * 32,
        "input_enqueued_at_ms": 12345,
    }
    with input_delivery_scope(identity, response_id="resp_delivery"):
        events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "private prompt")
    assert isinstance(events[0], TurnComplete)
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "codex_native_delivery_finished"
    ]
    attrs = record.attributes
    assert {key: attrs[key] for key in identity} == identity
    assert attrs["response_id"] == "resp_delivery"
    assert attrs["stage"] == ("turn_steer" if active_turn_id else "turn_start")
    state = read_bridge_state(tmp_path)
    assert state is not None
    if rpc_reply is None:
        assert attrs["native_turn_id"] == ("turn_steered" if active_turn_id else "turn_1")
        assert attrs["outcome"] == "rpc_accepted"
        assert state.active_turn_id == attrs["native_turn_id"]
        assert events[0].native_acceptance == NativeTurnAcceptance(
            session_id=state.session_id,
            thread_id=state.thread_id,
            response_id=f"codex_{attrs['native_turn_id']}",
        )
    else:
        assert attrs["native_turn_id"] is None
        assert attrs["outcome"] == "rpc_accepted_missing_turn_id"
        assert state.active_turn_id == active_turn_id
        assert events[0].native_acceptance is None
        if active_turn_id is not None:
            # An unacknowledged steer leaves no record to deliver again.
            take_steered_inputs(tmp_path, active_turn_id, interrupted=True)
            assert not acknowledge_steered_input(tmp_path, "c" * 32, active_turn_id)
    assert "private prompt" not in json.dumps(attrs)


@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"])
def test_accepted_codex_steer_is_kept_until_its_turn_ends(
    active_turn_id: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An interrupt drops unread steers, so each accepted steer keeps a ``turn/start`` copy."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _FakeCodexNativeClient
    )
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    identity = {
        "input_stable_id": "a" * 32,
        "pending_id": "pending_" + "b" * 32,
        "delivery_attempt_id": "c" * 32,
        "input_enqueued_at_ms": 12345,
    }
    with input_delivery_scope(identity, response_id="resp_delivery"):
        _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "change of plan")

    [(method, params)] = [
        request
        for request in _FakeCodexNativeClient.requests
        if request[0] in {"turn/start", "turn/steer"}
    ]
    assert params["clientUserMessageId"] == "c" * 32
    if active_turn_id is None:
        assert method == "turn/start"
        assert take_steered_inputs(tmp_path, "turn_1", interrupted=True) == []
        return
    assert method == "turn/steer"
    assert take_steered_inputs(tmp_path, "turn_steered", interrupted=True) == [
        CodexSteeredInput(
            turn_id="turn_steered",
            client_message_id="c" * 32,
            turn_start_params={
                "threadId": "thread_123",
                "input": params["input"],
                "environments": [{"environmentId": "local", "cwd": str(Path.cwd())}],
                "clientUserMessageId": "c" * 32,
            },
        )
    ]


def test_web_started_codex_turn_returns_without_waiting_for_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A web-started Codex turn returns after app-server accepts it.

    The terminal forwarder mirrors Codex completion/status events.
    Waiting for those events inside the harness turn can leave the
    runner permanently active after the first web message, so later
    web messages never reach the local Codex TUI as new dispatches.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    # Patch at the source so the executor's client_for_transport builds
    # the fake for either transport (ws:// or unix path).
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
            cwd=str(tmp_path),
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)
    events = _collect_turn_events(executor, "first")
    state = read_bridge_state(tmp_path)

    assert [type(event) for event in events] == [TurnComplete]
    assert state is not None
    assert state.active_turn_id == "turn_1"
    assert not any(
        getattr(record, "event_name", None)
        in {"codex_native_delivery_attempt", "codex_native_delivery_finished"}
        for record in caplog.records
    )
    assert _FakeCodexNativeClient.requests == [
        (
            "turn/start",
            {
                "threadId": "thread_123",
                "input": [{"type": "text", "text": "first"}],
                "environments": [{"environmentId": "local", "cwd": str(tmp_path)}],
            },
        )
    ]


@pytest.mark.parametrize(
    ("active_turn_id", "live_injection"),
    [(None, False), ("turn_existing", False), ("turn_existing", True)],
    ids=["idle", "active-turn", "live-queue"],
)
def test_goal_command_sets_goal_before_submitting_objective(
    active_turn_id: str | None,
    live_injection: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A standalone ``/goal`` command activates the goal before work starts."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=active_turn_id,
            cwd=str(tmp_path),
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    command = "  /goal Finish the implementation and tests  "
    if live_injection:
        assert not asyncio.run(executor.enqueue_session_message("main", command))
        assert _FakeCodexNativeClient.requests == []
        assert _FakeCodexNativeClient.created == []
    events = _collect_turn_events(executor, command)
    assert [type(event) for event in events] == [TurnComplete]
    turn_params = {
        "threadId": "thread_123",
        "input": [{"type": "text", "text": "Finish the implementation and tests"}],
        **(
            {"expectedTurnId": active_turn_id}
            if active_turn_id
            else {"environments": [{"environmentId": "local", "cwd": str(tmp_path)}]}
        ),
    }
    assert _FakeCodexNativeClient.requests == [
        (
            "thread/goal/set",
            {
                "threadId": "thread_123",
                "objective": "Finish the implementation and tests",
            },
        ),
        (
            "turn/steer" if active_turn_id else "turn/start",
            turn_params,
        ),
    ]


@pytest.mark.parametrize("goal_failure", ["refused", "reply-lost", "unanswered"])
@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["idle", "active-turn"])
async def test_failed_goal_command_does_not_deliver_input_or_interrupt_native_work(
    goal_failure: str,
    active_turn_id: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failed goal request leaves its objective unsent and native work intact."""
    request_cancelled = False

    class _GoalFailingClient(_FakeCodexNativeClient):
        requests = []
        created = []

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal request_cancelled
            response = await super().request(method, params)
            if method == "thread/goal/set":
                if goal_failure == "unanswered":
                    try:
                        await asyncio.Future()
                    finally:
                        request_cancelled = True
                if goal_failure == "reply-lost":
                    raise ConnectionResetError("goal response lost")
                raise CodexAppServerResponseError({"code": -32600, "message": "goal rejected"})
            return response

    monkeypatch.setattr(codex_native_executor, "_GOAL_RPC_TIMEOUT_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _GoalFailingClient
    )
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async with asyncio.timeout(1):
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "/goal Finish the tests"}], [], ""
            )
        ]
        assert [type(event) for event in events] == [ExecutorError]
        assert events[0].undelivered is True
        assert events[0].preserve_session is True
        expected_error = {
            "refused": "goal rejected",
            "reply-lost": "goal response lost",
            "unanswered": "timed out",
        }[goal_failure]
        assert expected_error in events[0].message
        if goal_failure == "refused":
            assert "may have succeeded" not in events[0].message
            assert events[0].remediation is None
        else:
            assert "goal setup may have succeeded" in events[0].message
            assert "objective input was not delivered" in events[0].message
            assert events[0].remediation == (
                "Open Goal to inspect the current goal before resending this message."
            )

    assert _GoalFailingClient.requests == [
        ("thread/goal/set", {"threadId": "thread_123", "objective": "Finish the tests"})
    ]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == active_turn_id
    assert not executor._inject_lock.locked()

    if goal_failure == "unanswered":
        assert request_cancelled
        async with asyncio.timeout(1):
            followup = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "Continue existing work"}], [], ""
                )
            ]
        assert [type(event) for event in followup] == [TurnComplete]
        assert [method for method, _ in _GoalFailingClient.requests] == [
            "thread/goal/set",
            "turn/steer" if active_turn_id else "turn/start",
        ]


@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["idle", "active-turn"])
def test_goal_draining_refusal_retains_restart_remediation(
    active_turn_id: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _GoalDrainingClient(_FakeCodexNativeClient):
        requests = []

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            await super().request(method, params)
            raise CodexAppServerResponseError(
                {"code": -32600, "message": "Server is draining; retry after reconnecting"}
            )

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _GoalDrainingClient
    )
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    monkeypatch.setattr(codex_native_executor, "_CODEX_DRAIN_REPLACEMENT_WAIT_SECONDS", 0.0)
    record_app_server_stopped(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    *held, failure = _collect_turn_events(executor, "/goal Finish tests")

    assert all(isinstance(event, ExecutorWait) for event in held)
    assert isinstance(failure, ExecutorError)
    assert failure.code == CODEX_APP_SERVER_STOPPED.code
    assert failure.remediation == CODEX_APP_SERVER_STOPPED.remediation
    assert failure.undelivered is True
    assert failure.preserve_session is (active_turn_id is not None)
    assert _GoalDrainingClient.requests == [
        ("thread/goal/set", {"threadId": "thread_123", "objective": "Finish tests"})
    ]


@pytest.mark.parametrize(
    ("active_turn_id", "live_injection", "completed"),
    [
        (None, False, False),
        (None, False, True),
        ("turn_existing", False, False),
        ("turn_existing", True, False),
    ],
    ids=["idle", "short-command", "active-turn", "live-queue"],
)
def test_shell_input_runs_through_thread_shell_command(
    active_turn_id: str | None,
    live_injection: bool,
    completed: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A web ``!command`` runs in Codex's shell instead of prompting the model."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []

    class _ShellClient(_FakeCodexNativeClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            response = await super().request(method, params)
            if method == "thread/shellCommand":
                turn_id = active_turn_id or "turn_shell"
                type(self).native_active_turn_id = None if completed else turn_id
                update_active_turn_id(tmp_path, turn_id)
                if completed:
                    clear_active_turn_id_if_matches(tmp_path, turn_id)
            return response

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _ShellClient
    )
    monkeypatch.setattr(codex_native_executor, "_SHELL_TURN_WAIT_SECONDS", 0.01)
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    if live_injection:
        with native_shell_authorization("gcloud auth login"):
            assert asyncio.run(executor.enqueue_session_message("main", "  !gcloud auth login\n"))
    else:
        events = _collect_turn_events(executor, "  !gcloud auth login\n", shell_authorized=True)
        assert [type(event) for event in events] == [TurnComplete]

    assert [
        (method, params)
        for method, params in _FakeCodexNativeClient.requests
        if params.get("input") != []
    ] == [("thread/shellCommand", {"threadId": "thread_123", "command": "gcloud auth login"})]
    # The ack carries no turn id; the executor leaves the recorded turn alone.
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == (None if completed else active_turn_id or "turn_shell")
    assert (state.pending_shell_command_id is None) == (active_turn_id is not None or completed)
    assert state.active_shell_turn_id is None
    if active_turn_id is not None:
        assert asyncio.run(executor.enqueue_session_message("main", "follow up"))
        assert _FakeCodexNativeClient.requests[-1][0] == "turn/steer"
    elif completed:
        _collect_turn_events(executor, "follow up")
        assert _FakeCodexNativeClient.requests[-1][0] == "turn/start"


@pytest.mark.parametrize("restart", [False, True], ids=["same-executor", "restarted-executor"])
@pytest.mark.parametrize("live_injection", [False, True], ids=["run-turn", "live-queue"])
def test_shell_followup_waits_for_a_model_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, restart: bool, live_injection: bool
) -> None:
    """An accepted shell turn must finish before ordinary input starts inference."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    monkeypatch.setattr(codex_native_executor, "_SHELL_TURN_WAIT_SECONDS", 0.01)
    _seed_bridge(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def run() -> list[Any]:
        shell_observed = asyncio.Event()

        class _RunningShellClient(_FakeCodexNativeClient):
            async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                if method == "turn/steer" and params["input"] == []:
                    shell_observed.set()
                return await super().request(method, params)

        monkeypatch.setattr(
            "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
            _RunningShellClient,
        )
        with native_shell_authorization("sleep 1"):
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": [{"type": "input_text", "text": "!sleep 1"}]}],
                    [],
                    "",
                )
            ]
        queued = read_bridge_state(tmp_path)
        assert queued is not None and queued.pending_shell_command_id is not None
        _RunningShellClient.native_active_turn_id = "turn_shell"
        update_active_turn_id(tmp_path, "turn_shell")
        followup_executor = CodexNativeExecutor(bridge_dir=tmp_path) if restart else executor

        async def followup() -> None:
            if live_injection:
                assert await followup_executor.enqueue_session_message("main", "and then?")
            else:
                results = [
                    event
                    async for event in followup_executor.run_turn(
                        [{"role": "user", "content": "and then?"}], [], ""
                    )
                ]
                assert [type(event) for event in results] == [TurnComplete]

        pending = asyncio.create_task(followup())
        await asyncio.wait_for(shell_observed.wait(), 2)
        assert not pending.done()
        assert [
            method
            for method, params in _FakeCodexNativeClient.requests
            if params.get("input") != []
        ] == ["thread/shellCommand"]
        _RunningShellClient.native_active_turn_id = None
        clear_active_turn_id_if_matches(tmp_path, "turn_shell")
        await asyncio.wait_for(pending, 2)
        return events

    events = asyncio.run(run())
    assert [type(event) for event in events] == [TurnComplete]
    assert [
        method for method, params in _FakeCodexNativeClient.requests if params.get("input") != []
    ] == [
        "thread/shellCommand",
        "turn/start",
    ]


def test_shell_input_wait_for_its_turn_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A shell command whose turn is never observed still returns promptly."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    monkeypatch.setattr(codex_native_executor, "_SHELL_TURN_WAIT_SECONDS", 0.1)
    _seed_bridge(tmp_path)

    class _UnresponsiveFenceClient(_FakeCodexNativeClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "turn/steer":
                await asyncio.Event().wait()
            return await super().request(method, params)

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _UnresponsiveFenceClient
    )

    async def run() -> list[Any]:
        async with asyncio.timeout(1):
            with native_shell_authorization("true"):
                return [
                    event
                    async for event in CodexNativeExecutor(bridge_dir=tmp_path).run_turn(
                        [{"role": "user", "content": "!true"}], [], ""
                    )
                ]

    events = asyncio.run(run())

    assert [type(event) for event in events] == [TurnComplete]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None
    assert state.pending_shell_command_id is not None


@pytest.mark.parametrize("previous_turn", [None, "turn_finishing"])
@pytest.mark.parametrize(
    "replacement_field", [None, "codex_home", "socket_path", "thread_id", "session_id"]
)
def test_unobserved_shell_blocks_followup_after_executor_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    previous_turn: str | None,
    replacement_field: str | None,
) -> None:
    """An old turn finishing cannot erase a shell RPC awaiting its first item."""
    _FakeCodexNativeClient.requests = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    monkeypatch.setattr(codex_native_executor, "_SHELL_TURN_WAIT_SECONDS", 0)
    _seed_bridge(tmp_path, active_turn_id=previous_turn)
    _collect_turn_events(
        CodexNativeExecutor(bridge_dir=tmp_path), "!sleep 1", shell_authorized=True
    )
    if previous_turn is not None:
        clear_active_turn_id_if_matches(tmp_path, previous_turn)

    async def run() -> None:
        fence_submitted = asyncio.Event()
        shell_started = asyncio.Event()
        shell_observed = asyncio.Event()

        class _QueuedShellClient(_FakeCodexNativeClient):
            native_active_turn_id = "turn_shell"

            async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                if method == "turn/steer" and params["input"] == []:
                    fence_submitted.set()
                    await shell_started.wait()
                    shell_observed.set()
                return await super().request(method, params)

        monkeypatch.setattr(
            "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _QueuedShellClient
        )

        async def followup() -> list[Any]:
            return [
                event
                async for event in CodexNativeExecutor(bridge_dir=tmp_path).run_turn(
                    [{"role": "user", "content": "answer now"}], [], ""
                )
            ]

        pending = asyncio.create_task(followup())
        await asyncio.wait_for(fence_submitted.wait(), 2)
        assert not pending.done()
        idle_bridge = read_bridge_state(tmp_path)
        assert idle_bridge is not None and idle_bridge.active_turn_id is None
        if replacement_field is not None:
            replacement = replace(
                idle_bridge,
                **{
                    replacement_field: str(tmp_path / f"replacement-{replacement_field}"),
                    "active_turn_id": "replacement_turn",
                    "pending_shell_command_id": None,
                    "active_shell_turn_id": None,
                },
            )
            write_bridge_state(tmp_path, replacement)
            replacement_snapshot = read_bridge_state(tmp_path)
            assert replacement_snapshot is not None
            shell_started.set()
            [error] = await asyncio.wait_for(pending, 2)
            assert isinstance(error, ExecutorError)
            assert error.undelivered is True
            assert error.preserve_session is True
            assert "session changed" in error.message
            assert read_bridge_state(tmp_path) == replacement_snapshot
            return
        update_active_turn_id(tmp_path, "turn_shell")
        shell_started.set()
        await asyncio.wait_for(shell_observed.wait(), 2)
        assert not pending.done()
        assert [
            method
            for method, params in _FakeCodexNativeClient.requests
            if params.get("input") != []
        ] == ["thread/shellCommand"]
        _QueuedShellClient.native_active_turn_id = None
        clear_active_turn_id_if_matches(tmp_path, "turn_shell")
        assert [type(event) for event in await asyncio.wait_for(pending, 2)] == [TurnComplete]

    asyncio.run(run())
    assert [
        method for method, params in _FakeCodexNativeClient.requests if params.get("input") != []
    ] == [
        "thread/shellCommand",
    ] + (["turn/start"] if replacement_field is None else [])


@pytest.mark.parametrize("ambiguous", [False, True], ids=["rejected", "connection-lost"])
def test_shell_submission_failure_retains_only_ambiguous_pending_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ambiguous: bool
) -> None:
    _FakeCodexNativeClient.requests = []

    class FailingShellClient(_FakeCodexNativeClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method != "thread/shellCommand":
                return await super().request(method, params)
            type(self).requests.append((method, params))
            if ambiguous:
                raise OSError("connection closed after submission")
            raise CodexAppServerResponseError(
                {"code": -32600, "message": "shell command rejected"}
            )

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", FailingShellClient
    )
    _seed_bridge(tmp_path)
    events = _collect_turn_events(
        CodexNativeExecutor(bridge_dir=tmp_path), "!true", shell_authorized=True
    )
    assert isinstance(events[0], ExecutorError)
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert (state.pending_shell_command_id is not None) == ambiguous
    if ambiguous:
        assert events[0].code == "codex_delivery_unconfirmed"
        assert events[0].undelivered is False
    recovered = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "answer now")
    assert [type(event) for event in recovered] == [TurnComplete]
    current = read_bridge_state(tmp_path)
    assert current is not None and current.pending_shell_command_id is None
    assert [
        method for method, params in _FakeCodexNativeClient.requests if params.get("input") != []
    ] == ["thread/shellCommand", "turn/start"]


@pytest.mark.parametrize(
    "refusal",
    [
        {"code": -32600, "message": "input must not be empty"},
        {"code": -32600, "message": "expected active turn id `other` but found `turn_parent`"},
        {"code": -32000, "message": "no active turn to steer"},
        {"code": -32600, "message": "Server is draining; retry after reconnecting"},
        None,
    ],
    ids=["input-validation", "wrong-probe-id", "wrong-code", "draining", "unexpected-success"],
)
def test_shell_reconciliation_requires_a_core_fence_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, refusal: dict[str, object] | None
) -> None:
    """Transport and validation responses cannot prove a queued shell was processed."""
    _seed_bridge(tmp_path)
    initial = read_bridge_state(tmp_path)
    assert initial is not None
    pending = replace(
        initial,
        pending_shell_command_id="unconfirmed",
        pending_shell_parent_turn_id="turn_parent",
    )
    write_bridge_state(tmp_path, pending)
    monkeypatch.setattr(codex_native_executor, "_SHELL_COMPLETION_WAIT_SECONDS", 0.01)

    class _NonFenceClient(_FakeCodexNativeClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            assert method == "turn/steer" and params["input"] == []
            if refusal is not None:
                raise CodexAppServerResponseError(refusal)
            return {"result": {}}

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _NonFenceClient
    )
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "answer now")

    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].code == "codex_shell_busy"
    assert events[0].undelivered is True
    assert read_bridge_state(tmp_path) == pending


def test_accepted_shell_remains_delivered_when_the_native_thread_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Post-acceptance reconciliation must never invite a retry of the original command."""
    _seed_bridge(tmp_path)
    initial = read_bridge_state(tmp_path)
    assert initial is not None
    replacement = replace(initial, thread_id="replacement_thread")

    class _RotatingShellClient(_FakeCodexNativeClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            assert method == "thread/shellCommand"
            write_bridge_state(tmp_path, replacement)
            return {"result": {}}

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _RotatingShellClient
    )
    events = _collect_turn_events(
        CodexNativeExecutor(bridge_dir=tmp_path), "!printf once", shell_authorized=True
    )

    assert [type(event) for event in events] == [TurnComplete]
    assert read_bridge_state(tmp_path) == replacement


@pytest.mark.parametrize("observed", [False, True], ids=["unobserved-shell", "observed-shell"])
def test_shell_wait_timeout_and_cancellation_do_not_consume_followup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, observed: bool
) -> None:
    _seed_bridge(tmp_path, active_turn_id="turn_shell" if observed else None)
    state = read_bridge_state(tmp_path)
    assert state is not None
    write_bridge_state(
        tmp_path,
        replace(
            state,
            active_shell_turn_id="turn_shell" if observed else None,
            pending_shell_command_id=None if observed else "unobserved_submission",
        ),
    )
    monkeypatch.setattr(codex_native_executor, "_SHELL_COMPLETION_WAIT_SECONDS", 0.01)
    _FakeCodexNativeClient.requests = []

    class _RunningShellClient(_FakeCodexNativeClient):
        native_active_turn_id = "turn_shell"

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "turn/steer":
                if type(self).native_active_turn_id is not None:
                    update_active_turn_id(tmp_path, "turn_shell")
                elif params["input"]:
                    raise CodexAppServerResponseError(
                        {"code": -32600, "message": "no active turn to steer"}
                    )
            return await super().request(method, params)

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _RunningShellClient
    )
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "answer now")
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].code == "codex_shell_busy"
    assert events[0].undelivered is True
    assert events[0].preserve_session is True
    assert all(params.get("input") == [] for _, params in _FakeCodexNativeClient.requests)

    async def run() -> None:
        probe_started = asyncio.Event()

        class _BlockedProbeClient(_RunningShellClient):
            async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                probe_started.set()
                await asyncio.Event().wait()
                return {}

        pending = asyncio.create_task(
            codex_native_executor._wait_for_shell_completion(
                _BlockedProbeClient(), tmp_path, state
            )
        )
        await asyncio.wait_for(probe_started.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    asyncio.run(run())
    current = read_bridge_state(tmp_path)
    assert current is not None
    assert current.active_turn_id == "turn_shell"
    assert current.active_shell_turn_id == ("turn_shell" if observed else None)
    assert current.pending_shell_command_id == (None if observed else "unobserved_submission")
    _RunningShellClient.native_active_turn_id = None
    recovered = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "answer now")
    assert [type(event) for event in recovered] == [TurnComplete]
    assert _FakeCodexNativeClient.requests[-1][0] == "turn/start"
    settled = read_bridge_state(tmp_path)
    assert settled is not None and settled.active_shell_turn_id is None


@pytest.mark.parametrize(
    ("text", "command"),
    [
        ("!printf '<%s>' foo\\ \n", "printf '<%s>' foo\\ "),
        ("!cat <<EOF\nhi\nEOF\n", "cat <<EOF\nhi\nEOF"),
        ("  !  ls -la  ", "ls -la  "),
    ],
    ids=["escaped-trailing-space", "heredoc", "padding"],
)
def test_shell_command_keeps_its_body(text: str, command: str) -> None:
    assert (
        codex_native_executor._shell_command_from_content([{"type": "input_text", "text": text}])
        == command
    )


@pytest.mark.parametrize("text", ["!!not a command", "!", "!  \n", "say !hi"])
def test_non_shell_bang_text_is_sent_as_a_prompt(
    text: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Only a lone ``!command`` is shell input; anything else reaches the model."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _seed_bridge(tmp_path)

    _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), text)

    assert [method for method, _params in _FakeCodexNativeClient.requests] == ["turn/start"]


@pytest.mark.parametrize("delivery", ["idle", "active-turn", "live-queue"])
@pytest.mark.parametrize("attachment", ["command-text-file", "text-file", "image"])
@pytest.mark.parametrize(
    "text", ["!echo attachment-test", "/goal Finish the attachment test"], ids=["shell", "goal"]
)
def test_attachment_commands_remain_model_input(
    delivery: str,
    attachment: str,
    text: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Attachment-bearing prompts keep their text instead of running commands."""
    _FakeCodexNativeClient.requests = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _seed_bridge(tmp_path, active_turn_id=None if delivery == "idle" else "turn_existing")
    content: list[dict[str, Any]]
    if attachment == "command-text-file":
        content = [
            {
                "type": "input_file",
                "filename": "example.txt",
                "file_data": "data:text/plain;base64," + base64.b64encode(text.encode()).decode(),
            }
        ]
    elif attachment == "text-file":
        content = [
            {"type": "input_text", "text": text},
            {
                "type": "input_file",
                "filename": "notes.txt",
                "file_data": "data:text/plain;base64,bm90ZXM=",
            },
        ]
    else:
        content = [
            {"type": "input_text", "text": text},
            {"type": "input_image", "image_url": _PNG_DATA_URI},
        ]
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def run() -> None:
        if delivery == "live-queue":
            assert await executor.enqueue_session_message("main", content)
        else:
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": content}], [], ""
                )
            ]
            assert [type(event) for event in events] == [TurnComplete]

    asyncio.run(run())

    assert [method for method, _ in _FakeCodexNativeClient.requests] == [
        "turn/start" if delivery == "idle" else "turn/steer"
    ]
    items = _FakeCodexNativeClient.requests[-1][1]["input"]
    assert items[0] == {"type": "text", "text": text}
    assert len(items) == (1 if attachment == "command-text-file" else 2)


@pytest.mark.parametrize("active_turn_id", [None, "turn_existing"], ids=["idle", "active-turn"])
def test_overlong_goal_command_fails_clearly_without_reaching_app_server(
    active_turn_id: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A ``/goal`` past Codex's 4000-char cap fails with a clear client error."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=active_turn_id,
            cwd=str(tmp_path),
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    command = "/goal " + "x" * 4001
    events = _collect_turn_events(executor, command)

    assert [type(event) for event in events] == [ExecutorError]
    assert events[0].undelivered is True
    assert events[0].preserve_session is True
    message = events[0].message
    # The user sees the limit, not the raw JSON-RPC rejection the
    # app-server would have produced.
    assert "4000" in message
    assert "-32600" not in message
    assert "Codex native executor error" not in message
    # The doomed objective never reaches the app-server.
    assert _FakeCodexNativeClient.requests == []


def test_goal_command_at_the_exact_codex_cap_is_sent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An objective exactly at the 4000-char cap still activates the goal."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
            cwd=str(tmp_path),
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    objective = "x" * 4000
    events = _collect_turn_events(executor, f"/goal {objective}")

    assert [type(event) for event in events] == [TurnComplete]
    assert _FakeCodexNativeClient.requests[0] == (
        "thread/goal/set",
        {"threadId": "thread_123", "objective": objective},
    )


def test_system_prompt_does_not_override_collaboration_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Native startup config owns system prompts; turns preserve Codex defaults."""
    framework_instruction = "Keep framework metadata separate."

    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
            cwd=str(tmp_path),
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def run() -> None:
        async for _event in executor.run_turn(
            [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
            [],
            framework_instruction,
            None,
        ):
            pass

    asyncio.run(run())

    assert _FakeCodexNativeClient.requests == [
        (
            "turn/start",
            {
                "threadId": "thread_123",
                "input": [{"type": "text", "text": "hello"}],
                "environments": [{"environmentId": "local", "cwd": str(tmp_path)}],
            },
        ),
    ]


def test_image_block_is_sent_as_local_image_not_inline_base64(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An image attachment is sent as a ``localImage`` item, not inline text.

    Regression for the ``input_too_large`` failure: the executor used to
    JSON-dump image blocks (their multi-megabyte base64 data URI) into
    the turn's text input, and the Codex app-server rejects any turn
    whose input text exceeds 1 MiB. The fix materializes the image to
    disk and references it by path. This pins three things: (1) the
    image becomes a ``localImage`` input item pointing at a real file
    holding the decoded PNG; (2) accompanying text is preserved as a
    separate ``text`` item; (3) the base64 payload appears in NO text
    item — its presence there would be the exact bug recurring.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def run() -> list[Any]:
        """
        Drive one turn carrying an image block plus a text block.

        :returns: Events yielded by the turn.
        """
        events: list[Any] = []
        async for event in executor.run_turn(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": _PNG_DATA_URI},
                        {"type": "input_text", "text": "what is this?"},
                    ],
                }
            ],
            [],
            "",
        ):
            events.append(event)
        return events

    events = asyncio.run(run())

    assert [type(event) for event in events] == [TurnComplete]
    assert len(_FakeCodexNativeClient.requests) == 1
    method, params = _FakeCodexNativeClient.requests[0]
    assert method == "turn/start"
    items = params["input"]

    local_images = [item for item in items if item["type"] == "localImage"]
    texts = [item for item in items if item["type"] == "text"]
    # One localImage item — the image was routed to the image channel,
    # not flattened into text. Zero would mean the attachment was dropped.
    assert len(local_images) == 1, f"expected one localImage item, got {items}"
    # The accompanying prompt survives as its own text item.
    assert len(texts) == 1
    assert texts[0]["text"] == "what is this?"
    # The path points at a real file holding the decoded PNG bytes — so
    # the Codex app-server can open it. Mismatch means we wrote the wrong
    # bytes (e.g. the base64 text instead of the decoded image).
    image_path = Path(local_images[0]["path"])
    assert image_path.read_bytes() == base64.b64decode(_PNG_B64)
    # CRITICAL: the base64 payload must not appear in ANY text item. If it
    # does, the 11.7 M-char data URI is back in the text input and Codex
    # rejects the turn with input_too_large — the original bug.
    assert all(_PNG_B64 not in item.get("text", "") for item in items), (
        "base64 image payload leaked into a text input item — the "
        "input_too_large bug has regressed"
    )


@pytest.mark.parametrize(
    ("context_error", "submission_fails", "live_delivery"),
    [
        (None, False, False),
        (-32601, False, False),
        (None, True, False),
        (-32602, False, True),
    ],
    ids=["supported", "unsupported", "submission-fails", "rejected-live"],
)
def test_resize_notice_and_framework_context_preserve_native_input(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    context_error: int | None,
    submission_fails: bool,
    live_delivery: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Codex receives resize metadata without adding user-visible text."""
    from omnigent.factory.backlog import RECOVERY_GUIDANCE
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
    from omnigent.inner.native_attachments import framework_text_notice_block

    context_supported = context_error is None
    rpc_order = []
    settings_rejected = False

    class ContextClient(_FakeCodexNativeClient):
        async def request(self, method, params=None):
            nonlocal settings_rejected
            rpc_order.append(method)
            if method == "thread/settings/update" and submission_fails and not settings_rejected:
                settings_rejected = True
                raise CodexAppServerResponseError({"code": -32602, "message": "Settings rejected"})
            if method == "thread/inject_items" and context_error is not None:
                raise CodexAppServerResponseError(
                    {"code": context_error, "message": "Context rejected"}
                )
            return await super().request(method, params)

    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        ContextClient,
    )
    _start_state(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    if submission_fails:
        import time

        import httpx
        from fastapi import HTTPException

        from omnigent.entities import Conversation
        from omnigent.factory.backlog import RoleBacklog
        from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
        from omnigent.server.routes._sessions.orchestration import _forward_native_terminal_message
        from omnigent.server.schemas import SessionEventInput
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

        backlog = RoleBacklog()
        backlog.enabled = lambda: True
        conversation = Conversation(
            id="conv_123",
            root_conversation_id="conv_123",
            created_at=time.time(),
            updated_at=time.time(),
            project_id="project_example",
            harness_override="codex-native",
            labels={PROJECT_IDENTITY_LABEL_KEY: "role_example"},
        )
        backlog.observe(
            conversation.project_id,
            "stalled_work",
            conversation.id,
            "generation",
            True,
            time.time(),
        )

        async def retry():
            adapter = ExecutorAdapter(executor_factory=lambda: executor)
            app = adapter.build()
            app.state.conversation_id = conversation.id
            app.state.harness_auth_token = "spawn-token"
            responses = []

            async def capture(response):
                await response.aread()
                responses.append(response)

            body = SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "inspect this"}]},
            )
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://harness.example.test",
                    headers={"Authorization": "Bearer spawn-token"},
                    event_hooks={"response": [capture]},
                ) as client:
                    with pytest.raises(HTTPException) as rejected:
                        await _forward_native_terminal_message(
                            client,
                            conversation.id,
                            conversation,
                            body,
                            model_override="example-model",
                            factory=SimpleNamespace(backlog=backlog),
                            native_stream_recovery_supported=True,
                        )
                    assert rejected.value.status_code == 502
                    failed = next(
                        json.loads(line[5:])
                        for line in responses[0].text.splitlines()
                        if line.startswith("data: {") and '"response.failed"' in line
                    )
                    error = failed["response"]["error"]
                    assert error["code"] == "codex_settings_update_failed"
                    assert error["undelivered"] is True
                    assert failed["framework_context_injected"] is True
                    assert "Settings rejected" in error["message"]
                    await _forward_native_terminal_message(
                        client,
                        conversation.id,
                        conversation,
                        body,
                        model_override="example-model",
                        factory=SimpleNamespace(backlog=backlog),
                        native_stream_recovery_supported=True,
                    )
            finally:
                await adapter.on_shutdown()
            assert all(not stall.noted_at for stall in backlog.stalls.values())
            assert rpc_order.count("thread/inject_items") == 1
            assert (
                rpc_order.index("thread/inject_items")
                < rpc_order.index("thread/settings/update")
                < rpc_order.index("turn/start")
            )
            assert next(
                params
                for method, params in _FakeCodexNativeClient.requests
                if method == "turn/start"
            )["input"] == [{"type": "text", "text": "inspect this"}]

        asyncio.run(retry())
        return

    async def run(include_context=True):
        content = [
            {"type": "input_image", "image_url": _PNG_DATA_URI},
            {
                "type": "_omnigent_framework_notice",
                "source_metadata": {"width": 4600, "height": 3400},
            },
            {"type": "input_text", "text": "inspect this"},
            *([framework_text_notice_block(RECOVERY_GUIDANCE)] if include_context else []),
        ]
        if live_delivery:
            update_active_turn_id(tmp_path, "turn_active")
            return await executor.enqueue_session_message("conv_123", content)
        return [
            event
            async for event in executor.run_turn([{"role": "user", "content": content}], [], "")
        ]

    events = asyncio.run(run())
    if live_delivery:
        assert events is True
    else:
        complete = next((event for event in events if isinstance(event, TurnComplete)), None)
        assert complete is not None, events
        assert bool(complete.framework_context_injected) is context_supported

    start = next(
        params
        for method, params in _FakeCodexNativeClient.requests
        if method == ("turn/steer" if live_delivery else "turn/start")
    )
    image = start["input"][0]
    assert image["type"] == "localImage"
    assert "downscaled-from-4600x3400" in image["path"]
    assert start["input"][1] == {"type": "text", "text": "inspect this"}
    assert len(start["input"]) == 2

    if not context_supported:
        if live_delivery:
            assert rpc_order.index("thread/inject_items") < rpc_order.index("turn/steer")
            return
        assert complete.framework_context_injected is None
        followup = asyncio.run(run(include_context=False))
        assert any(isinstance(event, TurnComplete) for event in followup), followup
        followup_input = next(
            params["input"]
            for method, params in reversed(_FakeCodexNativeClient.requests)
            if method == "turn/start"
        )
        assert followup_input[0]["type"] == "localImage"
        assert "downscaled-from-4600x3400" in followup_input[0]["path"]
        assert followup_input[1:] == [{"type": "text", "text": "inspect this"}]
        assert (
            len(
                [
                    record
                    for record in caplog.records
                    if record.name == codex_native_executor.__name__
                    and "rejected framework context injection" in record.getMessage()
                ]
            )
            == 1
        )
        return

    assert rpc_order.index("thread/inject_items") < rpc_order.index("turn/start")
    context = next(
        params
        for method, params in _FakeCodexNativeClient.requests
        if method == "thread/inject_items"
    )
    assert context["items"][0] == {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": RECOVERY_GUIDANCE}],
    }


def test_resize_paths_preserve_multiple_images_and_cached_originals(tmp_path: Path) -> None:
    from omnigent.inner.codex_native_executor import _content_to_input_items
    from omnigent.inner.native_attachments import framework_notice_block

    content = []
    for image_bytes, dimensions in [
        (b"first image", {"width": 6000, "height": 4000}),
        (b"second image", {"width": 6000, "height": 4000}),
        (b"third image", {"width": 8000, "height": 5000}),
    ]:
        content.extend(
            [
                {
                    "type": "input_image",
                    "filename": "same.png",
                    "image_url": "data:image/png;base64," + base64.b64encode(image_bytes).decode(),
                },
                framework_notice_block(dimensions),
            ]
        )
    items = _content_to_input_items(content, tmp_path)
    paths = [Path(item["path"]) for item in items]
    assert len(set(paths)) == 3
    assert [path.read_bytes() for path in paths] == [
        b"first image",
        b"second image",
        b"third image",
    ]
    assert "downscaled-from-8000x5000" in paths[2].name
    assert (attachment_cache_dir(tmp_path) / "same.png").read_bytes() == b"first image"
    assert _content_to_input_items(content, tmp_path) == items


def test_input_file_text_is_inlined_as_a_text_item(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A textual ``input_file`` is decoded and inlined as a ``text`` item.

    The Codex app-server has no file input item, so a ``text/*`` file is
    decoded from its data URI and sent inline as text. Proves the
    decoded content reaches the turn input verbatim and that NO
    ``localImage`` item is produced for a file. A failure means a text
    file was dropped or mis-routed to the image channel.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    file_text = "line one\nline two\n"
    data_uri = "data:text/plain;base64," + base64.b64encode(file_text.encode()).decode()

    async def run() -> None:
        """Drive one turn carrying a single text ``input_file`` block."""
        async for _event in executor.run_turn(
            [{"role": "user", "content": [{"type": "input_file", "file_data": data_uri}]}],
            [],
            "",
        ):
            pass

    asyncio.run(run())

    method, params = _FakeCodexNativeClient.requests[-1]
    assert method == "turn/start"
    items = params["input"]
    # The decoded file content is inlined as text, verbatim.
    assert items == [{"type": "text", "text": file_text}]
    # No image channel item for a file, and no uploads dir written.
    assert all(item["type"] != "localImage" for item in items)
    assert not (attachment_cache_dir(tmp_path)).exists()


@pytest.mark.parametrize("delivery", ["idle", "active-turn", "live-queue"])
@pytest.mark.parametrize(
    ("prompt_chars", "file_sizes"),
    [
        pytest.param(20, [1048577], id="one-large-file"),
        pytest.param(20, [600000, 600000], id="aggregate-files"),
        pytest.param(700000, [400000], id="prompt-and-file"),
    ],
)
def test_text_attachments_over_input_limit_are_referenced_without_losing_bytes(
    delivery: str,
    prompt_chars: int,
    file_sizes: list[int],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """File contents must not push an otherwise valid prompt past Codex's cap."""
    _FakeCodexNativeClient.requests = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _seed_bridge(tmp_path, active_turn_id=None if delivery == "idle" else "turn_existing")
    files = [(chr(ord("a") + index) * size).encode() for index, size in enumerate(file_sizes)]
    content: list[dict[str, Any]] = [
        {
            "type": "input_file",
            "filename": f"notes-{index}.txt",
            "file_data": "data:text/plain;base64," + base64.b64encode(data).decode(),
        }
        for index, data in enumerate(files)
    ]
    prompt = "p" * prompt_chars
    content.append({"type": "input_text", "text": prompt})
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def run() -> None:
        if delivery == "live-queue":
            assert await executor.enqueue_session_message("main", content)
        else:
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": content}], [], ""
                )
            ]
            assert [type(event) for event in events] == [TurnComplete]

    asyncio.run(run())

    method, params = _FakeCodexNativeClient.requests[-1]
    assert method == ("turn/start" if delivery == "idle" else "turn/steer")
    items = params["input"]
    assert sum(len(item.get("text", "")) for item in items) <= 1048576
    assert items[-1] == {"type": "text", "text": prompt}
    for item, data in zip(items[:-1], files, strict=True):
        reference = item["text"]
        assert reference.startswith("[Attached file: ") and reference.endswith("]")
        assert (
            Path(reference.removeprefix("[Attached file: ").removesuffix("]")).read_bytes() == data
        )


@pytest.mark.parametrize(
    "write_errno", [errno.ENOSPC, errno.EACCES], ids=["disk-full", "cache-denied"]
)
@pytest.mark.parametrize("delivery", ["idle", "active-turn", "live-queue"])
def test_failed_text_attachment_spill_preserves_original_for_native_refusal(
    draining_client,
    write_errno: int,
    delivery: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_turn_id = None if delivery == "idle" else "turn_existing"
    _seed_bridge(tmp_path, active_turn_id=active_turn_id)
    text = "a" * 1048577
    prompt = "inspect the original file"
    content = [
        {"type": "input_text", "text": prompt},
        {
            "type": "input_file",
            "filename": "notes.txt",
            "file_data": "data:text/plain;base64," + base64.b64encode(text.encode()).decode(),
        },
    ]
    draining_client.delivery_errors = [
        CodexAppServerResponseError(
            {
                "code": -32602,
                "message": "Input exceeds the maximum length of 1048576 characters.",
                "data": {"input_error_code": "input_too_large"},
            }
        )
    ]

    def fail_cache_write(*args, **kwargs):
        raise OSError(write_errno, "attachment cache unavailable")

    monkeypatch.setattr("omnigent.inner.native_attachments._place_no_follow", fail_cache_write)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def run() -> None:
        if delivery == "live-queue":
            assert not await executor.enqueue_session_message("main", content)
        else:
            [failure] = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": content}], [], ""
                )
            ]
            assert isinstance(failure, ExecutorError)
            assert failure.undelivered is True
            assert failure.preserve_session is True
            assert failure.code == "codex_input_too_large"

    asyncio.run(run())

    assert draining_client.accepted_inputs == []
    [(_, params)] = draining_client.requests
    items = params["input"]
    assert items[0] == {"type": "text", "text": prompt}
    assert len(items[1]["text"]) == len(text)
    assert items[1] == {"type": "text", "text": text}
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == active_turn_id


def test_text_attachment_at_input_limit_stays_inline(tmp_path: Path) -> None:
    prompt = "inspect this file"
    text = "a" * (1048576 - len(prompt))
    content = [
        {"type": "input_text", "text": prompt},
        {
            "type": "input_file",
            "file_data": "data:text/plain;base64," + base64.b64encode(text.encode()).decode(),
        },
    ]

    assert codex_native_executor._content_to_input_items(content, tmp_path) == [
        {"type": "text", "text": prompt},
        {"type": "text", "text": text},
    ]
    assert not attachment_cache_dir(tmp_path).exists()


@pytest.mark.parametrize("structured", [False, True])
def test_oversized_authored_text_is_preserved_for_native_refusal(
    structured: bool, tmp_path: Path
) -> None:
    text = "p" * 1048577
    content = [{"type": "input_text", "text": text}] if structured else text

    assert codex_native_executor._content_to_input_items(content, tmp_path) == [
        {"type": "text", "text": text}
    ]
    assert not attachment_cache_dir(tmp_path).exists()


def test_input_file_binary_is_materialized_and_referenced_by_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A binary ``input_file`` is written to disk and referenced by path.

    A non-text file (e.g. a PDF) can't be inlined as text, so it is
    materialized under ``uploads/`` and referenced via an
    ``[Attached file: <path>]`` text item — keeping the multi-megabyte
    base64 out of the turn input while still letting the model open it.
    Proves the file lands on disk with its decoded bytes and that the
    referenced path matches what was written. A failure means the binary
    was inlined as base64 (the input_too_large risk) or dropped.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    pdf_bytes = b"%PDF-1.4\n%binary\x00\xff bytes\n"
    data_uri = "data:application/pdf;base64," + base64.b64encode(pdf_bytes).decode()
    block = {"type": "input_file", "file_data": data_uri, "filename": "report.pdf"}

    async def run() -> None:
        """Drive one turn carrying a single binary ``input_file`` block."""
        async for _event in executor.run_turn(
            [{"role": "user", "content": [block]}],
            [],
            "",
        ):
            pass

    asyncio.run(run())

    method, params = _FakeCodexNativeClient.requests[-1]
    assert method == "turn/start"
    items = params["input"]
    assert len(items) == 1
    assert items[0]["type"] == "text"
    # The text item references the materialized path, not inline base64.
    text = items[0]["text"]
    assert text.startswith("[Attached file: ")
    assert base64.b64encode(pdf_bytes).decode() not in text
    referenced = Path(text[len("[Attached file: ") : -len("]")])
    # The referenced file exists under uploads/ and holds the decoded bytes.
    assert referenced.parent == attachment_cache_dir(tmp_path)
    assert referenced.read_bytes() == pdf_bytes


def test_input_file_zip_is_materialized_outside_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A ZIP reaches Codex by absolute cache path without changing the checkout."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
            cwd=str(workspace),
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    zip_bytes = b"PK\x03\x04 fake zip bytes"
    data_uri = "data:application/zip;base64," + base64.b64encode(zip_bytes).decode()
    block = {"type": "input_file", "file_data": data_uri, "filename": "bundle.zip"}

    async def run() -> None:
        """Drive one turn carrying a single zip ``input_file`` block."""
        async for _event in executor.run_turn([{"role": "user", "content": [block]}], [], ""):
            pass

    asyncio.run(run())

    _method, params = _FakeCodexNativeClient.requests[-1]
    text = params["input"][0]["text"]
    referenced = Path(text[len("[Attached: ") : -len("]")])
    assert referenced.parent == attachment_cache_dir(tmp_path)
    assert referenced.read_bytes() == zip_bytes
    assert list(workspace.iterdir()) == []


def test_zip_submitted_as_an_image_block_still_uses_a_file_reference(
    tmp_path: Path,
) -> None:
    """
    Delivery follows the stored filename, not the block type.

    A zip uploaded under an image MIME comes back as an ``input_image``
    block carrying the authoritative filename. Taking the image branch would
    stage it in the bridge dir and hand codex a localImage it cannot open.
    """
    from omnigent.inner.codex_native_executor import _content_to_input_items

    workspace = tmp_path / "repo"
    workspace.mkdir()
    zip_bytes = b"PK\x03\x04 fake zip bytes"
    block = {
        "type": "input_image",
        "image_url": "data:image/png;base64," + base64.b64encode(zip_bytes).decode(),
        "filename": "bundle.zip",
    }

    items = _content_to_input_items([block], tmp_path)

    expected = attachment_cache_dir(tmp_path) / "bundle.zip"
    assert items == [{"type": "text", "text": f"[Attached: {expected}]"}]
    assert expected.read_bytes() == zip_bytes
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize(
    ("block_type", "data_key", "mime", "filename"),
    [
        # A text type delivered as a file must not be pasted into the turn.
        ("input_file", "file_data", "text/plain", "server.log"),
        ("input_image", "image_url", "image/png", "trace.gz"),
    ],
)
def test_recorded_filesystem_delivery_uses_a_file_reference(
    tmp_path: Path, block_type: str, data_key: str, mime: str, filename: str
) -> None:
    """A block the server delivers as a file reaches Codex by path, whatever its type."""
    from omnigent.inner.codex_native_executor import _content_to_input_items

    payload = b"line one\nline two\n"
    block = {
        "type": block_type,
        data_key: f"data:{mime};base64," + base64.b64encode(payload).decode(),
        "filename": filename,
        "delivery": "filesystem",
    }

    items = _content_to_input_items([block], tmp_path)

    expected = attachment_cache_dir(tmp_path) / filename
    assert items == [{"type": "text", "text": f"[Attached: {expected}]"}]
    assert expected.read_bytes() == payload


def test_input_file_zip_is_materialized_without_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Attachment delivery does not depend on cwd being recorded in bridge state."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    data_uri = "data:application/zip;base64," + base64.b64encode(b"PK\x03\x04").decode()
    block = {"type": "input_file", "file_data": data_uri, "filename": "bundle.zip"}

    async def run() -> None:
        """Drive one turn carrying a zip with no workspace recorded."""
        async for _event in executor.run_turn([{"role": "user", "content": [block]}], [], ""):
            pass

    asyncio.run(run())

    _method, params = _FakeCodexNativeClient.requests[-1]
    assert params["input"] == [
        {"type": "text", "text": f"[Attached: {attachment_cache_dir(tmp_path) / 'bundle.zip'}]"}
    ]


async def test_executor_reaches_app_server_over_ws_transport(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Steering and interrupt reach the app-server over a ws:// transport.

    Host-spawned codex sessions persist a ``ws://`` ``socket_path`` in
    bridge state (the runner's app-server listens on a loopback ws
    port). Before the transport was routed through
    ``client_for_transport``, the executor wrapped it in ``Path(...)``
    and dialed a nonexistent unix socket, so steering and interrupt
    silently failed over the web UI. This pins the ws:// path: every
    client the executor builds must use the ``ws_url`` branch (never a
    unix Path), and the steer / interrupt RPCs must carry the active
    turn the executor read from bridge state.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    ws_url = "ws://127.0.0.1:9876"
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=ws_url,
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            # Non-None active turn → enqueue takes the turn/steer path
            # (not turn/start), exercising the steering connect site.
            active_turn_id="turn_active",
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    steered = await executor.enqueue_session_message("k", "steer me")
    interrupted = await executor.interrupt_session("k")

    assert steered is True
    assert interrupted is True
    # Both connect sites must have routed through the ws_url branch. A
    # regression to Path(state.socket_path) would record a non-None
    # socket_path of Path("ws:/127.0.0.1:9876") and ws_url=None.
    assert len(_FakeCodexNativeClient.created) == 2  # one per RPC (steer, interrupt)
    for socket_path, built_ws_url, _name in _FakeCodexNativeClient.created:
        assert socket_path is None
        assert built_ws_url == ws_url
    assert (
        "turn/steer",
        {
            "threadId": "thread_123",
            "expectedTurnId": "turn_active",
            "input": [{"type": "text", "text": "steer me"}],
        },
    ) in _FakeCodexNativeClient.requests
    # The steer advanced the active turn id to the fake's response
    # ("turn_steered"), persisted via update_active_turn_id; interrupt
    # then targets that updated turn, proving the steer write landed.
    assert (
        "turn/interrupt",
        {"threadId": "thread_123", "turnId": "turn_steered"},
    ) in _FakeCodexNativeClient.requests


def test_next_web_message_starts_new_codex_turn_after_forwarder_marks_idle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A later web message starts a fresh turn after Codex reports idle.

    The forwarder clears ``active_turn_id`` from bridge state on
    ``turn/completed``. Once that happens, the next Omnigent dispatch must
    call ``turn/start`` rather than steering a completed turn.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    # Patch at the source so the executor's client_for_transport builds
    # the fake for either transport (ws:// or unix path).
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    first_events = _collect_turn_events(executor, "first")
    state = read_bridge_state(tmp_path)
    assert state is not None
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id=state.session_id,
            socket_path=state.socket_path,
            thread_id=state.thread_id,
            codex_home=state.codex_home,
            active_turn_id=None,
        ),
    )
    second_events = _collect_turn_events(executor, "second")

    assert [type(event) for event in first_events] == [TurnComplete]
    assert [type(event) for event in second_events] == [TurnComplete]
    assert [method for method, _params in _FakeCodexNativeClient.requests] == [
        "turn/start",
        "turn/start",
    ]


def test_stale_completed_turn_steer_retries_once_as_new_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Codex's explicit no-active-turn response reconciles and starts once."""

    class _StaleSteerClient(_FakeCodexNativeClient):
        """Reject the stale steer with Codex's structured JSON-RPC error."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """Reject only the first steer and delegate the recovery start."""
            if method == "turn/steer":
                type(self).requests.append((method, params))
                raise CodexAppServerResponseError(
                    {"code": -32600, "message": "no active turn to steer"}
                )
            return await super().request(method, params)

    _StaleSteerClient.requests = []
    _StaleSteerClient.created = []
    _StaleSteerClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _StaleSteerClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_completed")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)
    with input_delivery_scope({"input_stable_id": "a" * 32}):
        events = _collect_turn_events(executor, "follow up")

    assert [type(event) for event in events] == [TurnComplete]
    assert [method for method, _params in _StaleSteerClient.requests] == [
        "turn/steer",
        "turn/start",
    ]
    assert _StaleSteerClient.requests[0][1]["expectedTurnId"] == "turn_completed"
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == "turn_1"
    outcomes = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_native_delivery_finished"
    ]
    assert [(a["stage"], a["outcome"], a["native_turn_id"]) for a in outcomes] == [
        ("turn_steer", "rpc_error", "turn_completed"),
        ("turn_start", "rpc_accepted", "turn_1"),
    ]
    assert outcomes[1]["requested_native_turn_id"] is None
    assert all(a["input_stable_id"] == "a" * 32 for a in outcomes)
    assert isinstance(events[0], TurnComplete)
    assert events[0].native_acceptance == NativeTurnAcceptance(
        session_id=state.session_id,
        thread_id=state.thread_id,
        response_id="codex_turn_1",
    )


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RuntimeError("request timed out"), id="ambiguous-timeout"),
        pytest.param(
            CodexAppServerResponseError({"code": -32600, "message": "invalid turn id"}),
            id="other-json-rpc-error",
        ),
        pytest.param(
            CodexAppServerResponseError(
                {"code": -32600, "message": "cannot steer a compact turn"}
            ),
            id="compaction-missing-structure",
        ),
        pytest.param(
            CodexAppServerResponseError(
                {
                    "code": -32603,
                    "message": "cannot steer a compact turn",
                    "data": {
                        "codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "compact"}}
                    },
                }
            ),
            id="compaction-wrong-code",
        ),
        pytest.param(
            CodexAppServerResponseError(
                {
                    "code": -32600,
                    "message": "cannot steer a review turn",
                    "data": {
                        "codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "compact"}}
                    },
                }
            ),
            id="compaction-wrong-message",
        ),
        pytest.param(
            CodexAppServerResponseError(
                {
                    "code": -32600,
                    "message": "cannot steer a compact turn",
                    "data": {"codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": "review"}}},
                }
            ),
            id="compaction-wrong-kind",
        ),
        pytest.param(
            CodexAppServerResponseError(
                {
                    "code": -32600,
                    "message": "cannot steer a compact turn",
                    "data": [],
                }
            ),
            id="compaction-malformed-data",
        ),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
@pytest.mark.parametrize("live_injection", [False, True])
def test_steer_does_not_retry_ambiguous_or_unrelated_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: BaseException,
    caplog: pytest.LogCaptureFixture,
    live_injection: bool,
) -> None:
    """Ambiguous errors and lookalike refusals cannot authorize resubmission."""

    class _FailingSteerClient(_FakeCodexNativeClient):
        """Raise the parameterized failure for every steer."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """Fail steering and delegate all other methods."""
            if method == "turn/steer":
                type(self).requests.append((method, params))
                raise error
            return await super().request(method, params)

    _FailingSteerClient.requests = []
    _FailingSteerClient.created = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FailingSteerClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_maybe_active")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)

    with input_delivery_scope({"input_stable_id": "a" * 32}, response_id="resp_delivery"):
        if isinstance(error, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                if live_injection:
                    asyncio.run(executor.enqueue_session_message("main", "do not duplicate"))
                else:
                    _collect_turn_events(executor, "do not duplicate")
        elif live_injection and isinstance(
            error, (OSError, InvalidMessage, ConnectionClosedError)
        ):
            with pytest.raises(InjectionDeliveryAmbiguous):
                asyncio.run(executor.enqueue_session_message("main", "do not duplicate"))
        elif live_injection:
            assert (
                asyncio.run(executor.enqueue_session_message("main", "do not duplicate")) is False
            )
        else:
            events = _collect_turn_events(executor, "do not duplicate")
            assert [type(event) for event in events] == [ExecutorError]

    assert [method for method, _params in _FailingSteerClient.requests] == ["turn/steer"]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == "turn_maybe_active"
    rpc_records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None)
        in {"codex_native_delivery_attempt", "codex_native_delivery_finished"}
    ]
    assert [record.event_name for record in rpc_records] == [
        "codex_native_delivery_attempt",
        "codex_native_delivery_finished",
    ]
    assert (
        rpc_records[0].attributes["native_rpc_attempt_id"]
        == rpc_records[1].attributes["native_rpc_attempt_id"]
    )
    for record in rpc_records:
        assert record.attributes["input_stable_id"] == "a" * 32
        assert record.attributes["response_id"] == "resp_delivery"
        assert record.attributes["requested_native_turn_id"] == "turn_maybe_active"
        assert "do not duplicate" not in repr(record.attributes)
    assert rpc_records[1].attributes["exception_type"] == type(error).__name__
    assert rpc_records[1].attributes["outcome"] == (
        "cancelled" if isinstance(error, asyncio.CancelledError) else "rpc_error"
    )
    if isinstance(error, asyncio.CancelledError):
        assert not any(
            getattr(record, "event_name", None) == "codex_turn_injection_failed"
            for record in caplog.records
        )
        return

    from omnigent.debug_logging import record_to_row

    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_turn_injection_failed"
    ]
    row = record_to_row(record, source="runner")
    assert row["session_id"] == state.session_id
    assert row["event_name"] == "codex_turn_injection_failed"
    attrs = row["attributes"]
    assert row["turn_id"] == "turn_maybe_active"
    assert attrs["initial_native_turn_id"] == "turn_maybe_active"
    assert attrs["thread_id"] == state.thread_id
    assert attrs["exception_type"] == type(error).__name__
    assert attrs["input_stable_id"] == "a" * 32
    assert attrs["response_id"] == "resp_delivery"
    assert attrs["outcome"] == "error"
    if isinstance(error, CodexAppServerResponseError):
        assert attrs["rpc_error_code"] == str(error.code)
    else:
        assert "rpc_error_code" not in attrs
    assert "do not duplicate" not in json.dumps(attrs)


@pytest.mark.parametrize("recovery_fails", [False, True])
def test_stale_steer_recovery_preserves_and_steers_concurrent_new_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    recovery_fails: bool,
) -> None:
    """A concurrent turn B is steered, never cleared or double-started."""

    class _RacingSteerClient(_FakeCodexNativeClient):
        """Publish turn B just before rejecting the stale steer to turn A."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """Model turn B winning the bridge-state race during stale recovery."""
            type(self).requests.append((method, params))
            if method == "turn/steer" and params["expectedTurnId"] == "turn_a":
                from omnigent.harnesses.codex_native.bridge import update_active_turn_id

                update_active_turn_id(tmp_path, "turn_b")
                raise CodexAppServerResponseError(
                    {"code": -32600, "message": "no active turn to steer"}
                )
            if method == "turn/steer":
                if recovery_fails:
                    raise CodexAppServerResponseError(
                        {"code": -32603, "message": "second RPC failed"}
                    )
                return {"result": {"turnId": "turn_b"}}
            raise AssertionError(f"recovery must not double-start: {method}")

    _RacingSteerClient.requests = []
    _RacingSteerClient.created = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _RacingSteerClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_a")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)
    with input_delivery_scope({"input_stable_id": "a" * 32}):
        events = _collect_turn_events(executor, "follow up")

    assert [type(event) for event in events] == [ExecutorError if recovery_fails else TurnComplete]
    assert [
        (method, params.get("expectedTurnId")) for method, params in _RacingSteerClient.requests
    ] == [("turn/steer", "turn_a"), ("turn/steer", "turn_b")]
    assert all(method != "turn/start" for method, _params in _RacingSteerClient.requests)
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == "turn_b"
    attempts = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_native_delivery_attempt"
    ]
    outcomes = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_native_delivery_finished"
    ]
    assert len(attempts) == len(outcomes) == 2
    assert len({a["native_rpc_attempt_id"] for a in attempts}) == 2
    assert [a["native_rpc_attempt_id"] for a in attempts] == [
        a["native_rpc_attempt_id"] for a in outcomes
    ]
    assert [a["native_turn_id"] for a in outcomes] == ["turn_a", "turn_b"]
    assert [a["outcome"] for a in outcomes] == [
        "rpc_error",
        "rpc_error" if recovery_fails else "rpc_accepted",
    ]
    assert all(a["input_stable_id"] == "a" * 32 for a in outcomes)


def test_stale_active_turn_mismatch_steer_recovers_to_newer_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A newer turn replacing ours ("expected active turn id X but found Y") recovers.

    Regression: the app-server reports this -32600 variant — distinct from
    "no active turn to steer" — when a turn started after we read bridge state.
    It used to propagate and fail the turn ("Codex native turn injection
    failed"); it must reconcile and steer the live turn instead.
    """

    class _MismatchSteerClient(_FakeCodexNativeClient):
        """Publish turn B, then reject the stale steer to A with the mismatch error."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """Model turn B winning the race, reported via the mismatch message."""
            type(self).requests.append((method, params))
            if method == "turn/steer" and params["expectedTurnId"] == "turn_a":
                from omnigent.harnesses.codex_native.bridge import update_active_turn_id

                update_active_turn_id(tmp_path, "turn_b")
                raise CodexAppServerResponseError(
                    {
                        "code": -32600,
                        "message": "expected active turn id `turn_a` but found `turn_b`",
                    }
                )
            if method == "turn/steer":
                return {"result": {"turnId": "turn_b"}}
            raise AssertionError(f"recovery must not double-start: {method}")

    _MismatchSteerClient.requests = []
    _MismatchSteerClient.created = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _MismatchSteerClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_a")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    events = _collect_turn_events(executor, "follow up")

    assert [type(event) for event in events] == [TurnComplete]
    assert [
        (method, params.get("expectedTurnId")) for method, params in _MismatchSteerClient.requests
    ] == [("turn/steer", "turn_a"), ("turn/steer", "turn_b")]
    assert all(method != "turn/start" for method, _params in _MismatchSteerClient.requests)
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == "turn_b"


def test_steer_ack_does_not_restore_a_turn_completed_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A steer accepted just before its turn ended leaves the bridge idle."""

    class _CompletingSteerClient(_FakeCodexNativeClient):
        """Complete the steered turn before acknowledging the steer."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """Model the forwarder recording ``turn/completed`` ahead of the ack."""
            type(self).requests.append((method, params))
            assert method == "turn/steer", method
            assert clear_active_turn_id_if_matches(tmp_path, "turn_a")
            return {"result": {"turnId": "turn_a"}}

    _CompletingSteerClient.requests = []
    _CompletingSteerClient.created = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _CompletingSteerClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_a")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    events = _collect_turn_events(executor, "follow up")

    assert [type(event) for event in events] == [TurnComplete]
    assert events[0].native_acceptance == NativeTurnAcceptance(
        session_id="conv_123", thread_id="thread_123", response_id="codex_turn_a"
    )
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None


@pytest.mark.parametrize("receipt", ["dropped", "read", "unlisted"])
def test_steer_interrupted_before_its_acknowledgement_is_delivered_once(
    receipt: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The forwarder can handle Esc's interrupt before the steer's ack is recorded."""
    client_message_id = "c" * 32
    listed_turn = {
        "id": "turn_0" if receipt == "unlisted" else "turn_a",
        "items": [{"type": "userMessage", "clientId": client_message_id, "content": []}]
        if receipt == "read"
        else [],
    }

    class _InterruptBeforeAckClient(_FakeCodexNativeClient):
        """Let the forwarder end the steered turn before acknowledging the steer."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "thread/turns/list":
                type(self).requests.append((method, params))
                return {"result": {"data": [listed_turn]}}
            if method != "turn/steer":
                return await super().request(method, params)
            type(self).requests.append((method, params))
            await _deliver_to_parent(
                _RecordingClient(),
                tmp_path,
                fwd._CodexForwarderState(),
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turn": {"id": "turn_a", "status": "interrupted"},
                    },
                },
                codex_client=self,
            )
            return {"result": {"turnId": "turn_a"}}

    _InterruptBeforeAckClient.requests = []
    _InterruptBeforeAckClient.created = []
    _InterruptBeforeAckClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _InterruptBeforeAckClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_a")
    with input_delivery_scope({"delivery_attempt_id": client_message_id}):
        events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "change of plan")

    deliveries = [
        (method, params)
        for method, params in _InterruptBeforeAckClient.requests
        if method in {"turn/start", "turn/steer"}
    ]
    [event] = events
    state = read_bridge_state(tmp_path)
    assert state is not None
    if receipt == "unlisted":
        assert isinstance(event, ExecutorError) and event.code == "codex_delivery_unconfirmed"
        assert [method for method, _params in deliveries] == ["turn/steer"]
    elif receipt == "read":
        assert isinstance(event, TurnComplete) and event.native_acceptance is not None
        assert [method for method, _params in deliveries] == ["turn/steer"]
        assert event.native_acceptance.response_id == "codex_turn_a"
        assert state.active_turn_id is None
    else:
        assert isinstance(event, TurnComplete) and event.native_acceptance is not None
        (_, steer), (start_method, start) = deliveries
        assert start_method == "turn/start"
        assert start["input"] == steer["input"]
        assert start["clientUserMessageId"] == client_message_id
        assert event.native_acceptance.response_id == "codex_turn_1"
        assert state.active_turn_id == "turn_1"
    assert take_steered_inputs(tmp_path, "turn_a", interrupted=True) == []


async def test_concurrent_steering_during_turn_start_is_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Steering that arrives while a turn is starting must steer that turn.

    ``run_turn`` (initiating message) and ``enqueue_session_message``
    (mid-turn steering) run as concurrent tasks against one cached
    executor. ``run_turn`` reads ``active_turn_id`` (``None``), issues
    ``turn/start``, then writes the new turn id. Without the injection
    lock, a steering injection that reads bridge state in that window
    sees "no active turn" and silently drops the message. The lock holds
    the steering call until ``run_turn`` has established the turn, so the
    steer lands on it.

    Deterministic race window: the fake's ``turn/start`` blocks on
    ``release``, so ``active_turn_id`` is provably still ``None`` for the
    whole window while the steering injection makes its decision.
    """
    # Per-test shared state, closed over by the fake below. Kept local
    # (not class-level) so it can't leak across instances or tests; the
    # executor instantiates the fake once per RPC client and all instances
    # coordinate through these.
    requests: list[tuple[str, dict[str, Any]]] = []
    start_entered = asyncio.Event()
    release = asyncio.Event()

    class _BlockingStartCodexClient:
        """Codex app-server fake whose ``turn/start`` blocks until released.

        Pins ``run_turn`` inside the ``turn/start`` RPC — after it read
        ``active_turn_id=None`` but before it writes the new turn id — so a
        concurrent steering injection races that window.
        """

        def __init__(
            self,
            socket_path: Path | None = None,
            *,
            ws_url: str | None = None,
            client_name: str,
        ) -> None:
            """Accept the real client's call shapes; state lives in closure."""
            del socket_path, ws_url, client_name

        async def connect(self) -> None:
            """No-op connect."""
            return

        async def close(self) -> None:
            """No-op close."""
            return

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """Record the request; block inside ``turn/start`` until released."""
            requests.append((method, params))
            if method == "turn/start":
                start_entered.set()
                await release.wait()
                return {"result": {"turn": {"id": "turn_1"}}}
            if method == "turn/steer":
                return {"result": {"turnId": "turn_steered"}}
            return {"result": {}}

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _BlockingStartCodexClient,
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def _drive_run_turn() -> list[Any]:
        """Consume run_turn (the initiating-message injection path).

        :returns: Events yielded by the turn.
        """
        events: list[Any] = []
        async for event in executor.run_turn(
            [{"role": "user", "content": [{"type": "input_text", "text": "first"}]}],
            [],
            "",
        ):
            events.append(event)
        return events

    run_turn_task = asyncio.create_task(_drive_run_turn())
    # run_turn is now parked inside turn/start, holding the injection lock,
    # having read active_turn_id=None but not yet written turn_1.
    await asyncio.wait_for(start_entered.wait(), timeout=5.0)

    # A steering message arrives in that window.
    enqueue_task = asyncio.create_task(executor.enqueue_session_message("k", "steer me"))
    # Let the steering injection reach its turn-vs-buffer decision. The
    # window stays open (run_turn is blocked in turn/start), so in the
    # un-serialized case it deterministically reads active_turn_id=None
    # and drops the message before we release.
    await asyncio.sleep(0.1)
    release.set()

    accepted = await asyncio.wait_for(enqueue_task, timeout=5.0)
    await asyncio.wait_for(run_turn_task, timeout=5.0)

    methods = [method for method, _params in requests]
    # The steering message was steered into the started turn, not dropped.
    # accepted=False / no turn/steer would mean enqueue read
    # active_turn_id=None and dropped the message (no serialization).
    assert accepted is True, (
        "steering during turn-start was dropped; the injection lock must hold "
        "enqueue_session_message until run_turn establishes the turn"
    )
    assert "turn/steer" in methods, (
        f"expected a turn/steer after turn/start; got requests {methods}. A "
        "missing steer means the steering message read active_turn_id=None and "
        "was dropped (no serialization with run_turn)."
    )
    # Exactly one turn was started — no double-start race.
    assert methods.count("turn/start") == 1, f"expected exactly one turn/start; got {methods}"


def _start_state(tmp_path: Path) -> None:
    """
    Write bridge state with no active turn so run_turn takes turn/start.

    :param tmp_path: Bridge directory.
    :returns: None.
    """
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
            cwd=str(tmp_path),
        ),
    )


def _run_turn_with_config(
    executor: CodexNativeExecutor, text: str, config: ExecutorConfig
) -> None:
    """
    Drive one run_turn carrying a per-turn :class:`ExecutorConfig`.

    :param executor: Native Codex executor under test.
    :param text: User text to send.
    :param config: Per-turn config carrying model / reasoning effort.
    :returns: None.
    """

    async def run() -> None:
        """Consume the turn iterator, discarding events."""
        async for _event in executor.run_turn(
            [{"role": "user", "content": [{"type": "input_text", "text": text}]}],
            [],
            "",
            config,
        ):
            pass

    asyncio.run(run())


def test_web_model_pick_applied_via_thread_settings_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A web-picker model + reasoning effort apply via ``thread/settings/update``.

    A model/effort change made in the Omnigent web UI reaches the runner
    as ``ExecutorConfig.model`` / ``extra["reasoning_effort"]``. Codex's
    ``turn/start`` takes no model/effort (input/context only), so the
    override must ride a ``thread/settings/update`` request — whose
    ``ThreadSettingsUpdateParams`` carries ``model`` and ``effort`` — or the
    picker silently does nothing (#1256). The settings update precedes the
    bare turn so the change is in effect for it.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    _run_turn_with_config(
        executor,
        "hello",
        ExecutorConfig(model="gpt-5.3-codex", extra={"reasoning_effort": "high"}),
    )

    assert _FakeCodexNativeClient.requests == [
        ("model/list", {"includeHidden": True}),
        (
            "thread/settings/update",
            {
                "threadId": "thread_123",
                "model": "gpt-5.3-codex",
                "effort": "high",
            },
        ),
        (
            "turn/start",
            {
                "threadId": "thread_123",
                "input": [{"type": "text", "text": "hello"}],
                "environments": [{"environmentId": "local", "cwd": str(tmp_path)}],
            },
        ),
    ]


def test_model_settings_update_mirrors_model_into_config_toml(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An applied model switch is mirrored into codex-home/config.toml.

    ``thread/settings/update`` changes the live thread but not
    ``config.toml`` — the file the forwarder's model mirror and the
    cost-gate hook treat as source of truth. Without the mirror write, the
    next ``turn/started`` re-reads the stale launch model and posts an
    ``external_model_change`` back to Omnigent, silently reverting a routed
    or web-picked model to the spawn default.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('model = "databricks-gpt-5-5"\n')
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    _run_turn_with_config(executor, "hello", ExecutorConfig(model="gpt-5.6-luna"))

    assert read_codex_config_model(tmp_path) == "gpt-5.6-luna"


def _catalog_client(supported: list[str]) -> type[_FakeCodexNativeClient]:
    """Return a fresh fake whose catalog lists ``gpt-5.6-sol`` with *supported* efforts."""

    class CatalogClient(_FakeCodexNativeClient):
        requests: list[tuple[str, dict[str, Any]]] = []
        created = []
        next_turn = 1

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "model/list":
                type(self).requests.append((method, params))
                return {
                    "result": {
                        "data": [
                            {
                                "id": "gpt-5.6-sol",
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": value} for value in supported
                                ],
                            }
                        ],
                        "nextCursor": None,
                    }
                }
            return await super().request(method, params)

    return CatalogClient


@pytest.mark.parametrize(
    ("requested", "inherited", "supported", "expected", "model_override"),
    [
        ("minimal", "medium", ["low", "medium", "high", "xhigh"], "low", None),
        ("max", "medium", ["low", "medium", "high", "xhigh"], "xhigh", None),
        (None, "max", ["low", "medium", "high", "xhigh"], "xhigh", None),
        (None, "high", ["low", "medium", "high", "xhigh"], "high", None),
        ("max", "medium", ["low", "medium", "high", "xhigh", "max", "ultra"], "max", None),
        ("ultra", "medium", ["low", "medium", "high", "xhigh", "max", "ultra"], "ultra", None),
        ("minimal", "medium", ["low", "medium", "high", "xhigh"], "low", "databricks-gpt-5-6-sol"),
        (None, "high", ["low", "medium", "high", "xhigh"], "high", "databricks-gpt-5-6-sol"),
    ],
)
def test_dispatch_uses_model_supported_effort(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    requested: str | None,
    inherited: str,
    supported: list[str],
    expected: str,
    model_override: str | None,
) -> None:
    """Explicit and inherited efforts are checked before starting the next turn."""
    CatalogClient = _catalog_client(supported)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", CatalogClient
    )
    _start_state(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text(
        f'model = "gpt-5.6-sol"\nmodel_reasoning_effort = "{inherited}"\n'
    )

    _run_turn_with_config(
        CodexNativeExecutor(bridge_dir=tmp_path),
        "hello",
        ExecutorConfig(model=model_override, extra={"reasoning_effort": requested}),
    )

    updates = [
        params for method, params in CatalogClient.requests if method == "thread/settings/update"
    ]
    if requested is not None or inherited != expected:
        assert len(updates) == 1
        assert updates[0]["effort"] == expected
    elif model_override is not None:
        assert updates == [{"threadId": "thread_123", "model": model_override}]
    else:
        assert updates == []
    assert CatalogClient.requests[-1][0] == "turn/start"
    assert read_codex_config_effort(tmp_path) == expected

    if requested == "minimal" and model_override is None:
        _start_state(tmp_path)
        _run_turn_with_config(
            CodexNativeExecutor(bridge_dir=tmp_path),
            "next turn",
            ExecutorConfig(model=model_override, extra={"reasoning_effort": requested}),
        )
        assert [
            params["effort"]
            for method, params in CatalogClient.requests
            if method == "thread/settings/update"
        ] == [expected, expected]
    assert sum(method == "model/list" for method, _params in CatalogClient.requests) == 1
    assert read_codex_config_model(tmp_path) == (model_override or "gpt-5.6-sol")


def test_dispatch_validates_an_effort_whose_config_write_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Turn dispatch checks a recorded applied effort, not the stale config value."""
    from omnigent.harnesses.codex_native.bridge import (
        read_unmirrored_codex_settings,
        write_unmirrored_codex_settings,
    )

    CatalogClient = _catalog_client(["low", "medium", "high", "xhigh"])
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", CatalogClient
    )
    _start_state(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text('model = "gpt-5.6-sol"\nmodel_reasoning_effort = "high"\n')
    # A live update applied max, but its config write failed.
    write_unmirrored_codex_settings(tmp_path, {"effort": "max"})

    _run_turn_with_config(
        CodexNativeExecutor(bridge_dir=tmp_path), "hello", ExecutorConfig(model=None, extra={})
    )

    updates = [
        params for method, params in CatalogClient.requests if method == "thread/settings/update"
    ]
    assert updates == [{"threadId": "thread_123", "effort": "xhigh"}]
    assert read_codex_config_effort(tmp_path) == "xhigh"
    assert read_unmirrored_codex_settings(tmp_path) == {}


def test_effort_only_settings_update_leaves_config_toml_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An effort-only settings update must not rewrite the config model."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('model = "databricks-gpt-5-5"\n')
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    _run_turn_with_config(executor, "hello", ExecutorConfig(extra={"reasoning_effort": "high"}))

    assert read_codex_config_model(tmp_path) == "databricks-gpt-5-5"


def test_effort_settings_update_mirrors_effort_into_config_toml(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An applied effort change is mirrored into codex-home/config.toml.

    ``thread/settings/update`` changes the live thread's reasoning effort but
    not ``config.toml`` — the file the forwarder's effort mirror treats as
    source of truth. Without the mirror write, a fresh forwarder state
    (thread resume / reconnect) re-reads the stale launch effort and posts an
    ``external_reasoning_effort_change`` back to Omnigent, silently reverting
    a web-composer effort pick to the spawn default.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('model = "gpt-5.5"\nmodel_reasoning_effort = "medium"\n')
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    _run_turn_with_config(executor, "hello", ExecutorConfig(extra={"reasoning_effort": "high"}))

    assert read_codex_config_effort(tmp_path) == "high"
    assert read_codex_config_model(tmp_path) == "gpt-5.5"


def test_model_and_effort_settings_update_mirrors_both_into_config_toml(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A combined model+effort pick lands both keys in config.toml.

    The model write runs first (its clamp may rewrite a stale effort line for
    the new model); the explicit effort write then records the applied effort,
    so the mirror file matches what ``thread/settings/update`` actually set.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        'model = "databricks-gpt-5-5"\nmodel_reasoning_effort = "medium"\n'
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    _run_turn_with_config(
        executor,
        "hello",
        ExecutorConfig(model="gpt-5.3-codex", extra={"reasoning_effort": "high"}),
    )

    assert read_codex_config_model(tmp_path) == "gpt-5.3-codex"
    assert read_codex_config_effort(tmp_path) == "high"


def test_no_settings_update_when_overrides_unset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    With no model/effort pinned, no ``thread/settings/update`` is sent.

    A native thread that never touches the web picker must keep its
    launch-pinned model — a stray ``thread/settings/update`` could
    clobber it. An empty/None config still selects the native local
    environment on ``turn/start``.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    # A config with neither field set still selects the native local environment.
    _run_turn_with_config(executor, "a", ExecutorConfig())

    assert _FakeCodexNativeClient.requests == [
        (
            "turn/start",
            {
                "threadId": "thread_123",
                "input": [{"type": "text", "text": "a"}],
                "environments": [{"environmentId": "local", "cwd": str(tmp_path)}],
            },
        ),
    ]


def test_settings_update_drops_invalid_effort_keeps_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An unsupported reasoning effort is dropped; the model still applies.

    A bad effort must not sink the turn (the bridge can't surface a
    validation error cleanly mid-dispatch), so it is logged and omitted
    while a valid model override still rides along on
    ``thread/settings/update``.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _start_state(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    _run_turn_with_config(
        executor,
        "hi",
        ExecutorConfig(model="gpt-5.3-codex", extra={"reasoning_effort": "bogus"}),
    )

    method, params = _FakeCodexNativeClient.requests[0]
    assert method == "thread/settings/update"
    assert params["model"] == "gpt-5.3-codex"
    assert "effort" not in params


def test_run_turn_surfaces_recorded_startup_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A missing bridge state surfaces the recorded startup cause, not the
    generic "bridge state is missing" (issue #59).
    """

    sleep_calls = 0

    async def _no_sleep(_seconds: float) -> None:
        """No-op the poll backoff so the missing-state path is fast."""
        nonlocal sleep_calls
        sleep_calls += 1

    # asyncio.run does not depend on asyncio.sleep, so patching it is safe.
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    write_bridge_startup_error(
        tmp_path,
        "Codex app-server never started a thread within the startup timeout.",
    )
    write_bridge_startup_timeout(tmp_path, 120.0)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    events = _collect_turn_events(executor, "hello")

    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert "never started" in error.message
    assert "startup timeout" in error.message
    assert error.message != "Codex native bridge state is missing"
    assert sleep_calls == 0


def test_run_turn_surfaces_coded_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A startup record with a semantic code is surfaced as written, with its
    code, title and remediation, instead of behind the generic "thread never
    started" prefix. The runner phrased it for the user already.
    """

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    write_bridge_startup_error(
        tmp_path,
        "Codex is waiting for a sign-in in this session's terminal.",
        code="databricks_sign_in_pending",
        title="Codex can't start until you sign in to Databricks",
        remediation="Open https://signin.example.com/device and enter code HQ7M-2KPD.",
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)
    events = _collect_turn_events(executor, "hello")

    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert error.message == "Codex is waiting for a sign-in in this session's terminal."
    assert error.code == "databricks_sign_in_pending"
    assert error.title == "Codex can't start until you sign in to Databricks"
    assert error.remediation is not None
    assert "HQ7M-2KPD" in error.remediation
    # The message never reached Codex: the sender's queued copy is the record.
    assert error.undelivered is True
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "codex_bridge_state_unavailable"
    ]
    assert record.attributes["startup_error_present"] is True
    assert record.attributes["startup_failure_coded"] is True
    assert record.attributes["wait_sleep_ms"] == 0
    assert "signin.example.com" not in str(record.attributes)
    assert "HQ7M-2KPD" not in str(record.attributes)


def _publish_started_thread(bridge_dir: Path) -> None:
    """Publish bridge state, then clear the record, in the runner's thread-start order."""
    _start_state(bridge_dir)
    clear_bridge_startup_error(bridge_dir)


def _record_sign_in_prompt(bridge_dir: Path) -> None:
    """Replace the still-starting record with the one a later sign-in prompt leaves."""
    write_bridge_startup_error(
        bridge_dir,
        "Codex is waiting for a sign-in in this session's terminal.",
        code="databricks_sign_in_pending",
        title="Codex can't start until you sign in to Databricks",
        remediation="Open the sign-in link and sign in.",
    )


@pytest.mark.parametrize(
    ("startup_outcome", "expected_error_code"),
    [
        (_publish_started_thread, None),
        (_record_sign_in_prompt, "databricks_sign_in_pending"),
        (end_startup_pending, "codex_app_server_stopped"),
    ],
    ids=["thread-started", "sign-in-prompt", "launch-ended"],
)
def test_run_turn_holds_the_message_while_codex_is_still_starting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    startup_outcome: Callable[[Path], None],
    expected_error_code: str | None,
) -> None:
    """
    A still-starting record holds the message until startup resolves, instead of failing it.

    The runner records that Codex is still starting when its pane outlives the
    thread-start budget, then keeps waiting. The turn says once why the message
    waits and keeps polling: a thread start delivers the message exactly once,
    while a sign-in prompt or the launch ending fails it, undelivered, with that cause.
    """
    _FakeCodexNativeClient.requests = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    hold_polls: list[float] = []

    async def _resolve_startup_on_second_poll(seconds: float) -> None:
        hold_polls.append(seconds)
        if len(hold_polls) == 2:
            startup_outcome(tmp_path)

    monkeypatch.setattr(asyncio, "sleep", _resolve_startup_on_second_poll)
    write_bridge_startup_error(
        tmp_path,
        "Codex is still starting in this session's terminal.",
        code=CODEX_STARTUP_PENDING_CODE,
        title="Codex is still starting",
    )
    write_bridge_startup_timeout(tmp_path, 120.0)

    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    notice, *waits, outcome = events
    assert isinstance(notice, TextChunk)
    assert "your message will be sent once it's ready" in notice.text.lower()
    # A keep-alive per check, and one more before a submission, refresh only the idle watchdog.
    submitted = expected_error_code is None
    assert [type(event) for event in waits] == [ExecutorWait] * (3 if submitted else 2)
    assert hold_polls == [0.25, 0.25]
    if expected_error_code is None:
        assert isinstance(outcome, TurnComplete)
        assert _FakeCodexNativeClient.requests == [
            (
                "turn/start",
                {
                    "threadId": "thread_123",
                    "input": [{"type": "text", "text": "hello"}],
                    "environments": [{"environmentId": "local", "cwd": str(tmp_path)}],
                },
            )
        ]
    else:
        assert isinstance(outcome, ExecutorError)
        assert outcome.code == expected_error_code
        assert outcome.undelivered is True
        assert _FakeCodexNativeClient.requests == []


class _UnreachableClient(_FakeCodexNativeClient):
    """Fail the connect the way a vanished app-server does; ``error`` says how."""

    error: Exception = ConnectionRefusedError(111, "Connect call failed")
    closes = 0

    async def connect(self) -> None:
        """
        Raise ``error`` instead of connecting.

        :returns: None.
        """
        raise type(self).error

    async def close(self) -> None:
        """
        Count the release of the half-open client.

        :returns: None.
        """
        type(self).closes += 1
        await super().close()


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 9876)"),
        FileNotFoundError(2, "No such file or directory"),
        ConnectionError("Codex app-server disconnected before responding to initialize"),
        InvalidMessage("did not receive a valid HTTP response"),
        ConnectionClosedError(None, None),
    ],
    ids=[
        "refused",
        "socket-missing",
        "dropped-in-handshake",
        "accept-then-close",
        "closed-in-initialize",
    ],
)
def test_run_turn_reports_unreachable_app_server_as_undelivered(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A turn that cannot reach its app-server fails as a coded, undelivered error.

    The forwarder's cleanup closes the session's app-server, so the recorded
    port is dead. Connecting used to raise the raw socket error out of the
    turn; it is now the same coded failure as a missing bridge, flagged
    undelivered so the sender's queued message is kept, and nothing is sent.
    A websocket handshake failure (accept-then-close, a close during the
    initialize exchange) counts the same: no turn input was sent yet.
    The failure still logs at ERROR, as every turn-delivery failure does.
    """
    _UnreachableClient.requests = []
    _UnreachableClient.created = []
    _UnreachableClient.error = error
    _UnreachableClient.closes = 0
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _UnreachableClient,
    )
    _start_state(tmp_path)

    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert len(events) == 1
    failure = events[0]
    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is True
    assert failure.code == CODEX_APP_SERVER_STOPPED.code
    assert failure.title == CODEX_APP_SERVER_STOPPED.title
    assert failure.remediation == CODEX_APP_SERVER_STOPPED.remediation
    assert str(error) not in failure.message
    assert _UnreachableClient.requests == []
    assert _UnreachableClient.closes == 1

    from omnigent.debug_logging import record_to_row

    record = next(
        record
        for record in caplog.records
        if record.getMessage().startswith("Codex native app-server unreachable")
    )
    assert record.levelno == logging.ERROR
    row = record_to_row(record, source="runner")
    assert row["event_name"] == "codex_app_server_unreachable"
    assert row["session_id"] == "conv_123"
    assert row["attributes"]["thread_id"] == "thread_123"
    assert "hello" not in json.dumps(row["attributes"])


@pytest.mark.asyncio
async def test_refused_connect_reaches_the_turn_error_as_an_undelivered_coded_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Through the harness adapter, a dead app-server port fails the turn with the
    coded, undelivered detail the server settles on, not a bare
    ``ConnectionRefusedError`` that leaves the sender's message queued.
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter, InnerExecutorError
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    _UnreachableClient.requests = []
    _UnreachableClient.created = []
    _UnreachableClient.error = ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 9)")
    _UnreachableClient.closes = 0
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _UnreachableClient,
    )
    _start_state(tmp_path)
    adapter = ExecutorAdapter(executor_factory=lambda: CodexNativeExecutor(bridge_dir=tmp_path))
    ctx = TurnContext(
        response_id="resp_refused", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )

    with pytest.raises(InnerExecutorError) as raised:
        await adapter.run_turn(CreateResponseRequest(model="test-agent", input="hello"), ctx)
    await adapter.on_shutdown()

    detail = adapter._build_error_detail(raised.value)
    assert detail.code == CODEX_APP_SERVER_STOPPED.code
    assert detail.undelivered is True
    assert detail.title == CODEX_APP_SERVER_STOPPED.title
    assert "ConnectionRefusedError" not in f"{detail.code} {detail.message}"


class _ResetAfterSubmitClient(_FakeCodexNativeClient):
    """Connect fine, then drop the connection as the turn is submitted."""

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """
        Record the request, then fail it with a connection error.

        :param method: JSON-RPC method, e.g. ``"turn/start"``.
        :param params: JSON-RPC params.
        :returns: Never returns.
        """
        type(self).requests.append((method, params))
        raise ConnectionResetError("Connection reset by peer")


def test_run_turn_error_after_submit_is_not_marked_undelivered(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A connection error once the turn was submitted stays an ambiguous failure.

    Codex may already have accepted the message, so it must not be reported
    undelivered (its sender's copy would be re-sent) and must not be retried.
    """
    _ResetAfterSubmitClient.requests = []
    _ResetAfterSubmitClient.created = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _ResetAfterSubmitClient,
    )
    _start_state(tmp_path)

    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert len(events) == 1
    failure = events[0]
    assert isinstance(failure, ExecutorError)
    assert failure.undelivered is False
    assert failure.code == "codex_delivery_unconfirmed"
    assert failure.preserve_session is True
    assert failure.retryable is False
    assert [method for method, _params in _ResetAfterSubmitClient.requests] == ["turn/start"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submission",
    [
        "turn/start",
        "turn/steer",
        "live-steer",
        "before-send",
        "binding-change",
        "settings-rejected",
        "settings-disconnected",
        "settings-timeout",
        "settings-replaced",
    ],
)
async def test_transport_failure_keeps_native_work_running(
    tmp_path: Path, submission: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed submission cannot interrupt existing work or resend accepted input."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent

    settings_failure = submission.startswith("settings-")
    method = (
        "turn/start"
        if submission in {"turn/start", "binding-change"} or settings_failure
        else "turn/steer"
    )
    requests: list[str] = []
    native_running = submission == "before-send"
    if settings_failure:
        monkeypatch.setattr(codex_native_executor, "_DELIVERY_RPC_TIMEOUT_SECONDS", 1.0)

    async def handle(websocket: ServerConnection) -> None:
        nonlocal native_running
        async for raw in websocket:
            request = json.loads(raw)
            rpc_method = request["method"]
            if "id" not in request:
                continue
            requests.append(rpc_method)
            if rpc_method == "thread/settings/update":
                native_running = True
                state = read_bridge_state(tmp_path)
                assert state is not None
                state = replace(state, active_turn_id="turn_accepted")
                if submission == "settings-replaced":
                    state = replace(state, session_id="conv_new", thread_id="thread_new")
                write_bridge_state(tmp_path, state)
                if submission == "settings-disconnected":
                    websocket.transport.abort()
                    return
                if submission == "settings-timeout":
                    await websocket.wait_closed()
                    return
                await websocket.send(
                    json.dumps(
                        {
                            "id": request["id"],
                            "error": {"code": -32602, "message": "requested model unavailable"},
                        }
                    )
                )
                continue
            if submission == "before-send" and requests == ["initialize"]:
                websocket.transport.abort()
                return
            if submission == "binding-change" and requests == ["initialize"]:
                state = read_bridge_state(tmp_path)
                assert state is not None
                write_bridge_state(
                    tmp_path,
                    replace(
                        state,
                        session_id="conv_replacement",
                        thread_id="thread_replacement",
                        active_turn_id="turn_accepted",
                    ),
                )
                native_running = True
            if rpc_method == method:
                native_running = True
                state = read_bridge_state(tmp_path)
                assert state is not None
                write_bridge_state(tmp_path, replace(state, active_turn_id="turn_accepted"))
                websocket.transport.abort()
                return
            if rpc_method == "turn/interrupt":
                native_running = False
            await websocket.send(json.dumps({"id": request["id"], "result": {}}))

    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        _start_state(tmp_path)
        state = read_bridge_state(tmp_path)
        assert state is not None
        write_bridge_state(
            tmp_path,
            replace(
                state,
                socket_path=f"ws://127.0.0.1:{port}",
                active_turn_id="turn_accepted" if method == "turn/steer" else None,
            ),
        )
        executor = CodexNativeExecutor(bridge_dir=tmp_path)
        adapter = ExecutorAdapter(executor_factory=lambda: executor)
        request = CreateResponseRequest(
            model="test-agent",
            input="keep working",
            model_override="model-new" if settings_failure else None,
        )
        ctx = TurnContext(
            response_id="resp_delivery", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
        )
        if submission == "live-steer":
            ctx._push_injection(request.model_copy(update={"injection_id": "inj_delivery"}))
            watcher = asyncio.create_task(adapter._watch_injections(ctx, executor))
            try:
                consumed = await asyncio.wait_for(ctx._event_queue.get(), timeout=5)
                assert isinstance(consumed, InjectionConsumedEvent)
                assert consumed.injection_id == "inj_delivery"
            finally:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher
        else:
            with pytest.raises(RuntimeError) as caught:
                await asyncio.wait_for(adapter.run_turn(request, ctx), timeout=5)
            if adapter._abandoned_executor_cleanup is not None:
                await adapter._abandoned_executor_cleanup
            if submission == "before-send":
                assert str(caught.value) == CODEX_APP_SERVER_STOPPED.message
                assert caught.value.undelivered is True
            elif submission == "binding-change":
                assert "changed" in str(caught.value)
                assert caught.value.undelivered is True
            elif settings_failure:
                assert caught.value.undelivered is True
                assert caught.value.code == "codex_settings_update_failed"
                if submission != "settings-timeout" and submission != "settings-disconnected":
                    assert "requested model unavailable" in str(caught.value)
            else:
                assert "may already be running" in str(caught.value)

        assert requests.count(method) == (
            0 if submission in {"before-send", "binding-change"} or settings_failure else 1
        )
        if settings_failure:
            assert requests.count("thread/settings/update") == 1
        assert "turn/interrupt" not in requests
        assert native_running
        if submission != "live-steer":
            assert adapter._executor is executor

        # Explicit user Stop still owns cancellation of the native turn.
        await executor.interrupt_session("main")
        assert requests.count("turn/interrupt") == 1
        assert not native_running


@pytest.mark.parametrize("context_failure", ["disconnected", "timeout"])
async def test_context_transport_failure_preserves_active_turn_through_scaffold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context_failure: str
) -> None:
    """Failed context delivery cannot cancel an independent turn or prevent a retry."""
    import time

    import httpx
    from fastapi import HTTPException

    from omnigent.entities import Conversation
    from omnigent.factory.backlog import RoleBacklog
    from omnigent.inner.native_attachments import framework_context_ids, framework_notices
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.routes._sessions.orchestration import _forward_native_terminal_message
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    monkeypatch.setattr(codex_native_executor, "_DELIVERY_RPC_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setenv(codex_native_executor.CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR, "conv_123")
    requests = []
    delivered = []
    native_running = True
    fail_context = True

    async def handle(websocket: ServerConnection) -> None:
        nonlocal native_running, fail_context
        async for raw in websocket:
            request = json.loads(raw)
            if "id" not in request:
                continue
            method = request["method"]
            requests.append(method)
            if method == "thread/inject_items" and fail_context:
                fail_context = False
                if context_failure == "disconnected":
                    websocket.transport.abort()
                else:
                    await websocket.wait_closed()
                return
            result = {}
            if method == "turn/interrupt":
                native_running = False
            if method == "turn/steer":
                assert request["params"]["expectedTurnId"] == "turn_active"
                delivered.append(request["params"]["input"])
                result = {"turnId": "turn_active"}
            await websocket.send(json.dumps({"id": request["id"], "result": result}))

    async with serve(handle, "127.0.0.1", 0) as server:
        _start_state(tmp_path)
        state = read_bridge_state(tmp_path)
        assert state is not None
        write_bridge_state(
            tmp_path,
            replace(
                state,
                socket_path=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                active_turn_id="turn_active",
            ),
        )
        adapter = ExecutorAdapter(
            executor_factory=lambda: CodexNativeExecutor(bridge_dir=tmp_path)
        )
        app = adapter.build()
        app.state.conversation_id = state.session_id
        app.state.harness_auth_token = "spawn-token"
        now = int(time.time())
        conversation = Conversation(
            id=state.session_id,
            root_conversation_id=state.session_id,
            created_at=now,
            updated_at=now,
            project_id="project_example",
            harness_override="codex-native",
            labels={PROJECT_IDENTITY_LABEL_KEY: "role_example"},
        )
        backlog = RoleBacklog()
        backlog.enabled = lambda: True
        backlog.observe(
            "project_example", "ticket_example", conversation.id, "generation", True, now
        )
        body = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": "continue the work"}],
            },
        )
        responses = []
        outbound = []

        async def capture(response: httpx.Response) -> None:
            await response.aread()
            responses.append(response)
            outbound.append(json.loads(response.request.content)["content"])

        async def forward(client: httpx.AsyncClient) -> None:
            await _forward_native_terminal_message(
                client,
                conversation.id,
                conversation,
                body,
                factory=SimpleNamespace(backlog=backlog),
                native_stream_recovery_supported=True,
            )

        try:
            async with (
                asyncio.timeout(5),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://harness.example.test",
                    headers={"Authorization": "Bearer spawn-token"},
                    event_hooks={"response": [capture]},
                ) as client,
            ):
                with pytest.raises(HTTPException) as rejected:
                    await forward(client)
                assert rejected.value.status_code == 502
                response = responses[0]
                assert response.status_code == 200, response.text
                if adapter._abandoned_executor_cleanup is not None:
                    await adapter._abandoned_executor_cleanup
                assert native_running
                assert "turn/interrupt" not in requests
                assert not delivered
                events = [
                    json.loads(line[5:])
                    for line in response.text.splitlines()
                    if line.startswith("data: {")
                ]
                failed = next(event for event in events if event["type"] == "response.failed")
                assert failed["response"]["error"]["undelivered"] is True
                assert not next(iter(backlog.notes.values())).accepted_at
                assert all(not stall.noted_at for stall in backlog.stalls.values())
                preserved = adapter._executor
                assert preserved is not None

                await forward(client)
                retry = responses[1]
                assert retry.status_code == 200, retry.text
                assert '"response.completed"' in retry.text, retry.text
                assert all(framework_notices(content) for content in outbound)
                assert framework_context_ids(outbound[0]) != framework_context_ids(outbound[1])
                assert next(iter(backlog.notes.values())).accepted_at
                assert delivered == [[{"type": "text", "text": "continue the work"}]]
                assert "turn/start" not in requests
                assert "turn/interrupt" not in requests
                assert native_running
                assert adapter._executor is preserved
        finally:
            await adapter.on_shutdown()


def test_run_turn_leaves_non_connection_connect_failures_unclassified(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Only connection-level connect errors mean "unreachable"; others keep raising."""
    _UnreachableClient.requests = []
    _UnreachableClient.created = []
    _UnreachableClient.error = RuntimeError("initialize rejected")
    _UnreachableClient.closes = 0
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _UnreachableClient,
    )
    _start_state(tmp_path)

    with pytest.raises(RuntimeError, match="initialize rejected"):
        _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    # Unclassified, but the half-open client is still released.
    assert _UnreachableClient.closes == 1


class _HangingClient(_UnreachableClient):
    """Start connecting and never finish, like a handshake that stalls."""

    started: asyncio.Event

    async def connect(self) -> None:
        """
        Signal that connecting began, then wait until cancelled.

        :returns: Never returns.
        """
        type(self).started.set()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_cancel_during_connect_closes_the_half_open_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A cancel mid-connect releases the client, so its reader task is not leaked."""
    _HangingClient.requests = []
    _HangingClient.created = []
    _HangingClient.closes = 0
    _HangingClient.started = asyncio.Event()
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _HangingClient,
    )
    _start_state(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def drive() -> None:
        """Run one turn to completion, discarding its events."""
        async for _event in executor.run_turn(
            [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
            [],
            "",
        ):
            pass

    task = asyncio.create_task(drive())
    await asyncio.wait_for(_HangingClient.started.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _HangingClient.closes == 1
    assert _HangingClient.requests == []


def test_bridge_state_wait_preserves_legacy_and_configured_command_contracts(
    tmp_path: Path,
) -> None:
    """Only an advertised configured-command launch extends the legacy 60s wait."""
    assert codex_native_executor._bridge_state_wait_seconds(tmp_path) == 60.0

    write_bridge_startup_timeout(tmp_path, 120.0)

    assert codex_native_executor._bridge_state_wait_seconds(tmp_path) == 125.0


def test_run_turn_polls_bridge_state_at_fast_startup_interval(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A queued first turn observes state after one 50 ms polling interval."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    sleep_delays: list[float] = []

    async def _publish_state(seconds: float) -> None:
        sleep_delays.append(seconds)
        _start_state(tmp_path)

    monkeypatch.setattr(asyncio, "sleep", _publish_state)
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert sleep_delays == [0.05]
    assert any(isinstance(event, TurnComplete) for event in events)
    assert [method for method, _params in _FakeCodexNativeClient.requests] == ["turn/start"]


def test_run_turn_polls_startup_error_at_fast_startup_interval(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sleep_delays: list[float] = []

    async def _publish_error(seconds: float) -> None:
        sleep_delays.append(seconds)
        write_bridge_startup_error(tmp_path, "app-server exited")

    monkeypatch.setattr(asyncio, "sleep", _publish_error)
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert sleep_delays == [0.05]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].message == "Codex native thread never started: app-server exited"


def test_bridge_state_polling_backs_off_after_fast_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sleep_delays: list[float] = []

    async def _record_until_backoff(seconds: float) -> None:
        sleep_delays.append(seconds)
        if seconds == 0.25:
            write_bridge_startup_error(tmp_path, "test completed")

    monkeypatch.setattr(asyncio, "sleep", _record_until_backoff)
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert sleep_delays[-1] == 0.25
    assert sum(sleep_delays[:-1]) == pytest.approx(2.0)
    assert all(delay == 0.05 for delay in sleep_delays[:-1])
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)


def test_run_turn_waits_for_the_state_when_the_record_clears_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A held message keeps waiting when its record clears before the bridge state appears.

    A sign-in can be recorded and finished between two polls of the hold; the
    runner clears that record before Plan setup and publishes the bridge state
    after it. The message then waits for the state as it would at launch, and
    is sent once, with no error in between.
    """
    _FakeCodexNativeClient.requests = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    polls: list[float] = []

    async def _clear_then_publish(seconds: float) -> None:
        polls.append(seconds)
        if len(polls) == 1:
            clear_bridge_startup_error(tmp_path)
        elif len(polls) == 3:
            _start_state(tmp_path)

    monkeypatch.setattr(asyncio, "sleep", _clear_then_publish)
    write_bridge_startup_error(
        tmp_path, "Codex is still starting.", code=CODEX_STARTUP_PENDING_CODE
    )
    write_bridge_startup_timeout(tmp_path, 120.0)

    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert [type(event) for event in events] == [
        TextChunk,
        ExecutorWait,
        ExecutorWait,
        TurnComplete,
    ]
    # One hold poll, then the bounded wait's fast polls until the state appears.
    assert polls == [0.25, 0.05, 0.05]
    assert [method for method, _params in _FakeCodexNativeClient.requests] == ["turn/start"]


@pytest.mark.asyncio
async def test_interrupt_during_submission_stops_the_turn_codex_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A Stop that races ``turn/start`` interrupts the turn Codex accepts, once its id is known.

    Codex can accept a message before its turn id is recorded. The interrupt
    waits for the submission in flight instead of finding no recorded turn and
    stopping nothing, then interrupts the accepted turn.
    """
    accept_turn = asyncio.Event()
    submitting = asyncio.Event()

    class _SlowAckClient(_FakeCodexNativeClient):
        requests: list[tuple[str, dict[str, Any]]] = []

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "turn/start":
                submitting.set()
                await accept_turn.wait()
            return await super().request(method, params)

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _SlowAckClient
    )
    _start_state(tmp_path)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def _run() -> list[object]:
        return [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}], [], ""
            )
        ]

    turn = asyncio.create_task(_run())
    await asyncio.wait_for(submitting.wait(), timeout=5)
    interrupt = asyncio.create_task(executor.interrupt_session("session"))
    await asyncio.sleep(0)
    assert not interrupt.done()
    accept_turn.set()

    assert await asyncio.wait_for(interrupt, timeout=5) is True
    assert [type(event) for event in await turn] == [TurnComplete]
    accepted = read_bridge_state(tmp_path)
    assert accepted is not None
    assert [method for method, _params in _SlowAckClient.requests] == [
        "turn/start",
        "turn/interrupt",
    ]
    assert _SlowAckClient.requests[1][1] == {
        "threadId": "thread_123",
        "turnId": accepted.active_turn_id,
    }


@pytest.mark.asyncio
async def test_interrupt_does_not_wait_for_a_steer_held_for_compaction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Stop interrupts a compacting turn at once, even while a steer waits for it to settle.

    Only a turn start awaiting Codex's acknowledgment is waited for. A steer
    refused during compaction waits up to a minute for the very turn change the
    interrupt causes, so waiting for it would leave Stop doing nothing meanwhile.
    """

    class _CompactingClient(_FakeCodexNativeClient):
        requests: list[tuple[str, dict[str, Any]]] = []

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "turn/steer":
                type(self).requests.append((method, params))
                raise _compact_steer_refusal()
            return await super().request(method, params)

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _CompactingClient
    )
    _seed_bridge(tmp_path, active_turn_id="turn_compact")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    steer = asyncio.create_task(executor.enqueue_session_message("session", "hello"))
    async with asyncio.timeout(5):
        while not _CompactingClient.requests:
            await asyncio.sleep(0.01)

    try:
        async with asyncio.timeout(2):
            assert await executor.interrupt_session("session") is True
        assert _CompactingClient.requests[-1] == (
            "turn/interrupt",
            {"threadId": "thread_123", "turnId": "turn_compact"},
        )
    finally:
        steer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await steer


def test_a_refused_submission_after_a_late_hold_reports_its_own_cause(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A refusal after the hold reports Codex's cause, not the still-starting record held on.

    The still-starting record can land just after the hold check, so the locked
    read finds it and the message holds again. Once Codex starts, an otherwise
    unclassified ``turn/start`` refusal must fail the turn with that refusal,
    not tell the person their message will still be sent.
    """

    class _RefusingClient(_FakeCodexNativeClient):
        requests: list[tuple[str, dict[str, Any]]] = []

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "turn/start":
                raise CodexAppServerResponseError({"code": -32603, "message": "synthetic refusal"})
            return await super().request(method, params)

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _RefusingClient
    )
    real_state_read = codex_native_executor.read_bridge_state_result
    locked_reads = 0

    def _record_lands_after_the_hold_check(bridge_dir: Path) -> Any:
        nonlocal locked_reads
        locked_reads += 1
        if locked_reads == 1:
            write_bridge_startup_error(
                bridge_dir, "Codex is still starting.", code=CODEX_STARTUP_PENDING_CODE
            )
        return real_state_read(bridge_dir)

    async def _start_codex(_seconds: float) -> None:
        if codex_native_executor.read_bridge_startup_error(tmp_path) is not None:
            _publish_started_thread(tmp_path)

    monkeypatch.setattr(
        codex_native_executor, "read_bridge_state_result", _record_lands_after_the_hold_check
    )
    monkeypatch.setattr(asyncio, "sleep", _start_codex)
    write_bridge_startup_timeout(tmp_path, 120.0)

    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    error = events[-1]
    assert isinstance(error, ExecutorError)
    assert "synthetic refusal" in error.message
    assert error.code != CODEX_STARTUP_PENDING_CODE
    assert "sent once it's ready" not in error.message


def test_stop_as_codex_finishes_starting_submits_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A Stop that lands in the hold's last poll ends the turn before the message is sent.

    The adapter checks for Stop only between events. When the thread starts in
    the same poll the Stop arrived in, the hold still yields once more, so the
    adapter sees the Stop and closes the turn with nothing submitted.
    """
    _FakeCodexNativeClient.requests = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    stopped = False

    async def _stop_while_codex_starts(_seconds: float) -> None:
        nonlocal stopped
        _publish_started_thread(tmp_path)
        stopped = True

    monkeypatch.setattr(asyncio, "sleep", _stop_while_codex_starts)
    write_bridge_startup_error(
        tmp_path, "Codex is still starting.", code=CODEX_STARTUP_PENDING_CODE
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def _drive_like_the_adapter() -> list[object]:
        events: list[object] = []
        turn = executor.run_turn(
            [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}], [], ""
        )
        async for event in turn:
            events.append(event)
            if stopped:
                break
        await turn.aclose()
        return events

    events = asyncio.run(_drive_like_the_adapter())

    assert [type(event) for event in events] == [TextChunk, ExecutorWait, ExecutorWait]
    assert _FakeCodexNativeClient.requests == []


@pytest.mark.parametrize("startup_pending", [False, True], ids=["bounded-wait", "startup-hold"])
@pytest.mark.asyncio
async def test_cancelled_bridge_polling_wait_exits_cleanly(
    tmp_path: Path, startup_pending: bool
) -> None:
    """Cancelling a queued first turn interrupts its polling sleep, also while Codex starts."""
    if startup_pending:
        write_bridge_startup_error(
            tmp_path, "Codex is still starting.", code=CODEX_STARTUP_PENDING_CODE
        )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    events: list[object] = []

    async def _drive() -> None:
        async for event in executor.run_turn(
            [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
            [],
            "",
        ):
            events.append(event)

    task = asyncio.create_task(_drive())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # A held message ends with its notice alone: nothing failed and nothing was sent.
    assert [type(event) for event in events] == (
        [TextChunk, ExecutorWait] if startup_pending else []
    )


@pytest.mark.parametrize(
    ("state_bytes", "status"),
    [
        pytest.param(None, "missing", id="missing"),
        pytest.param(b"\xff", "invalid_encoding", id="invalid-utf8"),
        pytest.param(b"{", "invalid_json", id="invalid-json"),
        pytest.param(
            b'{"session_id":"private-state-content"}', "invalid_state", id="missing-fields"
        ),
    ],
)
def test_run_turn_without_marker_keeps_bounded_legacy_wait(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    state_bytes: bytes | None,
    status: str,
) -> None:
    """The ordinary path retains the existing 60-second nominal bound."""
    sleep_delays: list[float] = []

    async def _count_sleep(seconds: float) -> None:
        sleep_delays.append(seconds)

    if state_bytes is not None:
        (tmp_path / "state.json").write_bytes(state_bytes)
    monkeypatch.setattr(asyncio, "sleep", _count_sleep)
    caplog.set_level(logging.INFO, logger=codex_native_executor.__name__)
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert sum(sleep_delays) == pytest.approx(60.0)
    assert set(sleep_delays) == {0.05, 0.25}
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].message == "Codex native bridge state is missing"
    assert events[0].undelivered is True
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "codex_bridge_state_unavailable"
    ]
    attrs = record.attributes
    assert record.levelno == logging.INFO
    assert attrs["bridge_state_status"] == status
    assert attrs["wait_sleep_ms"] == 60000
    assert attrs["wait_budget_ms"] == 60000
    assert attrs["startup_wait_extended"] is False
    assert attrs["startup_error_present"] is False
    assert "private-state-content" not in str(attrs)
    assert str(tmp_path) not in str(attrs)


@pytest.mark.asyncio
async def test_extended_bridge_wait_does_not_block_concurrent_enqueue(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The configured-command wait remains outside the injection lock."""
    write_bridge_startup_timeout(tmp_path, 120.0)
    sleep_entered = asyncio.Event()
    release_sleep = asyncio.Event()
    sleep_calls = 0

    async def _block_first_sleep(seconds: float) -> None:
        nonlocal sleep_calls
        assert seconds == 0.05
        sleep_calls += 1
        if sleep_calls == 1:
            sleep_entered.set()
            await release_sleep.wait()

    async def _drive_run_turn(executor: CodexNativeExecutor) -> list[Any]:
        events: list[Any] = []
        async for event in executor.run_turn(
            [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
            [],
            "",
        ):
            events.append(event)
        return events

    monkeypatch.setattr(asyncio, "sleep", _block_first_sleep)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    run_turn_task = asyncio.create_task(_drive_run_turn(executor))
    await asyncio.wait_for(sleep_entered.wait(), timeout=5.0)

    accepted = await asyncio.wait_for(
        executor.enqueue_session_message("session", "steer"),
        timeout=5.0,
    )
    write_bridge_startup_error(tmp_path, "test completed")
    release_sleep.set()
    events = await asyncio.wait_for(run_turn_task, timeout=5.0)

    assert accepted is False
    assert sleep_calls == 1
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)


def test_run_turn_honors_marker_published_after_wait_starts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A late persistent marker grants its full allowance exactly once."""
    sleep_delays: list[float] = []

    async def _publish_marker_during_wait(seconds: float) -> None:
        sleep_delays.append(seconds)
        if len(sleep_delays) == 3:
            write_bridge_startup_timeout(tmp_path, 120.0)

    monkeypatch.setattr(asyncio, "sleep", _publish_marker_during_wait)
    caplog.set_level(logging.DEBUG, logger=codex_native_executor.__name__)
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert sum(sleep_delays) == pytest.approx(125.15)
    assert caplog.text.count("by startup marker") == 1
    assert "extended from 60.00 to 125.15 seconds" in caplog.text
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)


def test_run_turn_rechecks_marker_before_reporting_the_generic_miss(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A marker first observed after the wait exhausts still extends it once.

    Boundary race: the runner can publish ``startup_timeout.json`` in the
    instant after the wait loop's final re-read (for example while a steer
    holds the injection lock). The executor must re-read the marker
    immediately before surfacing the generic bridge-state miss and resume its
    bounded wait, instead of reporting the false "never started" failure
    while the forwarder is still inside its advertised budget.
    """
    waited_seconds = 0.0

    async def _count_sleep(seconds: float) -> None:
        nonlocal waited_seconds
        waited_seconds += seconds

    real_read_startup_error = codex_native_executor.read_bridge_startup_error
    marker_published = False

    def _publish_marker_at_the_locked_recheck(bridge_dir: Path) -> str | None:
        nonlocal marker_published
        if waited_seconds >= 60.0 and not marker_published:
            write_bridge_startup_timeout(tmp_path, 120.0)
            marker_published = True
        return real_read_startup_error(bridge_dir)

    monkeypatch.setattr(asyncio, "sleep", _count_sleep)
    monkeypatch.setattr(
        codex_native_executor,
        "read_bridge_startup_error",
        _publish_marker_at_the_locked_recheck,
    )
    caplog.set_level(logging.DEBUG, logger=codex_native_executor.__name__)
    events = _collect_turn_events(CodexNativeExecutor(bridge_dir=tmp_path), "hello")

    assert marker_published
    assert waited_seconds == pytest.approx(185.0)
    assert "extended from 60.00 to 185.00 seconds" in caplog.text
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert error.message == "Codex native bridge state is missing"


@pytest.mark.asyncio
async def test_late_marker_allows_state_after_legacy_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A late marker's full allowance permits state after the legacy deadline."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    waited_seconds = 0.0
    marker_published = False

    async def _publish_marker_then_state(seconds: float) -> None:
        nonlocal marker_published, waited_seconds
        waited_seconds += seconds
        if waited_seconds >= 0.5 and not marker_published:
            write_bridge_startup_timeout(tmp_path, 120.0)
            marker_published = True
        if waited_seconds >= 61.0:
            _start_state(tmp_path)

    monkeypatch.setattr(asyncio, "sleep", _publish_marker_then_state)
    events: list[Any] = []
    async for event in executor.run_turn(
        [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        [],
        "",
    ):
        events.append(event)

    assert 61.0 <= waited_seconds <= 61.25
    assert any(isinstance(event, TurnComplete) for event in events)
    assert [method for method, _params in _FakeCodexNativeClient.requests] == ["turn/start"]


@pytest.mark.asyncio
async def test_run_turn_honors_configured_command_wait_past_legacy_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A delayed wrapped launch can publish state after the legacy wait expires."""
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    write_bridge_startup_timeout(tmp_path, 120.0)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)
    waited_seconds = 0.0

    async def _publish_after_legacy_deadline(seconds: float) -> None:
        nonlocal waited_seconds
        waited_seconds += seconds
        if waited_seconds >= 61.0:
            _start_state(tmp_path)

    monkeypatch.setattr(asyncio, "sleep", _publish_after_legacy_deadline)
    events: list[Any] = []
    async for event in executor.run_turn(
        [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        [],
        "",
    ):
        events.append(event)

    assert 61.0 <= waited_seconds <= 61.25
    assert any(isinstance(event, TurnComplete) for event in events)
    assert [method for method, _params in _FakeCodexNativeClient.requests] == ["turn/start"]


# ── MCP startup: no client-side gate + Stop cancel (issue #2058) ────────


def _seed_bridge(tmp_path: Path, active_turn_id: str | None = None) -> None:
    """
    Write bridge state for the executor under test.

    :param tmp_path: Bridge directory.
    :param active_turn_id: Active turn id to seed, or ``None``.
    """
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_123",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=active_turn_id,
        ),
    )


def test_turn_start_is_not_gated_on_pending_mcp_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    ``turn/start`` dispatches immediately while MCP servers still boot.

    The Codex app-server accepts a mid-startup ``turn/start`` and defers
    its execution until the startup round settles (verified against codex
    0.142.5), so a client-side wait would only add latency — up to its
    full bound when a server hangs. The bounded ``asyncio.timeout`` fails
    this test if a gate sneaks back in.
    """
    from omnigent.harnesses.codex_native.bridge import update_mcp_server_startup

    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _seed_bridge(tmp_path)
    update_mcp_server_startup(tmp_path, "storage-console", "starting")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    async def run() -> list[Any]:
        """
        Drive one turn under a budget any startup gate would blow.

        :returns: Events yielded by the turn.
        """
        events: list[Any] = []
        async with asyncio.timeout(5.0):
            async for event in executor.run_turn(
                [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
                [],
                "",
            ):
                events.append(event)
        return events

    events = asyncio.run(run())

    assert [type(event) for event in events] == [TurnComplete]
    assert [method for method, _ in _FakeCodexNativeClient.requests] == ["turn/start"]


def test_turn_error_names_pending_mcp_servers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A turn failure during MCP startup names the still-pending servers.

    An injection failure this early in the session's life is most often
    the startup itself; without the suffix the user sees a bare transport
    error and has no idea codex is still booting MCP servers.
    """
    from omnigent.harnesses.codex_native.bridge import update_mcp_server_startup

    class _FailingTurnClient(_FakeCodexNativeClient):
        """Fake client whose ``turn/start`` fails like a mid-boot app-server."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """
            Reject ``turn/start``; defer to the base fake otherwise.

            :param method: JSON-RPC method, e.g. ``"turn/start"``.
            :param params: JSON-RPC params.
            :returns: Codex-shaped response payload.
            """
            if method == "turn/start":
                raise RuntimeError("app-server hiccup")
            return await super().request(method, params)

    _FailingTurnClient.requests = []
    _FailingTurnClient.created = []
    _FailingTurnClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FailingTurnClient,
    )
    _seed_bridge(tmp_path)
    update_mcp_server_startup(tmp_path, "storage-console", "starting")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    events = _collect_turn_events(executor, "hi")

    assert [type(event) for event in events] == [ExecutorError]
    assert "MCP startup still waiting on storage-console" in events[0].message

    from omnigent.debug_logging import record_to_row

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "Codex native turn injection failed"
    ]
    assert len(records) == 1
    row = record_to_row(records[0], source="runner")
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert row["session_id"] == state.session_id
    assert row["event_name"] == "codex_turn_injection_failed"
    assert row["attributes"]["thread_id"] == state.thread_id
    assert row["attributes"]["exception_type"] == "RuntimeError"
    assert str(tmp_path) not in json.dumps(row["attributes"])


def test_interrupt_with_active_turn_and_pending_mcp_stops_both(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Stop during a startup-deferred turn interrupts the turn AND the startup.

    Codex holds a mid-startup turn until the MCP round settles, so
    stopping only the turn would leave the user watching a startup they
    asked to stop. The startup interrupt (empty turn id) is sent first and
    best-effort, then the recorded turn is interrupted.
    """
    from omnigent.harnesses.codex_native.bridge import read_mcp_startup, update_mcp_server_startup

    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_active")
    update_mcp_server_startup(tmp_path, "storage-console", "starting")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    interrupted = asyncio.run(executor.interrupt_session("key"))

    assert interrupted is True
    assert _FakeCodexNativeClient.requests == [
        ("turn/interrupt", {"threadId": "thread_123", "turnId": ""}),
        ("turn/interrupt", {"threadId": "thread_123", "turnId": "turn_active"}),
    ]
    assert read_mcp_startup(tmp_path)["storage-console"]["status"] == "cancelled"


def test_interrupt_with_no_active_turn_cancels_mcp_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Stop during MCP startup cancels it instead of no-oping.

    With no active turn id recorded, ``interrupt_session`` used to return
    ``False`` and the user's Stop did nothing while Codex was wedged on a
    slow MCP server. It must flip the pending servers to ``cancelled``
    (unblocking the first-turn gate) and send Codex the TUI's startup
    interrupt: ``turn/interrupt`` with an empty turn id.
    """
    from omnigent.harnesses.codex_native.bridge import read_mcp_startup, update_mcp_server_startup

    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _seed_bridge(tmp_path, active_turn_id=None)
    update_mcp_server_startup(tmp_path, "storage-console", "starting")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    interrupted = asyncio.run(executor.interrupt_session("key"))

    assert interrupted is True
    assert _FakeCodexNativeClient.requests == [
        ("turn/interrupt", {"threadId": "thread_123", "turnId": ""})
    ]
    assert read_mcp_startup(tmp_path)["storage-console"]["status"] == "cancelled"


def test_interrupt_with_no_active_turn_and_no_pending_mcp_is_noop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Stop with nothing running and nothing starting stays a no-op.

    An idle session must not send spurious ``turn/interrupt`` requests to
    the app-server on every Stop press.
    """
    _FakeCodexNativeClient.requests = []
    _FakeCodexNativeClient.created = []
    _FakeCodexNativeClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _FakeCodexNativeClient,
    )
    _seed_bridge(tmp_path, active_turn_id=None)
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    interrupted = asyncio.run(executor.interrupt_session("key"))

    assert interrupted is False
    assert _FakeCodexNativeClient.requests == []


@pytest.mark.parametrize(
    "message",
    [
        "no active turn to interrupt",
        "expected active turn id turn_gone but found turn_new",
    ],
)
def test_interrupt_tolerates_stale_active_turn_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    message: str,
) -> None:
    """Interrupting a turn that ended or was replaced is not a failure."""

    class _MismatchInterruptClient(_FakeCodexNativeClient):
        """Reject the recorded-turn interrupt with the mismatch error."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """Fail only the recorded-turn interrupt; accept everything else."""
            type(self).requests.append((method, params))
            if method == "turn/interrupt" and params["turnId"] == "turn_gone":
                raise CodexAppServerResponseError(
                    {
                        "code": -32600,
                        "message": message,
                    }
                )
            return {"result": {}}

    _MismatchInterruptClient.requests = []
    _MismatchInterruptClient.created = []
    _MismatchInterruptClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _MismatchInterruptClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_gone")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    interrupted = asyncio.run(executor.interrupt_session("key"))

    assert interrupted is True
    assert _MismatchInterruptClient.requests == [
        ("turn/interrupt", {"threadId": "thread_123", "turnId": "turn_gone"}),
    ]
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id is None, (
        f"the authoritatively superseded turn record must be cleared; bridge={state!r}"
    )


class _RefusedInterruptClient(_FakeCodexNativeClient):
    """Reject a recorded-turn interrupt with an unrelated app-server error."""

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """
        Reject a non-empty ``turn/interrupt``; defer to the base fake otherwise.

        :param method: JSON-RPC method, e.g. ``"turn/interrupt"``.
        :param params: JSON-RPC params.
        :returns: Codex-shaped response payload.
        """
        if method == "turn/interrupt" and params.get("turnId"):
            type(self).requests.append((method, params))
            raise CodexAppServerResponseError({"code": -32600, "message": "thread not found"})
        return await super().request(method, params)


def test_interrupt_reraises_unrelated_rejections(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Only the superseded-turn mismatch is tolerated; other rejections raise.

    A genuinely failed interrupt (any error other than "the recorded turn
    is no longer the active one") must keep propagating so callers can
    log and bound it — the tolerance must not become blanket swallowing.
    """
    _RefusedInterruptClient.requests = []
    _RefusedInterruptClient.created = []
    _RefusedInterruptClient.next_turn = 1
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
        _RefusedInterruptClient,
    )
    _seed_bridge(tmp_path, active_turn_id="turn_active")
    executor = CodexNativeExecutor(bridge_dir=tmp_path)

    with pytest.raises(CodexAppServerResponseError, match="thread not found"):
        asyncio.run(executor.interrupt_session("key"))

    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_active", (
        f"an unexplained rejection must not clear the recorded turn; bridge={state!r}"
    )
