"""Takeover guard: a second runner process cannot displace a live tunnel for its id."""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace
from typing import Any

import pytest
from asgiref.testing import ApplicationCommunicator

from omnigent.runner.identity import RUNNER_SLOT_BUSY_CLOSE_CODE, RUNNER_SLOT_BUSY_REASON
from omnigent.runner.transports.ws_tunnel import serve as runner_serve
from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    PingFrame,
    PongFrame,
    decode_frame,
    encode_frame,
)
from omnigent.server.routes import runner_tunnel
from tests.server.integration.test_runner_tunnel_route import _connect_route, _tunnel_route_app

_RUNNER_ID = "runner_local_takeover"


def _hello(runner_nonce: str | None) -> dict[str, Any]:
    """The websocket.receive message for a hello frame.

    :param runner_nonce: The process nonce to advertise, or ``None`` to omit it.
    :returns: The ASGI receive message.
    """
    text = encode_frame(
        HelloFrame(
            runner_version="takeover-test", frame_protocol_version=1, runner_nonce=runner_nonce
        )
    )
    return {"type": "websocket.receive", "text": text}


async def _connect_and_hello(app: Any, nonce: str | None) -> ApplicationCommunicator:
    """Open a tokenless loopback tunnel for the test runner id and send its hello.

    :param app: The tunnel route app.
    :param nonce: The hello's runner nonce, or ``None``.
    :returns: The connected communicator.
    """
    communicator = await _connect_route(app, f"/v1/runners/{_RUNNER_ID}/tunnel")
    await communicator.send_input(_hello(nonce))
    return communicator


async def _wait_registered(registry: Any, not_session: Any = None) -> Any:
    """Wait until the runner id has a live session other than *not_session*.

    :param registry: The tunnel registry.
    :param not_session: A session that must not be the one awaited.
    :returns: The live session.
    """
    for _ in range(400):
        session = registry.get(_RUNNER_ID)
        if session is not None and session is not not_session:
            return session
        await asyncio.sleep(0.01)
    raise AssertionError("runner tunnel did not register")


async def _answer_pings(communicator: ApplicationCommunicator) -> None:
    """Act as a live runner: answer each server ping with a pong carrying its timestamp.

    :param communicator: The tunnel to answer on.
    """
    while True:
        message = await communicator.receive_output(timeout=30)
        if message.get("type") == "websocket.send" and "text" in message:
            frame = decode_frame(message["text"])
            if isinstance(frame, PingFrame):
                await communicator.send_input(
                    {"type": "websocket.receive", "text": encode_frame(PongFrame(ts=frame.ts))}
                )


async def _close_of(communicator: ApplicationCommunicator) -> tuple[object, object]:
    """Return the ``(code, reason)`` the route closed the tunnel with.

    :param communicator: The refused tunnel.
    :returns: ``(code, reason)``.
    """
    message = await communicator.receive_output(timeout=10)
    assert message["type"] == "websocket.close"
    return message["code"], message.get("reason")


async def test_a_reconnect_with_the_same_nonce_replaces_at_once() -> None:
    """The same runner process reconnecting takes its own id back without waiting."""
    route_app = _tunnel_route_app()
    first = await _connect_and_hello(route_app.app, "process-nonce-a")
    first_session = await _wait_registered(route_app.registry)

    second = await _connect_and_hello(route_app.app, "process-nonce-a")
    second_session = await _wait_registered(route_app.registry, not_session=first_session)
    try:
        assert second_session is not first_session
    finally:
        await second.send_input({"type": "websocket.disconnect", "code": 1000})
        await first.send_input({"type": "websocket.disconnect", "code": 1000})


async def test_a_different_process_is_refused_while_the_live_tunnel_answers() -> None:
    """A second process with another nonce gets 4009 while the live tunnel answers a ping."""
    route_app = _tunnel_route_app()
    first = await _connect_and_hello(route_app.app, "process-nonce-a")
    first_session = await _wait_registered(route_app.registry)
    responder = asyncio.create_task(_answer_pings(first))
    try:
        intruder = await _connect_and_hello(route_app.app, "process-nonce-b")
        assert await _close_of(intruder) == (RUNNER_SLOT_BUSY_CLOSE_CODE, RUNNER_SLOT_BUSY_REASON)
        assert route_app.registry.get(_RUNNER_ID) is first_session
    finally:
        responder.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await responder
        await first.send_input({"type": "websocket.disconnect", "code": 1000})


