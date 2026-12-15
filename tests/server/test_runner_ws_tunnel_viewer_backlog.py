"""A terminal viewer too far behind gets a bounded server backlog and a reattach close."""

from __future__ import annotations

import asyncio
import base64

import pytest
from websockets.exceptions import ConnectionClosed

from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    WSCloseFrame,
    WSFrame,
    WSOpenFrame,
    decode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import (
    WS_BACKLOG_OVERFLOW_CODE,
    WS_BACKLOG_OVERFLOW_REASON,
    RunnerSession,
    TunnelRegistry,
)
from omnigent.server._runner_ws_tunnel import _RUNNER_PATH_RE, _TunneledWSConn

_TERMINAL_PATH = "/v1/sessions/conv1/resources/terminals/t1/attach?read_only=false"


class _NoopWS:
    async def send_text(self, data: str) -> None:
        pass

    async def receive_text(self) -> str:
        return await asyncio.Future()


def _hello() -> HelloFrame:
    return HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])


def _output(ch_id: str, size: int) -> WSFrame:
    return WSFrame(ch_id=ch_id, data=base64.b64encode(b"y" * size).decode(), encoding="base64")


def _sent_frames(session: RunnerSession) -> list[object]:
    frames = []
    while not session.outbound_queue.empty():
        item = session.outbound_queue.get_nowait()
        if item is not None:
            frames.append(decode_frame(item.data))
    return frames


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_viewer_that_keeps_up_never_hits_the_bound() -> None:
    """Output the consumer takes doesn't count against the bound, however much flows."""
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    async with _TunneledWSConn(
        registry=registry, session=session, runner_path=_TERMINAL_PATH, max_buffered_bytes=1000
    ) as conn:
        for _ in range(50):
            assert registry.route_ws_inbound("r1", _output(conn._ch_id, 400), session=session)
            assert await conn.recv() == b"y" * 400
        assert conn._state is not None
        assert conn._state.buffered_bytes == 0
        assert not conn._state.overflowed.is_set()


@pytest.mark.asyncio
async def test_a_viewer_too_far_behind_drops_the_backlog_and_closes_for_reattach() -> None:
    """Past the bound the queue is emptied, the runner's side is closed and recv raises 1013."""
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    async with _TunneledWSConn(
        registry=registry, session=session, runner_path=_TERMINAL_PATH, max_buffered_bytes=1000
    ) as conn:
        ch_id = conn._ch_id
        state = conn._state
        assert state is not None
        assert isinstance(_sent_frames(session)[0], WSOpenFrame)
        assert registry.route_ws_inbound("r1", _output(ch_id, 400), session=session)
        assert registry.route_ws_inbound("r1", _output(ch_id, 400), session=session)
        assert state.buffered_bytes == 800
        # The third frame would hold 1200 bytes for a viewer that took none of them.
        assert registry.route_ws_inbound("r1", _output(ch_id, 400), session=session)
        assert state.overflowed.is_set()
        assert state.buffered_bytes == 0
        await _settle()
        # The runner is told to stop streaming, and the channel is released.
        closes = [frame for frame in _sent_frames(session) if isinstance(frame, WSCloseFrame)]
        assert [(c.ch_id, c.code) for c in closes] == [(ch_id, WS_BACKLOG_OVERFLOW_CODE)]
        assert ch_id not in session.ws_channels
        # Later output for the channel is not queued.
        registry.route_ws_inbound("r1", _output(ch_id, 400), session=session)
        assert state.inbound_queue.qsize() == 1
        with pytest.raises(ConnectionClosed) as closed:
            await conn.recv()
        assert closed.value.rcvd is not None
        assert closed.value.rcvd.code == WS_BACKLOG_OVERFLOW_CODE
        assert closed.value.rcvd.reason == WS_BACKLOG_OVERFLOW_REASON
    # Exiting doesn't send a second close for the channel.
    assert not [frame for frame in _sent_frames(session) if isinstance(frame, WSCloseFrame)]


@pytest.mark.asyncio
async def test_an_unbounded_channel_keeps_every_frame() -> None:
    """Channels opened without a bound (the browser-automation attach) queue as before."""
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    async with _TunneledWSConn(
        registry=registry,
        session=session,
        runner_path="/v1/sessions/conv1/resources/chrome_browser/attach",
    ) as conn:
        for _ in range(10):
            registry.route_ws_inbound("r1", _output(conn._ch_id, 400), session=session)
        assert conn._state is not None
        assert conn._state.inbound_queue.qsize() == 10
        assert not conn._state.overflowed.is_set()


def test_only_terminal_attach_paths_are_bounded() -> None:
    """The factory bounds terminal viewers, not the browser-automation attach."""
    terminal = _RUNNER_PATH_RE.match(_TERMINAL_PATH)
    browser = _RUNNER_PATH_RE.match("/v1/sessions/conv1/resources/chrome_browser/attach")
    assert terminal is not None and terminal.group("terminal")
    assert browser is not None and browser.group("terminal") is None
