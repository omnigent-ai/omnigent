"""Native submission recovery requires an exact persisted input receipt."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.server import ServerConnection, serve

import omnigent.inner.codex_native_executor as native_executor
from omnigent.harnesses.codex_native.app_server import CodexAppServerClient, CodexParams
from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    read_bridge_startup_failure,
    read_bridge_state,
    write_bridge_state,
)
from omnigent.inner.codex_native_executor import CodexNativeExecutor
from omnigent.inner.executor import InjectionDeliveryAmbiguous
from omnigent.native.input_diagnostics import input_delivery_scope
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.server.schemas import CreateResponseRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["turn/start", "turn/steer"])
@pytest.mark.parametrize(
    "receipt_kind",
    [
        "exact",
        "native-failed",
        "old-cli-no-id",
        "same-text-other-id",
        "wrong-thread",
        "different-turn",
        "missing-item-id",
        "wrong-item-type",
        "session-before-read",
        "thread-during-read",
        "socket-during-read",
        "read-failure",
        "read-timeout",
        "cancel-read",
        "no-server-id",
        "explicit-rejection",
        "reply-timeout-exact",
        "reply-timeout-other-id",
        "reply-timeout-session-replaced",
        "reply-timeout-close-blocked-exact",
        "reply-timeout-close-blocked-other-id",
        "reply-timeout-close-blocked-missing-id",
        "reply-timeout-close-blocked-thread-during-read",
        "reply-timeout-close-blocked-session-replaced",
        "reply-timeout-close-blocked-cancel-read",
        "reply-timeout-close-blocked-cancel-connect",
    ],
)
async def test_native_receipt_requires_exact_delivery_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, receipt_kind: str
) -> None:
    """Only an owned input receipt recovers a lost reply; text and refusal never do."""
    requests: list[str] = []
    ordering: list[str] = []
    read_waiting = asyncio.Event()
    receipt_file = tmp_path / "native-history.json"
    release_old_transport = asyncio.Event()
    paused_connections: list[ServerConnection] = []
    connect_fault_installed = False
    confirmed = receipt_kind in {
        "exact",
        "native-failed",
        "reply-timeout-exact",
        "reply-timeout-close-blocked-exact",
    } or (receipt_kind == "different-turn" and method == "turn/start")
    close_blocked = "close-blocked" in receipt_kind
    reply_timeout = receipt_kind.startswith("reply-timeout-")
    if reply_timeout:
        monkeypatch.setattr(native_executor, "_DELIVERY_RPC_TIMEOUT_SECONDS", 0.1, raising=False)
    if receipt_kind == "read-timeout":
        monkeypatch.setattr(native_executor, "_DELIVERY_RECEIPT_TIMEOUT_SECONDS", 0.05)
    if close_blocked:
        monkeypatch.setattr(native_executor, "_DELIVERY_RECEIPT_TIMEOUT_SECONDS", 0.1)

    async def handle(websocket: ServerConnection) -> None:
        nonlocal connect_fault_installed
        async for raw in websocket:
            request = json.loads(raw)
            if "id" not in request:
                continue
            rpc_method = request["method"]
            requests.append(rpc_method)
            if (
                receipt_kind == "reply-timeout-close-blocked-cancel-connect"
                and rpc_method == "initialize"
                and receipt_file.exists()
                and not connect_fault_installed
            ):
                connect_fault_installed = True
                read_waiting.set()
                await websocket.wait_closed()
                return
            if rpc_method == method:
                native_id = request["params"].get("clientUserMessageId")
                if receipt_kind in {"old-cli-no-id", "reply-timeout-close-blocked-missing-id"}:
                    native_id = None
                elif receipt_kind in {
                    "same-text-other-id",
                    "reply-timeout-other-id",
                    "reply-timeout-close-blocked-other-id",
                }:
                    native_id = "d" * 32
                receipt_file.write_text(
                    json.dumps(
                        {
                            "thread": {
                                "id": "thread_other"
                                if receipt_kind == "wrong-thread"
                                else "thread_receipt",
                                "turns": [
                                    {
                                        "id": "turn_other"
                                        if receipt_kind == "different-turn"
                                        else "turn_accepted",
                                        "status": "failed"
                                        if receipt_kind == "native-failed"
                                        else "inProgress",
                                        "items": [
                                            {
                                                "type": "agentMessage"
                                                if receipt_kind == "wrong-item-type"
                                                else "userMessage",
                                                "id": ""
                                                if receipt_kind == "missing-item-id"
                                                else "item_accepted",
                                                "clientId": native_id,
                                                "content": [{"type": "text", "text": "same text"}],
                                            }
                                        ],
                                    }
                                ],
                            }
                        }
                    )
                )
                ordering.append("native_receipt_persisted")
                # The forwarder may already have moved to another turn before RPC recovery.
                state = read_bridge_state(tmp_path)
                assert state is not None
                state = replace(state, active_turn_id="turn_newer")
                if receipt_kind in {
                    "session-before-read",
                    "reply-timeout-session-replaced",
                    "reply-timeout-close-blocked-session-replaced",
                }:
                    state = replace(state, session_id="conv_other")
                write_bridge_state(tmp_path, state)
                if receipt_kind == "explicit-rejection":
                    await websocket.send(
                        json.dumps(
                            {
                                "id": request["id"],
                                "error": {"code": -32603, "message": "explicit refusal"},
                            }
                        )
                    )
                    continue
                ordering.append("rpc_reply_lost")
                if close_blocked:
                    websocket.transport.pause_reading()
                    paused_connections.append(websocket)
                    await release_old_transport.wait()
                    websocket.transport.resume_reading()
                    await websocket.wait_closed()
                    return
                if reply_timeout:
                    await websocket.wait_closed()
                    return
                websocket.transport.abort()
                return
            result = json.loads(receipt_file.read_text()) if rpc_method == "thread/read" else {}
            if rpc_method == "thread/read":
                ordering.append("receipt_read")
                read_waiting.set()
                if receipt_kind in {
                    "read-timeout",
                    "cancel-read",
                    "reply-timeout-close-blocked-cancel-read",
                }:
                    await websocket.wait_closed()
                    return
                if receipt_kind == "read-failure":
                    websocket.transport.abort()
                    return
                state = read_bridge_state(tmp_path)
                assert state is not None
                if receipt_kind in {
                    "thread-during-read",
                    "reply-timeout-close-blocked-thread-during-read",
                }:
                    write_bridge_state(tmp_path, replace(state, thread_id="thread_other"))
                elif receipt_kind == "socket-during-read":
                    write_bridge_state(tmp_path, replace(state, socket_path="ws://127.0.0.1:9"))
            await websocket.send(json.dumps({"id": request["id"], "result": result}))

    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        write_bridge_state(
            tmp_path,
            CodexNativeBridgeState(
                session_id="conv_receipt",
                thread_id="thread_receipt",
                socket_path=f"ws://127.0.0.1:{port}",
                codex_home=str(tmp_path),
                active_turn_id="turn_accepted" if method == "turn/steer" else None,
            ),
        )
        executor = CodexNativeExecutor(bridge_dir=tmp_path)
        adapter = ExecutorAdapter(executor_factory=lambda: executor)
        request = CreateResponseRequest(
            model="test-agent",
            input="same text",
            input_stable_id="a" * 32,
            pending_id="pending_" + "b" * 32,
            delivery_attempt_id=None if receipt_kind == "no-server-id" else "c" * 32,
        )
        ctx = TurnContext(
            response_id="resp_receipt", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
        )
        cancel_task: asyncio.Task[None] | None = None
        try:
            if receipt_kind in {
                "cancel-read",
                "reply-timeout-close-blocked-cancel-read",
                "reply-timeout-close-blocked-cancel-connect",
            }:
                cancel_task = asyncio.create_task(adapter.run_turn(request, ctx))
                await asyncio.wait_for(read_waiting.wait(), timeout=5)
                cancel_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancel_task
            elif confirmed:
                await asyncio.wait_for(adapter.run_turn(request, ctx), timeout=5)
            else:
                expected = (
                    "explicit refusal"
                    if receipt_kind == "explicit-rejection"
                    else "may already be running"
                )
                with pytest.raises(RuntimeError, match=expected):
                    await asyncio.wait_for(adapter.run_turn(request, ctx), timeout=5)
        finally:
            release_old_transport.set()
            for websocket in paused_connections:
                websocket.transport.resume_reading()
            if cancel_task is not None:
                if not cancel_task.done():
                    cancel_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError):
                    await cancel_task
            if adapter._abandoned_executor_cleanup is not None:
                await adapter._abandoned_executor_cleanup

    assert requests.count(method) == 1
    should_probe = receipt_kind not in {
        "session-before-read",
        "no-server-id",
        "explicit-rejection",
        "reply-timeout-session-replaced",
        "reply-timeout-close-blocked-session-replaced",
        "reply-timeout-close-blocked-cancel-connect",
    }
    assert requests.count("thread/read") == int(should_probe)
    if receipt_kind not in {
        "explicit-rejection",
        "cancel-read",
        "reply-timeout-close-blocked-cancel-read",
        "reply-timeout-close-blocked-cancel-connect",
    }:
        assert "turn/interrupt" not in requests
    if confirmed:
        assert ordering == ["native_receipt_persisted", "rpc_reply_lost", "receipt_read"]
    receipt = json.loads(receipt_file.read_text())
    if confirmed:
        assert receipt["thread"]["turns"][0]["items"][0]["clientId"] == "c" * 32
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.session_id == (
        "conv_other"
        if receipt_kind
        in {
            "session-before-read",
            "reply-timeout-session-replaced",
            "reply-timeout-close-blocked-session-replaced",
        }
        else "conv_receipt"
    )
    assert state.thread_id == (
        "thread_other"
        if receipt_kind in {"thread-during-read", "reply-timeout-close-blocked-thread-during-read"}
        else "thread_receipt"
    )
    assert state.socket_path == (
        "ws://127.0.0.1:9" if receipt_kind == "socket-during-read" else f"ws://127.0.0.1:{port}"
    )
    assert state.active_turn_id == "turn_newer"
    assert read_bridge_startup_failure(tmp_path) is None


def _lost_reply_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CodexAppServerClient, AsyncMock, AsyncMock, CodexNativeBridgeState]:
    """Bridge-owned state plus a client whose next RPC loses its reply."""
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    request = AsyncMock(side_effect=ConnectionResetError("reply lost"))
    connect = AsyncMock()
    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(client, "connect", connect)
    state = CodexNativeBridgeState(
        session_id="conv_receipt",
        thread_id="thread_receipt",
        socket_path="ws://127.0.0.1:9",
        codex_home=str(tmp_path),
    )
    write_bridge_state(tmp_path, state)
    return client, request, connect, state


@pytest.mark.asyncio
async def test_mismatched_request_thread_cannot_reconcile_from_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrelated requested thread cannot borrow an exact receipt from bridge history."""
    client, request, connect, state = _lost_reply_setup(tmp_path, monkeypatch)
    with input_delivery_scope({"delivery_attempt_id": "c" * 32}):
        with pytest.raises(InjectionDeliveryAmbiguous):
            await native_executor._native_delivery_request_once(
                client,
                "turn/start",
                {"threadId": "thread_other", "input": []},
                state,
                bridge_dir=tmp_path,
            )
    request.assert_awaited_once_with("turn/start", {"threadId": "thread_other", "input": []})
    connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_shell_command_lost_reply_never_probes_for_a_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell ack has no userMessage item, so no idempotency key or receipt read applies."""
    client, request, connect, state = _lost_reply_setup(tmp_path, monkeypatch)
    params: CodexParams = {"threadId": "thread_receipt", "command": "ls"}
    with input_delivery_scope({"delivery_attempt_id": "c" * 32}):
        with pytest.raises(InjectionDeliveryAmbiguous):
            await native_executor._native_delivery_request_once(
                client, "thread/shellCommand", params, state, bridge_dir=tmp_path
            )
    request.assert_awaited_once_with("thread/shellCommand", params)
    connect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("read_number", [1, 2])
@pytest.mark.parametrize("stop", ["timeout", "cancel"])
async def test_receipt_binding_read_does_not_block_deadline_or_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_number: int, stop: str
) -> None:
    """A stalled ownership read cannot hold the loop or confirm a late receipt."""
    client, request, connect, state = _lost_reply_setup(tmp_path, monkeypatch)
    request.side_effect = None
    request.return_value = {
        "result": {
            "thread": {
                "id": state.thread_id,
                "turns": [
                    {
                        "id": "turn_accepted",
                        "items": [{"type": "userMessage", "id": "item", "clientId": "receipt"}],
                    }
                ],
            }
        }
    }
    loop = asyncio.get_running_loop()
    read_started = asyncio.Event()
    release_read = threading.Event()
    read_finished = threading.Event()
    original_read = Path.read_text
    reads = 0

    def delayed_read(path: Path, *args, **kwargs) -> str:
        nonlocal reads
        if path == tmp_path / "state.json":
            reads += 1
            if reads == read_number:
                loop.call_soon_threadsafe(read_started.set)
                try:
                    assert release_read.wait(2), "ownership read blocked the event loop"
                finally:
                    read_finished.set()
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", delayed_read)
    monkeypatch.setattr(
        native_executor, "_DELIVERY_RECEIPT_TIMEOUT_SECONDS", 0.1 if stop == "timeout" else 5
    )
    task = asyncio.create_task(
        native_executor._read_native_delivery_receipt(
            client,
            state,
            bridge_dir=tmp_path,
            client_message_id="receipt",
            requested_turn_id=None,
        )
    )
    try:
        await asyncio.wait_for(read_started.wait(), 1)
        assert not release_read.is_set()
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            assert await asyncio.wait_for(task, 1) is None
        assert not release_read.is_set()
        assert request.await_count == read_number - 1
        assert connect.await_count == read_number - 1
    finally:
        release_read.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(read_finished.wait, 2)
        await client.close()
    assert task.cancelled() if stop == "cancel" else task.result() is None