async def test_a_different_process_replaces_a_tunnel_that_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the live tunnel never answers, the new process takes the id.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(runner_tunnel, "_TAKEOVER_PROBE_TIMEOUT_S", 0.3)
    route_app = _tunnel_route_app()
    first = await _connect_and_hello(route_app.app, "process-nonce-a")
    first_session = await _wait_registered(route_app.registry)

    second = await _connect_and_hello(route_app.app, "process-nonce-b")
    second_session = await _wait_registered(route_app.registry, not_session=first_session)
    try:
        assert second_session is not first_session
    finally:
        second.stop()
        first.stop()


async def test_a_hello_without_a_nonce_is_a_different_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel that advertises no nonce is refused while the live tunnel answers.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(runner_tunnel, "_TAKEOVER_PROBE_TIMEOUT_S", 2.0)
    route_app = _tunnel_route_app()
    first = await _connect_and_hello(route_app.app, "process-nonce-a")
    first_session = await _wait_registered(route_app.registry)
    responder = asyncio.create_task(_answer_pings(first))
    try:
        intruder = await _connect_and_hello(route_app.app, None)
        assert await _close_of(intruder) == (RUNNER_SLOT_BUSY_CLOSE_CODE, RUNNER_SLOT_BUSY_REASON)
        assert route_app.registry.get(_RUNNER_ID) is first_session
    finally:
        responder.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await responder
        await first.send_input({"type": "websocket.disconnect", "code": 1000})


def test_the_busy_code_is_not_fatal_on_the_runner() -> None:
    """A runner refused for a busy id retries; it never stops on 4009."""
    assert RUNNER_SLOT_BUSY_CLOSE_CODE == 4009
    assert RUNNER_SLOT_BUSY_CLOSE_CODE not in runner_serve._FATAL_SERVER_CLOSE_CODES


def test_the_runner_nonce_round_trips_on_the_hello_frame() -> None:
    """The nonce reaches the server, and an absent nonce decodes to ``None``."""
    with_nonce = decode_frame(
        encode_frame(HelloFrame(runner_version="v", frame_protocol_version=1, runner_nonce="n-1"))
    )
    without_nonce = decode_frame(
        encode_frame(HelloFrame(runner_version="v", frame_protocol_version=1))
    )

    assert isinstance(with_nonce, HelloFrame) and with_nonce.runner_nonce == "n-1"
    assert isinstance(without_nonce, HelloFrame) and without_nonce.runner_nonce is None


class _ProbeRegistry:
    """A registry stand-in whose live runner answers a probe the way a test chooses."""

    def __init__(self, session: Any, answer: Any) -> None:
        """Hold the session and the answer to run when a ping is sent.

        :param session: The live session the probe targets.
        :param answer: Called with the probe's ping timestamp after it is sent.
        """
        self._session = session
        self._answer = answer

    async def send_text(self, session: Any, text: str, *, app_ping_ts: int) -> None:
        """Deliver the probe, then let the runner answer.

        :param session: The live session.
        :param text: The encoded ping frame.
        :param app_ping_ts: The probe's ping timestamp.
        """
        assert session is self._session
        self._answer(app_ping_ts)


def _silent_session() -> Any:
    """A live session that has not sent a frame or pong since well before any probe.

    :returns: An object with the probe's liveness fields.
    """
    return SimpleNamespace(last_pong_ts=None, last_frame_monotonic=time.monotonic() - 60)


async def test_a_later_pong_still_proves_the_tunnel_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keepalive's pong that overwrites the probe's own still counts as an answer.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(runner_tunnel, "_TAKEOVER_PROBE_TIMEOUT_S", 0.3)
    session = _silent_session()

    def answer(ping_ts: int) -> None:
        session.last_pong_ts = ping_ts + 7

    registry = _ProbeRegistry(session, answer)

    assert await runner_tunnel._tunnel_answers_ping(registry, session) is True


async def test_any_frame_after_the_probe_proves_the_tunnel_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A frame the live tunnel sends after the probe counts, even without a pong.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(runner_tunnel, "_TAKEOVER_PROBE_TIMEOUT_S", 0.3)
    session = _silent_session()

    def answer(_ping_ts: int) -> None:
        session.last_frame_monotonic = time.monotonic() + 0.001

    registry = _ProbeRegistry(session, answer)

    assert await runner_tunnel._tunnel_answers_ping(registry, session) is True


async def test_an_earlier_pong_does_not_prove_the_tunnel_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pong for a ping sent before the probe leaves a silent tunnel silent.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(runner_tunnel, "_TAKEOVER_PROBE_TIMEOUT_S", 0.3)
    session = _silent_session()

    def answer(ping_ts: int) -> None:
        session.last_pong_ts = ping_ts - 1

    registry = _ProbeRegistry(session, answer)

    assert await runner_tunnel._tunnel_answers_ping(registry, session) is False
