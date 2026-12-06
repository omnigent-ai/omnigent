"""Tests for bounded WS channel inbound queues.

A port-forward channel's inbound queue is bounded
(``WS_CHANNEL_QUEUE_MAXSIZE``); a full queue marks the channel
overflowed instead of growing without bound or silently dropping
bytes, and the consumer closes the forward. Terminal channels
keep the historical unbounded queue.
"""

from __future__ import annotations

from omnigent.runner.transports.ws_tunnel.frames import (
    WS_CHANNEL_QUEUE_MAXSIZE,
    WSFrame,
)
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry


def _make_session(registry: TunnelRegistry, runner_id: str):
    """Register a fake runner session and return it."""
    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame

    class _FakeWS:
        async def send_text(self, data: str) -> None:
            pass

    hello = HelloFrame(
        runner_version="0.1.0",
        frame_protocol_version=1,
        harnesses=[],
        envs=[],
    )
    return registry.register(runner_id, _FakeWS(), hello)  # type: ignore[arg-type]


async def test_bounded_channel_queue_marks_overflow_when_full() -> None:
    """Routing into a full bounded queue marks the channel overflowed."""
    registry = TunnelRegistry()
    session = _make_session(registry, "runner_a")
    state = registry.open_ws_channel("runner_a", "ch_bounded", session=session, max_queue_size=2)
    assert state.inbound_queue.maxsize == 2
    assert state.max_queue_size == 2
    assert not state.overflowed

    for _ in range(2):
        frame = WSFrame(ch_id="ch_bounded", data="aGVsbG8=", encoding="base64")
        assert registry.route_ws_inbound("runner_a", frame, session=session)
    # Third frame: the queue is full.
    frame = WSFrame(ch_id="ch_bounded", data="aGVsbG8=", encoding="base64")
    assert registry.route_ws_inbound("runner_a", frame, session=session)
    assert state.overflowed
    assert state.inbound_queue.qsize() == 2


async def test_unbounded_channel_queue_keeps_default_behaviour() -> None:
    """Channels opened without a bound stay unbounded."""
    registry = TunnelRegistry()
    session = _make_session(registry, "runner_a")
    state = registry.open_ws_channel("runner_a", "ch_open", session=session)
    assert state.inbound_queue.maxsize == 0
    assert state.max_queue_size is None
    assert not state.overflowed


def test_channel_queue_bound_is_small() -> None:
    """The port-forward queue bound stays small and sensible."""
    assert 1 <= WS_CHANNEL_QUEUE_MAXSIZE <= 256
