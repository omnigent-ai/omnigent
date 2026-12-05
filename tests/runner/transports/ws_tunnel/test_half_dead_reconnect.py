"""The real runner loop reconnects after its tunnel dies, and treats a busy slot as retryable."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve

from omnigent.runner.identity import RUNNER_SLOT_BUSY_CLOSE_CODE, RUNNER_SLOT_BUSY_REASON
from omnigent.runner.transports.ws_tunnel import serve as serve_module
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, decode_frame, encode_frame
from tests._helpers.polling import poll_until_async

_SAME_PROCESS_NONCE = "runner-process-nonce"
_OTHER_PROCESS_NONCE = "a-second-runner-process-nonce"


class _FakeServer:
    """A websocket server that keeps one live tunnel and records each handshake."""

    def __init__(self) -> None:
        self.hellos: list[tuple[float, HelloFrame]] = []
        self.live: ServerConnection | None = None
        self.live_nonce: str | None = None
        self.accepted = asyncio.Event()
        self.refuse_while_live = False

    async def handle(self, socket: ServerConnection) -> None:
        """Accept or refuse one runner handshake.

        :param socket: The runner's connection.
        """
        hello = decode_frame(await socket.recv())
        assert isinstance(hello, HelloFrame)
        self.hellos.append((time.monotonic(), hello))
        if self.refuse_while_live and self.live is not None:
            await socket.close(code=RUNNER_SLOT_BUSY_CLOSE_CODE, reason=RUNNER_SLOT_BUSY_REASON)
            return
        self.live, self.live_nonce = socket, hello.runner_nonce
        self.accepted.set()
        with contextlib.suppress(Exception):
            async for _ in socket:
                pass

    def drop_live(self) -> None:
        """Abandon the live tunnel without a close frame, as a half-dead socket looks."""
        if self.live is not None and self.live.transport is not None:
            self.live.transport.abort()
        self.live = None


@contextlib.asynccontextmanager
async def _serving(
    fake: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[str, asyncio.Task[None]]]:
    """Run the real runner tunnel loop against *fake*.

    :param fake: The fake server handling each handshake.
    :param monkeypatch: Pytest monkeypatch fixture.
    :yields: The server URL and the runner's task.
    """
    monkeypatch.setattr(serve_module, "_INITIAL_RECONNECT_DELAY_S", 0.05)
    monkeypatch.setattr(serve_module, "_RECYCLE_RECONNECT_MIN_S", 0.05)
    monkeypatch.setattr(serve_module, "_RECYCLE_RECONNECT_MAX_S", 0.05)
    monkeypatch.setattr(serve_module, "runner_process_nonce", lambda: _SAME_PROCESS_NONCE)
    async with serve(fake.handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        task = asyncio.create_task(
            serve_module.serve_tunnel(
                FastAPI(),
                server_url=f"http://127.0.0.1:{port}",
                runner_id="half-dead-reconnect-runner",
                runner_version="test",
                auth_token_factory=lambda: "bootstrap",
            )
        )
        try:
            yield f"ws://127.0.0.1:{port}", task
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def test_a_half_dead_tunnel_is_replaced_by_the_same_runner_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old tunnel goes silent; the runner reconnects with the same nonce and is accepted."""
    fake = _FakeServer()
    async with _serving(fake, monkeypatch) as (_url, task):
        await asyncio.wait_for(fake.accepted.wait(), timeout=5)
        fake.accepted.clear()
        drop_at = time.monotonic()
        fake.drop_live()

        await asyncio.wait_for(fake.accepted.wait(), timeout=5)
        reconnected_at, reconnect_hello = fake.hellos[-1]

        assert not task.done(), "the runner must keep running through a dropped tunnel"
        assert reconnect_hello.runner_nonce == fake.hellos[0][1].runner_nonce
        assert reconnected_at - drop_at < 2.0, "a same-process reconnect is not delayed"


async def test_a_busy_slot_is_retried_from_the_initial_backoff_and_is_not_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A different runner process gets 4009 while the live tunnel holds the id, then recovers.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    fake = _FakeServer()
    fake.refuse_while_live = True
    async with _serving(fake, monkeypatch) as (url, task):
        # The live tunnel belongs to another process: it advertises a different nonce.
        async with connect(url) as live_tunnel:
            await live_tunnel.send(
                encode_frame(
                    HelloFrame(
                        runner_version="test",
                        frame_protocol_version=1,
                        runner_nonce=_OTHER_PROCESS_NONCE,
                    )
                )
            )
            await asyncio.wait_for(fake.accepted.wait(), timeout=5)
            # The runner under test is refused while the other process holds the id.
            await poll_until_async(lambda: len(fake.hellos) - 1 >= 3, timeout_s=5)
            assert not task.done(), "a busy refusal is not a fatal sign-in or protocol error"
            refused = len(fake.hellos) - 1
            assert refused >= 3, "the busy refusal is retried, not abandoned"
            assert not task.done(), "a busy refusal is not a fatal sign-in or protocol error"

        # The live tunnel is gone; the runner's next retry is accepted.
        fake.accepted.clear()
        fake.live = None
        await asyncio.wait_for(fake.accepted.wait(), timeout=5)
        assert not task.done()

        gaps = [b[0] - a[0] for a, b in zip(fake.hellos[1:-1], fake.hellos[2:], strict=False)]
        assert gaps, "several retries are needed to observe the backoff"
        assert max(gaps) < 1.0, "the retry uses the initial backoff, not an escalated one"
