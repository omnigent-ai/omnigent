"""Stopping a streaming workspace read on the host when its caller leaves the server.

Only the reads in ``CANCELLABLE_STREAMS`` are ever stopped; a write or any other call runs on
to its end, as it always has.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast

import pytest
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    ListDirectoryRequest,
    SearchTextRequest,
)
from omnigent.host import workspace_service
from omnigent.host.frames import (
    HostHelloFrame,
    HostWorkspaceCallFrame,
    HostWorkspaceCancelFrame,
    HostWorkspaceReplyFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.workspace_methods import CANCELLABLE_STREAMS, WORKSPACE_METHODS
from omnigent.server import workspace_api
from omnigent.server.host_registry import HostConnection, HostRegistry, deliver_workspace_reply
from omnigent.server.workspace_api import HostTarget, HostWorkspaceService
from tests._helpers.polling import poll_until_async
from tests.host.test_connect import _make_host_process


def test_a_cancel_frame_round_trips() -> None:
    decoded = decode_host_frame(encode_host_frame(HostWorkspaceCancelFrame("req_1")))

    assert decoded == HostWorkspaceCancelFrame("req_1")


def test_only_streaming_reads_can_be_cancelled() -> None:
    for name in CANCELLABLE_STREAMS:
        method = WORKSPACE_METHODS[name]
        assert method.streaming and not method.pull_request, name


class _Tunnel:
    """The server's side of one host connection: what it sends, and the call to answer."""

    def __init__(self, tmp_path: Path) -> None:
        self.registry = HostRegistry()
        hello = HostHelloFrame(version="t", frame_protocol_version=1, name="ws")
        self.conn: HostConnection = self.registry.register(
            "host_ws",
            object(),  # type: ignore[arg-type]
            hello,
            owner=None,
        )
        self.sent: list[object] = []
        self.registry.send_text = self._send  # type: ignore[method-assign]
        self.service = HostWorkspaceService(
            HostTarget(self.registry, self.conn, str(tmp_path)), content_search=True
        )

    def _send(self, _conn: HostConnection, text: str) -> None:
        self.sent.append(decode_host_frame(text))

    def call(self) -> HostWorkspaceCallFrame:
        calls = [frame for frame in self.sent if isinstance(frame, HostWorkspaceCallFrame)]
        assert len(calls) == 1
        return calls[0]

    def cancels(self) -> list[HostWorkspaceCancelFrame]:
        return [frame for frame in self.sent if isinstance(frame, HostWorkspaceCancelFrame)]

    def reply(self, *, done: bool = False) -> None:
        message = workspace_api.WORKSPACE_METHODS["SearchText"].response_type().SerializeToString()
        frame = HostWorkspaceReplyFrame(self.call().request_id, message=message, done=done)
        deliver_workspace_reply(self.conn, frame)


async def test_a_streaming_read_whose_caller_leaves_is_cancelled_on_the_host(
    tmp_path: Path,
) -> None:
    tunnel = _Tunnel(tmp_path)
    stream = tunnel.service.search_text(SearchTextRequest(query="needle"), None)  # type: ignore[arg-type]
    first = asyncio.ensure_future(anext(stream))
    await poll_until_async(lambda: tunnel.conn.pending_workspace_calls, timeout_s=5)
    tunnel.reply()
    await first

    await cast("AsyncGenerator[object, None]", stream).aclose()  # the browser closed the panel

    assert tunnel.cancels() == [HostWorkspaceCancelFrame(tunnel.call().request_id)]
    assert not tunnel.conn.pending_workspace_calls


async def test_a_streaming_read_that_finished_sends_no_cancel(tmp_path: Path) -> None:
    tunnel = _Tunnel(tmp_path)
    stream = tunnel.service.search_text(SearchTextRequest(query="needle"), None)  # type: ignore[arg-type]
    collected = asyncio.ensure_future(_drain(stream))
    await poll_until_async(lambda: tunnel.conn.pending_workspace_calls, timeout_s=5)
    tunnel.reply(done=True)
    await collected

    assert tunnel.cancels() == []


async def test_a_streaming_read_that_times_out_is_cancelled_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_replies(monkeypatch)
    tunnel = _Tunnel(tmp_path)
    stream = tunnel.service.search_text(SearchTextRequest(query="needle"), None)  # type: ignore[arg-type]

    with pytest.raises(ConnectError):
        await _drain(stream)

    assert tunnel.cancels() == [HostWorkspaceCancelFrame(tunnel.call().request_id)]


