"""Client tests for Codex app server."""

from __future__ import annotations

import asyncio
import json
import traceback
from typing import cast
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

from omnigent.harnesses.codex_native import app_server
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
)


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        (-32600, "no active turn to steer", True),
        (-32600, "no active turn to interrupt", True),
        (-32600, " NO ACTIVE TURN TO INTERRUPT ", True),
        (-32600, "expected active turn id `turn_a` but found `turn_b`", True),
        (-32600, "expected active turn id turn_a but found turn_b", True),
        (-32600, "thread not found", False),
        (-32600, "invalid turn id", False),
        (-32600, "expected active turn id", False),
        (-32600, "cannot steer a review turn", False),
        (-32603, "no active turn to interrupt", False),
        (-32603, "expected active turn id turn_a but found turn_b", False),
        (-32600, None, False),
    ],
)
def test_is_stale_active_turn_error(code: int, message: str | None, expected: bool) -> None:
    error = CodexAppServerResponseError({"code": code, "message": message})
    assert app_server.is_stale_active_turn_error(error) is expected


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        (-32600, "no active turn to steer", True),
        (-32600, "no active turn to interrupt", True),
        (-32600, " NO ACTIVE TURN TO INTERRUPT ", True),
        (-32600, "expected active turn id turn_a but found turn_b", False),
        (-32600, "expected active turn id `turn_a` but found `turn_b`", False),
        (-32600, "thread not found", False),
        (-32603, "no active turn to interrupt", False),
        (-32600, None, False),
    ],
)
def test_is_no_active_turn_error(code: int, message: str | None, expected: bool) -> None:
    """Only a genuinely-ended turn qualifies; a superseded turn does not."""
    error = CodexAppServerResponseError({"code": code, "message": message})
    assert app_server.is_no_active_turn_error(error) is expected


@pytest.mark.parametrize(
    ("code", "message", "turn_kind", "expected"),
    [
        (-32600, "cannot steer a compact turn", "compact", True),
        (-32600, "cannot steer a compact turn", "review", False),
        (-32600, "cannot steer a compact turn", None, False),
        (-32603, "cannot steer a compact turn", "compact", False),
        (-32600, "cannot steer a review turn", "compact", False),
        (
            -32603,
            "failed to submit turn input: ActiveTurnNotSteerable { turn_kind: Compact }",
            None,
            True,
        ),
        (
            -32600,
            "failed to submit turn input: ActiveTurnNotSteerable { turn_kind: Compact }",
            None,
            False,
        ),
        (
            -32603,
            "failed to submit turn input: ActiveTurnNotSteerable { turn_kind: Review }",
            None,
            False,
        ),
        (-32603, "ActiveTurnNotSteerable { turn_kind: Compact }", None, False),
        (-32603, "failed to submit turn input: other internal error", None, False),
        (-32603, None, None, False),
    ],
)
def test_is_compaction_steer_refusal(
    code: int, message: str | None, turn_kind: str | None, expected: bool
) -> None:
    error: dict[str, object] = {"code": code, "message": message}
    if turn_kind is not None:
        error["data"] = {"codexErrorInfo": {"activeTurnNotSteerable": {"turnKind": turn_kind}}}
    assert app_server.is_compaction_steer_refusal(CodexAppServerResponseError(error)) is expected
    assert app_server.is_compaction_start_refusal(CodexAppServerResponseError(error)) is (
        expected and code == -32603
    )


@pytest.mark.parametrize("method", ["turn/start", "turn/steer"])
async def test_rejected_request_traceback_identifies_rpc(method: str) -> None:
    """RPC errors keep their structured payload and add only request identity."""
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:12345")
    websocket = AsyncMock(spec=ClientConnection)
    client._ws = cast(ClientConnection, websocket)
    error = {"code": -32600, "message": "invalid turn id"}

    async def reject_request(raw: str) -> None:
        envelope = json.loads(raw)
        request_id = envelope["id"]
        client._pending_requests.pop(request_id).set_result({"id": request_id, "error": error})

    websocket.send.side_effect = reject_request
    params = {"input": [{"text": "private prompt"}]}
    with pytest.raises(CodexAppServerResponseError) as caught:
        await client.request(method, params)

    exc = caught.value
    assert exc.error is error
    assert exc.code == -32600
    assert exc.message == "invalid turn id"
    assert str(exc) == str(error)
    assert exc.__notes__ == [f"Codex app-server RPC: method={method} request_id=1"]
    rendered = "".join(traceback.format_exception(exc))
    assert exc.__notes__[0] in rendered
    assert "private prompt" not in rendered


async def test_client_tracks_threads_it_started_or_resumed() -> None:
    """Only successful thread starts and resumes make the connection receive notifications."""
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:12345")
    websocket = AsyncMock(spec=ClientConnection)
    client._ws = cast(ClientConnection, websocket)
    replies: list[dict[str, object]] = [
        {"error": {"code": -32600, "message": "thread not found"}},
        {"result": {"thread": {"id": "thread_read"}}},
        {"result": {"thread": {"id": "thread_started"}}},
        {"result": {}},
    ]

    async def reply(raw: str) -> None:
        request_id = json.loads(raw)["id"]
        client._pending_requests.pop(request_id).set_result({"id": request_id, **replies.pop(0)})

    websocket.send.side_effect = reply
    with pytest.raises(CodexAppServerResponseError):
        await client.request("thread/resume", {"threadId": "thread_missing"})
    await client.request("thread/read", {"threadId": "thread_read"})
    await client.request("thread/start", {})
    await client.request("thread/resume", {"threadId": "thread_resumed"})

    assert not client.is_subscribed_to_thread("thread_missing")
    assert not client.is_subscribed_to_thread("thread_read")
    assert client.is_subscribed_to_thread("thread_started")
    assert client.is_subscribed_to_thread("thread_resumed")


