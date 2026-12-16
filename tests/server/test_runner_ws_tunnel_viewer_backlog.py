"""A terminal viewer too far behind gets a bounded server backlog and a reattach close."""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from types import SimpleNamespace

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
    WS_ITEM_MIN_ACCOUNTED_BYTES,
    RunnerSession,
    TunnelRegistry,
)
from omnigent.server._runner_ws_tunnel import (
    TERMINAL_VIEWER_MAX_BACKLOG_BYTES,
    _TunneledWSConn,
    make_tunnel_ws_factory,
)
from tests.budgets import budget

_TERMINAL_PATH = "/v1/sessions/conv1/resources/terminals/t1/attach?read_only=false"
_BROWSER_PATH = "/v1/sessions/conv1/resources/chrome_browser/attach"


class _NoopWS:
    async def send_text(self, data: str) -> None:
        pass

    async def receive_text(self) -> str:
        return await asyncio.Future()


def _hello() -> HelloFrame:
    return HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])


def _output(ch_id: str, size: int) -> WSFrame:
    return WSFrame(ch_id=ch_id, data=base64.b64encode(b"y" * size).decode(), encoding="base64")


class _PinnedRouter:
    """Routes every conversation to runner ``r1``."""

    def client_for_existing_conversation(self, conversation_id: str) -> SimpleNamespace:
        return SimpleNamespace(runner_id="r1")


def _sent_frames(session: RunnerSession) -> list[object]:
    frames = []
    while not session.outbound_queue.empty():
        item = session.outbound_queue.get_nowait()
        if item is not None:
            frames.append(decode_frame(item.data))
    return frames


async def _wait_until(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + budget(5.0)
    while not predicate():
        assert time.monotonic() < deadline, "the overflow never tore the channel down"
        await asyncio.sleep(0.001)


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
        # The runner is told to stop streaming, and the channel is released.
        await _wait_until(lambda: ch_id not in session.ws_channels)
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
async def test_a_frame_for_an_empty_channel_is_admitted_whatever_its_size() -> None:
    """A fresh attach's seed (the pane's screen and history) can exceed the bound alone.

    It's admitted to an empty channel, so the attach can start; the next frame the viewer
    hasn't taken yet overflows as usual.
    """
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    async with _TunneledWSConn(
        registry=registry, session=session, runner_path=_TERMINAL_PATH, max_buffered_bytes=1000
    ) as conn:
        state = conn._state
        assert state is not None
        assert registry.route_ws_inbound("r1", _output(conn._ch_id, 5000), session=session)
        assert not state.overflowed.is_set()
        assert await conn.recv() == b"y" * 5000
        # Admitted seed still unread: the next frame overflows.
        assert registry.route_ws_inbound("r1", _output(conn._ch_id, 5000), session=session)
        assert registry.route_ws_inbound("r1", _output(conn._ch_id, 5000), session=session)
        assert state.overflowed.is_set()


@pytest.mark.asyncio
async def test_empty_frames_count_toward_the_bound_so_the_queue_stays_short() -> None:
    """Each queued frame counts at least a fixed minimum, so many tiny frames can't pile up."""
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    limit = WS_ITEM_MIN_ACCOUNTED_BYTES * 100
    async with _TunneledWSConn(
        registry=registry, session=session, runner_path=_TERMINAL_PATH, max_buffered_bytes=limit
    ) as conn:
        state = conn._state
        assert state is not None
        for _ in range(100):
            assert registry.route_ws_inbound("r1", _output(conn._ch_id, 0), session=session)
        assert not state.overflowed.is_set()
        assert state.inbound_queue.qsize() == 100
        assert registry.route_ws_inbound("r1", _output(conn._ch_id, 0), session=session)
        assert state.overflowed.is_set()
        # The overflow drains the queue, so it holds only the close.
        assert state.inbound_queue.qsize() == 1


@pytest.mark.asyncio
async def test_text_is_charged_the_utf8_upper_bound_without_encoding_it() -> None:
    """Text is charged four bytes a character, the UTF-8 upper bound, so it's constant-time."""
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    async with _TunneledWSConn(
        registry=registry, session=session, runner_path=_TERMINAL_PATH, max_buffered_bytes=4000
    ) as conn:
        state = conn._state
        assert state is not None
        ch_id = conn._ch_id

        def text(chars: int) -> WSFrame:
            return WSFrame(ch_id=ch_id, data="\U0001f600" * chars, encoding="utf-8")

        # 300 + 700 characters are charged 4000 bytes: exactly the bound, so both are admitted.
        assert registry.route_ws_inbound("r1", text(300), session=session)
        assert registry.route_ws_inbound("r1", text(700), session=session)
        assert not state.overflowed.is_set()
        assert registry.route_ws_inbound("r1", text(1), session=session)
        assert state.overflowed.is_set()


class _NoEncodeText(str):
    """Text that fails the test if anything encodes it."""

    def encode(self, *args: object, **kwargs: object) -> bytes:
        raise AssertionError("text payload was encoded on the event loop")


@pytest.mark.asyncio
async def test_text_accounting_never_encodes_the_payload() -> None:
    """Admitting, accounting and draining a large text frame make no full-payload copy."""
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    for path, bound in ((_TERMINAL_PATH, 10 * 1024 * 1024), (_BROWSER_PATH, None)):
        async with _TunneledWSConn(
            registry=registry, session=session, runner_path=path, max_buffered_bytes=bound
        ) as conn:
            frame = WSFrame(
                ch_id=conn._ch_id, data=_NoEncodeText("a" * 1_000_000), encoding="utf-8"
            )
            assert registry.route_ws_inbound("r1", frame, session=session)
            assert await conn.recv() == "a" * 1_000_000


@pytest.mark.asyncio
async def test_terminal_and_browser_attaches_bound_independently_through_the_factory() -> None:
    """Only the terminal channel is bounded: it overflows alone, while the browser channel keeps
    every frame, including past the terminal cap."""
    registry = TunnelRegistry()
    session = registry.register("r1", _NoopWS(), _hello())
    factory = make_tunnel_ws_factory(_PinnedRouter(), registry)  # type: ignore[arg-type]
    frame_bytes = 64 * 1024
    frames = (TERMINAL_VIEWER_MAX_BACKLOG_BYTES + frame_bytes) // frame_bytes

    async with AsyncExitStack() as stack:
        terminal = await stack.enter_async_context(factory(_TERMINAL_PATH))
        browser = await stack.enter_async_context(factory(_BROWSER_PATH))
        assert terminal._state is not None and browser._state is not None
        assert terminal._state.max_buffered_bytes == TERMINAL_VIEWER_MAX_BACKLOG_BYTES
        assert browser._state.max_buffered_bytes is None
        for _ in range(frames):
            registry.route_ws_inbound("r1", _output(terminal._ch_id, frame_bytes), session=session)
            registry.route_ws_inbound("r1", _output(browser._ch_id, frame_bytes), session=session)

        assert terminal._state.overflowed.is_set()
        assert not browser._state.overflowed.is_set()
        assert browser._state.inbound_queue.qsize() == frames
        assert await browser.recv() == b"y" * frame_bytes