async def test_a_unary_call_whose_caller_leaves_or_times_out_runs_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tunnel = _Tunnel(tmp_path)
    call = asyncio.ensure_future(tunnel.service.list_directory(ListDirectoryRequest(), None))  # type: ignore[arg-type]
    await poll_until_async(lambda: tunnel.conn.pending_workspace_calls, timeout_s=5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    _short_replies(monkeypatch)
    with pytest.raises(ConnectError):
        await tunnel.service.list_directory(ListDirectoryRequest(), None)  # type: ignore[arg-type]

    assert tunnel.cancels() == []


@pytest.mark.parametrize("method", ["CreateComment", "MergePullRequest", "UploadPullRequestImage"])
async def test_a_write_whose_caller_leaves_or_times_out_is_never_cancelled(
    tmp_path: Path, method: str
) -> None:
    """Every write reaches the host through `_forward` without asking to be cancelled."""
    tunnel = _Tunnel(tmp_path)
    request = WORKSPACE_METHODS[method].request_type() if method in WORKSPACE_METHODS else None
    forwarded = tunnel.service._forward(
        method,
        request or ListDirectoryRequest(),
        unconfirmed="It may have been made",
        timeout=0.05,
    )

    with pytest.raises(ConnectError):
        await _drain(forwarded)
    left = tunnel.service._forward(method, request or ListDirectoryRequest())
    pending = asyncio.ensure_future(anext(left))
    await poll_until_async(lambda: tunnel.conn.pending_workspace_calls, timeout_s=5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await left.aclose()

    assert tunnel.cancels() == []


def _short_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every forwarded call waits 50 ms for each reply instead of the usual 30 s."""
    forward = HostWorkspaceService._forward

    def quick(self: HostWorkspaceService, *args: Any, **kwargs: Any) -> Any:
        kwargs["timeout"] = 0.05
        return forward(self, *args, **kwargs)

    monkeypatch.setattr(HostWorkspaceService, "_forward", quick)


async def _drain(stream: Any) -> list[object]:
    return [message async for message in stream]


class _HostSide:
    """A host process with one call in progress, whose stream waits until it's closed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.host = _make_host_process()
        self.closed: list[str] = []
        self.started = asyncio.Event()

        async def send(_ws: object, _text: str) -> None:
            return None

        async def serve(
            _reader: object, frame: HostWorkspaceCallFrame
        ) -> AsyncGenerator[HostWorkspaceReplyFrame, None]:
            try:
                self.started.set()
                yield HostWorkspaceReplyFrame(frame.request_id, message=b"")
                await asyncio.Event().wait()
            finally:
                self.closed.append(frame.request_id)

        monkeypatch.setattr(self.host, "_send_text", send)
        monkeypatch.setattr(workspace_service, "serve_tunnel_call", serve)

    async def start(
        self, ws: object, method: str, request_id: str = "req_1"
    ) -> asyncio.Task[None]:
        frame = HostWorkspaceCallFrame(request_id, "/ws", method)
        task = asyncio.ensure_future(self.host._serve_workspace_call(ws, frame))  # type: ignore[arg-type]
        await asyncio.wait_for(self.started.wait(), 5)
        return task


async def test_the_host_stops_a_cancelled_read_and_forgets_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    side = _HostSide(monkeypatch)
    ws = object()
    task = await side.start(ws, "SearchText")

    side.host._cancel_workspace_call(ws, HostWorkspaceCancelFrame("req_1"))  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        await task
    assert side.closed == ["req_1"]  # the read's own cleanup ran
    assert side.host._workspace_calls == {}


@pytest.mark.parametrize(
    ("method", "cancel_on", "request_id"),
    [
        ("ListDirectory", "same", "req_1"),  # not a cancellable stream
        ("CreateComment", "same", "req_1"),  # a write
        ("SearchText", "other", "req_1"),  # another tunnel connection's call
        ("SearchText", "same", "req_unknown"),  # no such call
    ],
    ids=["unary read", "write", "other connection", "unknown id"],
)
async def test_the_host_ignores_a_cancel_it_must_not_act_on(
    monkeypatch: pytest.MonkeyPatch, method: str, cancel_on: str, request_id: str
) -> None:
    side = _HostSide(monkeypatch)
    ws = object()
    task = await side.start(ws, method)

    target = ws if cancel_on == "same" else object()
    side.host._cancel_workspace_call(target, HostWorkspaceCancelFrame(request_id))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)

    assert not task.done() and side.closed == []
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert side.host._workspace_calls == {}  # gone once the call ended, however it ended