async def test_reconnect_forgets_threads_subscribed_on_the_previous_connection() -> None:
    """A new connection receives no thread notifications until it starts or resumes one."""

    async def handle(websocket: ServerConnection) -> None:
        async for raw in websocket:
            message = json.loads(raw)
            if "id" in message:
                await websocket.send(json.dumps({"id": message["id"], "result": {}}))

    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = CodexAppServerClient(ws_url=f"ws://127.0.0.1:{port}")
        try:
            await client.connect()
            await client.request("thread/resume", {"threadId": "thread_123"})
            assert client.is_subscribed_to_thread("thread_123")
            await client.close()
            await client.connect()
            assert not client.is_subscribed_to_thread("thread_123")
        finally:
            await client.close()


async def test_discard_transport_closes_only_the_failed_connection() -> None:
    """A stalled close cannot retain the failed connection or affect another client."""
    paused: list[ServerConnection] = []
    release = asyncio.Event()
    fault_installed = asyncio.Event()

    async def handle(websocket: ServerConnection) -> None:
        name = ""
        async for raw in websocket:
            message = json.loads(raw)
            if "id" not in message:
                continue
            if message["method"] == "initialize":
                name = message["params"]["clientInfo"]["name"]
            await websocket.send(json.dumps({"id": message["id"], "result": {}}))
            if message["method"] == "thread/read" and name == "failed-transport":
                websocket.transport.pause_reading()
                paused.append(websocket)
                fault_installed.set()
                await release.wait()
                websocket.transport.resume_reading()
                await websocket.wait_closed()
                return

    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = CodexAppServerClient(
            ws_url=f"ws://127.0.0.1:{port}", client_name="failed-transport"
        )
        other = CodexAppServerClient(
            ws_url=f"ws://127.0.0.1:{port}", client_name="other-transport"
        )
        try:
            await client.connect()
            await other.connect()
            await client.request("thread/read", {"threadId": "thread_failed"})
            await asyncio.wait_for(fault_installed.wait(), timeout=2)

            client.discard_transport()

            await asyncio.wait_for(client.close(), timeout=0.5)
            response = await other.request("thread/read", {"threadId": "thread_other"})
            assert response["result"] == {}
        finally:
            release.set()
            for websocket in paused:
                websocket.transport.resume_reading()
            await client.close()
            await other.close()


@pytest.mark.parametrize(
    "reader_error", [ConnectionClosedError(None, None), ConnectionClosedOK(None, None)]
)
async def test_client_close_cleans_up_after_reader_disconnect(reader_error: Exception) -> None:
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:12345")
    websocket = AsyncMock(spec=ClientConnection)
    client._ws = cast(ClientConnection, websocket)

    async def fail_reader() -> None:
        raise reader_error

    reader = asyncio.create_task(fail_reader())
    client._reader_task = reader
    pending = asyncio.get_running_loop().create_future()
    client._pending_requests[1] = pending
    await asyncio.sleep(0)
    assert reader.done()

    await client.close()

    assert pending.cancelled()
    assert client._pending_requests == {}
    assert client._reader_task is None
    assert client._ws is None
    websocket.close.assert_awaited_once()
    await client.close()
    websocket.close.assert_awaited_once()


async def test_client_close_preserves_reader_bug_after_cleanup() -> None:
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:12345")
    websocket = AsyncMock(spec=ClientConnection)
    client._ws = cast(ClientConnection, websocket)

    async def fail_reader() -> None:
        raise ValueError("invalid event payload")

    reader = asyncio.create_task(fail_reader())
    client._reader_task = reader
    pending = asyncio.get_running_loop().create_future()
    client._pending_requests[1] = pending
    await asyncio.sleep(0)

    with pytest.raises(ValueError, match="invalid event payload"):
        await client.close()

    assert pending.cancelled()
    assert client._pending_requests == {}
    assert client._reader_task is None
    assert client._ws is None
    websocket.close.assert_awaited_once()


async def test_client_close_clears_state_when_websocket_close_fails() -> None:
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:12345")
    websocket = AsyncMock(spec=ClientConnection)
    websocket.close.side_effect = ValueError("close failed")
    client._ws = cast(ClientConnection, websocket)
    reader = asyncio.create_task(asyncio.sleep(60))
    client._reader_task = reader
    pending = asyncio.get_running_loop().create_future()
    client._pending_requests[1] = pending

    with pytest.raises(ValueError, match="close failed"):
        await client.close()

    assert reader.cancelled()
    assert pending.cancelled()
    assert client._pending_requests == {}
    assert client._reader_task is None
    assert client._ws is None
