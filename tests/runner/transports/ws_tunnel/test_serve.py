"""Unit tests for runner-side WebSocket tunnel serving helpers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace, TracebackType
from typing import Any, TypedDict, Unpack
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import (
    ConnectionClosedError,
    ConnectionClosedOK,
    InvalidStatus,
    InvalidURI,
    WebSocketException,
)
from websockets.frames import Close
from websockets.http11 import Response

from omnigent.factory.connection_deliveries import CAP_CONNECTION_DELIVERY_NOTICE
from omnigent.runner.identity import (
    OMNIGENT_INTERNAL_WS_ORIGIN,
    RUNNER_TUNNEL_TOKEN_HEADER,
)
from omnigent.runner.transports.ws_tunnel import serve as serve_module
from omnigent.runner.transports.ws_tunnel.diagnostics import TunnelDiagnostics
from omnigent.runner.transports.ws_tunnel.frames import (
    CAP_NATIVE_STREAM_RECOVERY,
    RUNNER_IDLE_SHUTDOWN_CLOSE_REASON,
    PingFrame,
    PongFrame,
    RequestCancelFrame,
    RequestFrame,
    WSCloseFrame,
    WSFrame,
    WSOpenFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runner.transports.ws_tunnel.serve import (
    _handle_tunnel_frame,
    _serve_tunnel_once,
    _websocket_auth_redirect_url,
    _websocket_close_code,
    _websocket_http_status,
    serve_tunnel,
)
from omnigent.telemetry.request_headers import client_user_agent
from tests.budgets import budget


@dataclass
class _Close:
    """Minimal close object matching websockets' ``rcvd`` shape.

    :param code: WebSocket close code, e.g. ``4002``.
    """

    code: int


class _Closed(WebSocketException):
    """Fake websockets exception carrying an ``rcvd`` close code.

    :param code: WebSocket close code, e.g. ``4002``.
    """

    def __init__(self, code: int) -> None:
        super().__init__("closed")
        self.rcvd = _Close(code)


class _CleanCloseWS:
    """WebSocket fake whose connection is already cleanly closed.

    Supports both styles ``_serve_tunnel_once`` may read frames with: the
    explicit ``recv()`` loop, and the ``async for`` sugar (which internally
    calls ``recv()`` and turns a clean close into ``StopAsyncIteration``) —
    so the same fake works whichever one a test is pinned to.

    :param code: Received close code, e.g. ``1001``. ``None`` mimics a
        close carrying no code info.
    """

    def __init__(self, code: int | None = None) -> None:
        self._close_code = code

    async def send(self, data: str) -> None:
        """Discard the outgoing hello frame.

        :param data: Encoded tunnel frame JSON.
        :returns: None.
        """
        del data

    async def recv(self) -> str:
        """Raise the configured clean close.

        :raises ConnectionClosedOK: Always.
        """
        rcvd = _Close(self._close_code) if self._close_code is not None else None
        raise ConnectionClosedOK(rcvd, rcvd, None if rcvd is None else True)

    def __aiter__(self) -> _CleanCloseWS:
        """Return the async iterator.

        :returns: This fake WebSocket.
        """
        return self

    async def __anext__(self) -> str:
        """Mirror ``websockets``: a clean close ends iteration quietly.

        :raises StopAsyncIteration: Always.
        """
        try:
            return await self.recv()
        except ConnectionClosedOK:
            raise StopAsyncIteration from None


async def _noop_app(
    scope: dict[str, Any],
    receive: Any,
    send: Any,
) -> None:
    """ASGI app stub for serve-loop tests.

    :param scope: ASGI scope.
    :param receive: ASGI receive callable.
    :param send: ASGI send callable.
    :returns: None.
    """
    del scope, receive, send


def test_websocket_close_code_reads_received_close_code() -> None:
    """Protocol close codes are extracted for fail-loud retry decisions.

    :returns: None.
    """
    assert _websocket_close_code(_Closed(4002)) == 4002


def test_websocket_close_code_returns_none_without_code() -> None:
    """Exceptions without close metadata do not look fatal.

    :returns: None.
    """
    assert _websocket_close_code(WebSocketException("boom")) is None


def test_websocket_close_code_prefers_rcvd_over_legacy_code_shim() -> None:
    """The code the peer actually sent wins over the deprecated ``.code`` shim.

    :returns: None.
    """

    class _MisleadingClosed(WebSocketException):
        """Exception whose deprecated ``.code`` disagrees with ``rcvd``."""

        def __init__(self, rcvd_code: int, legacy_code: int) -> None:
            super().__init__("closed")
            self.rcvd = _Close(rcvd_code)
            self._legacy_code = legacy_code

        @property
        def code(self) -> int:
            """Return a deliberately-wrong code to prove it's not used."""
            return self._legacy_code

    exc = _MisleadingClosed(rcvd_code=1001, legacy_code=4003)
    assert _websocket_close_code(exc) == 1001


def test_websocket_http_status_reads_invalid_status_response() -> None:
    """HTTP upgrade rejections expose their status for retry policy.

    :returns: None.
    """
    exc = InvalidStatus(Response(401, "Unauthorized", [], b""))

    assert _websocket_http_status(exc) == 401


@pytest.mark.asyncio
async def test_serve_tunnel_backs_off_after_clean_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean server-side close still sleeps before reconnecting.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    calls: list[str] = []
    sleeps: list[float] = []

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Pretend one tunnel connection closed normally.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :returns: None.
        """
        del app, runner_version, auth_token, tunnel_token
        calls.append(f"{tunnel_url}:{runner_id}")

    async def _sleep(delay: float) -> None:
        """Record the reconnect delay and stop the infinite loop.

        :param delay: Delay passed to ``asyncio.sleep``.
        :raises asyncio.CancelledError: Always, to end the test.
        """
        sleeps.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    # Pin jitter to 0 so the sleep delay is the unjittered backoff.
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_args, **_kw: 0.0)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_clean_close",
            runner_version="0.1.0",
        )

    assert calls == ["ws://127.0.0.1:8000/v1/runners/runner_clean_close/tunnel:runner_clean_close"]
    assert sleeps == [0.5]


@pytest.mark.asyncio
async def test_serve_tunnel_resets_backoff_after_successful_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later successful connection resets accumulated retry backoff.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    outcomes = iter(["error", "error", "clean", "stop"])
    sleeps: list[float] = []

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Raise transient errors, then close cleanly.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :raises ConnectionError: For the first two attempts.
        :raises asyncio.CancelledError: On the final attempt to end
            the test.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        outcome = next(outcomes)
        if outcome == "error":
            raise ConnectionError("temporary outage")
        if outcome == "stop":
            raise asyncio.CancelledError
        _kwargs["on_connected"]()

    async def _sleep(delay: float) -> None:
        """Record reconnect delays without waiting.

        :param delay: Delay passed to ``asyncio.sleep``.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    # Every connected attempt counts as healthy, however briefly it lived.
    monkeypatch.setattr(serve_module, "_STABLE_CONNECTION_DURATION_S", 0.0)
    # Pin jitter to 0 so sleep delays are the unjittered backoff curve.
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_args, **_kw: 0.0)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_reset_backoff",
            runner_version="0.1.0",
        )

    # After backoff init 0.5s -> 1.0s, then reset to 0.5s after the
    # successful "clean" connection.
    assert sleeps == [0.5, 1.0, 0.5]


def _scripted_serve_once(outcomes: list[object]) -> Callable[..., Any]:
    """Return a ``_serve_tunnel_once`` stand-in that plays *outcomes* in order.

    An exception is raised; ``"connected"`` connects then returns cleanly;
    a ``_CloseDetails`` connects then returns those close details.
    """
    pending = iter(outcomes)

    async def _serve_once(*_args: Any, **kwargs: Any) -> object:
        outcome = next(pending, asyncio.CancelledError())
        if isinstance(outcome, BaseException):
            raise outcome
        kwargs["on_connected"]()
        return None if outcome == "connected" else outcome

    return _serve_once


def _upgrade_429(retry_after: str | None = None) -> InvalidStatus:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return InvalidStatus(Response(429, "Too Many Requests", Headers(headers), b""))


async def _reconnect_sleeps(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[object], **serve_kwargs: Any
) -> list[float]:
    """Run the reconnect loop over *outcomes* and return each reconnect wait."""
    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _scripted_serve_once(outcomes))
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    # Midpoints: no ±50% jitter, recycles at the middle of their spread, hints exact.
    monkeypatch.setattr(serve_module.random, "uniform", lambda low, high: (low + high) / 2)
    monkeypatch.setattr(serve_module.random, "random", lambda: 0.0)
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_scripted",
            runner_version="0.1.0",
            **serve_kwargs,
        )
    return sleeps


@pytest.mark.asyncio
async def test_serve_tunnel_caps_rate_limit_waits_and_resets_after_a_healthy_tunnel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hints and the hint-less backoff are capped; a healthy connection resets the backoff."""
    monkeypatch.setattr(serve_module, "_RATE_LIMIT_MAX_HINT_S", 30.0)
    monkeypatch.setattr(serve_module, "_RATE_LIMIT_BACKOFF_CAP_S", 4.0)
    monkeypatch.setattr(serve_module, "_STABLE_CONNECTION_DURATION_S", 0.0)
    sleeps = await _reconnect_sleeps(
        monkeypatch,
        [
            _upgrade_429("999"),
            _upgrade_429(),
            _upgrade_429(),
            _upgrade_429(),
            "connected",
            _upgrade_429(),
        ],
    )
    # 999 s capped to 30 s; then 2, 4, 4 (capped) halved; the healthy tunnel resets to 1 s.
    assert sleeps == [30.0, 1.0, 2.0, 2.0, 0.5, 0.5]


@pytest.mark.asyncio
async def test_serve_tunnel_keeps_backing_off_after_short_lived_clean_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that accepts and promptly closes cleanly doesn't reset the backoff."""
    assert await _reconnect_sleeps(monkeypatch, ["connected"] * 4) == [0.5, 1.0, 2.0, 4.0]


@pytest.mark.asyncio
async def test_serve_tunnel_spreads_a_clean_going_away_close_like_a_recycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean 1001 close is a server recycle: spread, prompt and not escalated."""
    going_away = serve_module._CloseDetails(code=1001, reason="going away")
    sleeps = await _reconnect_sleeps(monkeypatch, [going_away, ConnectionError("blip")])
    assert sleeps == [1.75, 0.5]


@pytest.mark.asyncio
async def test_serve_tunnel_waits_for_rate_limit_hints_and_backs_off_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 and 1013 waits follow the server's hint; without one the wait doubles.

    An unrelated failure in between neither resets the limit's backoff nor
    escalates from it.
    """
    hinted_close = ConnectionClosedError(
        Close(1013, '{"code":"rate_limited","retry_after_s":4}'), None
    )
    sleeps = await _reconnect_sleeps(
        monkeypatch,
        [
            _upgrade_429("7"),
            hinted_close,
            _upgrade_429(),
            ConnectionError("blip"),
            _upgrade_429(),
        ],
    )
    assert sleeps == [7.0, 4.0, 2.0, 0.5, 4.0]


@pytest.mark.asyncio
async def test_serve_tunnel_backs_off_past_a_repeated_short_rate_limit_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short ``Retry-After`` is a floor: repeated 429s keep backing off past it."""
    sleeps = await _reconnect_sleeps(monkeypatch, [_upgrade_429("1")] * 5)
    # The larger of the 1 s hint and half the doubling step (1, 2, 4, 8, 16 s).
    assert sleeps == [1.0, 1.0, 2.0, 4.0, 8.0]


@pytest.mark.asyncio
async def test_serve_tunnel_keeps_hinted_redials_near_the_hint_during_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While a turn is in flight a hinted backoff stops doubling at 10 s.

    The server holds a turn for its lost runner only through its grace, so the
    runner comes back soon after a long limit lifts. Out of a turn, or without a
    hint, the backoff still doubles toward a minute.
    """
    hinted = [_upgrade_429("1")] * 7
    in_turn = await _reconnect_sleeps(monkeypatch, hinted, turn_in_flight=lambda: True)
    out_of_turn = await _reconnect_sleeps(monkeypatch, hinted, turn_in_flight=lambda: False)
    unhinted = await _reconnect_sleeps(
        monkeypatch, [_upgrade_429()] * 7, turn_in_flight=lambda: True
    )
    # Half the doubling step (1, 2, 4, 8, then 10 s in a turn or 16, 32, 60 s out of one),
    # never under the 1 s hint.
    assert in_turn == [1.0, 1.0, 2.0, 4.0, 5.0, 5.0, 5.0]
    assert out_of_turn == [1.0, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0]
    assert unhinted == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


@pytest.mark.asyncio
async def test_serve_tunnel_keeps_hinted_redials_near_the_hint_while_events_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Events still waiting to reach the server count as a turn in flight."""

    class _Dispatcher:
        has_pending = True

    sleeps = await _reconnect_sleeps(
        monkeypatch,
        [_upgrade_429("1")] * 7,
        event_dispatcher=_Dispatcher(),
        turn_in_flight=lambda: False,
    )
    assert sleeps[-1] == 5.0


@pytest.mark.asyncio
async def test_serve_tunnel_fails_loud_on_protocol_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent server close codes are not retried.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Raise a protocol close from the server.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :raises _Closed: Always with close code 4002.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        raise _Closed(4002)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)

    with pytest.raises(RuntimeError, match="runner tunnel rejected") as exc_info:
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_bad_protocol",
            runner_version="0.1.0",
        )
    # A protocol mismatch is not a credential problem.
    assert not isinstance(exc_info.value, serve_module.RunnerTunnelAuthRejectedError)


@pytest.mark.asyncio
async def test_serve_tunnel_fails_loud_on_http_auth_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 401 without a factory retries up to the streak cap then fails.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.runner.transports.ws_tunnel.serve import (
        _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS,
    )

    attempt = 0

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Raise an HTTP auth rejection from the server.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :raises InvalidStatus: Always with status 401.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        nonlocal attempt
        attempt += 1
        raise InvalidStatus(Response(401, "Unauthorized", [], b""))

    async def _sleep(_delay: float) -> None:
        """No-op sleep so the streak increments without real waiting.

        :param _delay: Reconnect delay (unused).
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(serve_module.RunnerTunnelAuthRejectedError, match="HTTP 401"):
        await serve_tunnel(
            _noop_app,
            server_url="https://example.databricksapps.com",
            runner_id="runner_auth_rejected",
            runner_version="0.1.0",
            auth_token="tok-expired",
        )

    assert attempt == _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS


class _NoBearerMintDeclineFactory:
    """Managed-mint stand-in whose bearer-less mint is refused on every attempt."""

    def __init__(self) -> None:
        self.declined = False
        self.declined_by_server_error = False
        self.declined_without_proxy_bearer = False

    def __call__(self) -> str | None:
        self.declined = True
        self.declined_without_proxy_bearer = True
        return None

    def reset_decline(self) -> None:
        self.declined = False
        self.declined_without_proxy_bearer = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_factory",
    [lambda: lambda: None, _NoBearerMintDeclineFactory],
    ids=["no-token", "no-bearer-mint-decline"],
)
async def test_serve_tunnel_no_credential_error_after_streak(
    monkeypatch: pytest.MonkeyPatch,
    make_factory: Callable[[], Any],
) -> None:
    """Repeated 401s on bearer-less upgrades end in the no-credential error.

    The streak is kept so a transient mint failure still gets re-minted on retry.
    A no-bearer mint decline is still a missing credential, not a no-auth server.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param make_factory: Builds a token source that never yields a bearer.
    :returns: None.
    """
    from omnigent.runner.transports.ws_tunnel.serve import (
        _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS,
    )

    monkeypatch.delenv("OMNIGENT_WRAPPER_COMMAND", raising=False)
    attempt = 0

    async def _serve_once(app: Any, *, auth_token: str | None = None, **_kwargs: Any) -> None:
        """Raise 401 the way the front door answers an unauthenticated upgrade.

        :param app: Runner ASGI app.
        :param auth_token: Bearer token (expected ``None``).
        :raises InvalidStatus: Always with 401.
        """
        del app
        assert auth_token is None
        nonlocal attempt
        attempt += 1
        raise InvalidStatus(Response(401, "Unauthorized", [], b""))

    async def _sleep(_delay: float) -> None:
        """No-op sleep.

        :param _delay: Reconnect delay (unused).
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(serve_module.RunnerTunnelAuthRejectedError) as exc_info:
        await serve_tunnel(
            _noop_app,
            server_url="https://ws.cloud.databricks.com/api/2.0/omnigent?o=123",
            runner_id="runner_no_credential",
            runner_version="0.1.0",
            auth_token_factory=make_factory(),
        )

    message = str(exc_info.value)
    assert attempt == _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS
    assert message.startswith(serve_module.RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX)
    assert "login https://ws.cloud.databricks.com/omnigent?o=123` " in message


class _SignInFactory:
    """Token factory whose credential source reports a pending interactive sign-in."""

    def __init__(self, pending_calls: int, *, token: str | None) -> None:
        """
        :param pending_calls: Calls that report the sign-in as still pending.
        :param token: What later calls return once it is no longer pending.
        """
        self._pending_calls = pending_calls
        self._token = token
        self.calls = 0
        self.sign_in_pending = pending_calls > 0

    def __call__(self) -> str | None:
        self.calls += 1
        self.sign_in_pending = self.calls <= self._pending_calls
        return None if self.sign_in_pending else self._token


def _clock_advanced_by_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Drive ``serve_tunnel``'s clock from its own sleeps; return the recorded delays."""
    now = [1000.0]
    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(
        serve_module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": _sleep})
    )
    monkeypatch.setattr(
        serve_module, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]})
    )
    return sleeps


@pytest.mark.asyncio
async def test_serve_tunnel_waits_for_a_pending_sign_in_then_connects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A never-connected runner polls a pending sign-in instead of upgrading without a token."""
    from omnigent.runner.identity import RUNNER_CONNECT_MARKER_ENV_VAR, sign_in_pending_marker_path

    marker = tmp_path / "runner.connected"
    monkeypatch.setenv(RUNNER_CONNECT_MARKER_ENV_VAR, str(marker))
    factory = _SignInFactory(pending_calls=4, token="tok-after-sign-in")
    upgrades: list[str | None] = []

    async def _serve_once(app: Any, *, auth_token: str | None = None, **kwargs: Any) -> None:
        del app
        upgrades.append(auth_token)
        kwargs["on_connected"]()
        raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    sleeps = _clock_advanced_by_sleep(monkeypatch)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="https://ws.cloud.databricks.com/api/2.0/omnigent",
            runner_id="runner_sign_in_wait",
            runner_version="0.1.0",
            auth_token_factory=factory,
        )

    # No unauthenticated upgrade while pending: the first one carries the new token.
    assert upgrades == ["tok-after-sign-in"]
    assert len(sleeps) == 4
    assert not sign_in_pending_marker_path(marker).exists()


@pytest.mark.asyncio
async def test_serve_tunnel_refreshes_when_sign_in_finishes_after_the_token_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolved sign-in supplies its new token before the first upgrade."""

    class _ResolvingSignIn:
        calls = 0

        def __call__(self) -> str | None:
            self.calls += 1
            return None if self.calls <= 2 else "tok-after-sign-in"

        @property
        def sign_in_pending(self) -> bool:
            return self.calls < 2

    upgrades: list[str | None] = []

    async def _serve_once(app: Any, *, auth_token: str | None = None, **_kwargs: Any) -> None:
        del app
        upgrades.append(auth_token)
        raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    sleeps = _clock_advanced_by_sleep(monkeypatch)
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="https://server.example.test",
            runner_id="runner_sign_in_resolves",
            runner_version="0.1.0",
            auth_token_factory=_ResolvingSignIn(),
        )

    assert upgrades == ["tok-after-sign-in"]
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_serve_tunnel_keeps_a_token_when_the_sign_in_flag_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A broken optional status accessor must not prevent an authenticated upgrade."""

    class _BrokenSignInFlag:
        def __call__(self) -> str | None:
            return "tok-live"

        @property
        def sign_in_pending(self) -> bool:
            raise RuntimeError("credential source unavailable")

    upgrades: list[str | None] = []

    async def _serve_once(app: Any, *, auth_token: str | None = None, **_kwargs: Any) -> None:
        del app
        upgrades.append(auth_token)
        raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="https://server.example.test",
            runner_id="runner_sign_in_flag_broken",
            runner_version="0.1.0",
            auth_token_factory=_BrokenSignInFlag(),
        )

    assert upgrades == ["tok-live"]
    assert "sign_in_pending read failed" in caplog.text


@pytest.mark.asyncio
async def test_serve_tunnel_fails_once_the_sign_in_is_no_longer_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in that stops being pending without a token fails like any missing credential."""
    from omnigent.runner.transports.ws_tunnel.serve import _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS

    factory = _SignInFactory(pending_calls=2, token=None)
    attempts = 0

    async def _serve_once(app: Any, **_kwargs: Any) -> None:
        del app
        nonlocal attempts
        attempts += 1
        raise InvalidStatus(Response(401, "Unauthorized", [], b""))

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    _clock_advanced_by_sleep(monkeypatch)

    with pytest.raises(RuntimeError) as exc_info:
        await serve_tunnel(
            _noop_app,
            server_url="https://ws.cloud.databricks.com/api/2.0/omnigent",
            runner_id="runner_sign_in_required",
            runner_version="0.1.0",
            auth_token_factory=factory,
        )

    assert str(exc_info.value).startswith(serve_module.RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX)
    assert attempts == _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS


@pytest.mark.asyncio
async def test_serve_tunnel_bounds_the_wait_for_a_pending_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in still pending at the budget fails the launch as before."""
    from omnigent.runner.transports.ws_tunnel.serve import (
        _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS,
        _SIGN_IN_PENDING_POLL_INTERVAL_S,
        _SIGN_IN_PENDING_WAIT_S,
    )

    factory = _SignInFactory(pending_calls=10_000, token=None)
    attempts = 0

    async def _serve_once(app: Any, **_kwargs: Any) -> None:
        del app
        nonlocal attempts
        attempts += 1
        raise InvalidStatus(Response(401, "Unauthorized", [], b""))

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    sleeps = _clock_advanced_by_sleep(monkeypatch)

    with pytest.raises(RuntimeError, match="no credential available"):
        await serve_tunnel(
            _noop_app,
            server_url="https://ws.cloud.databricks.com/api/2.0/omnigent",
            runner_id="runner_sign_in_timeout",
            runner_version="0.1.0",
            auth_token_factory=factory,
        )

    polls = [delay for delay in sleeps if delay == _SIGN_IN_PENDING_POLL_INTERVAL_S]
    assert sum(polls) == _SIGN_IN_PENDING_WAIT_S
    assert attempts == _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS


class _ContendedSignInFactory:
    """Token factory whose ``sign_in_pending`` waits on a lock a concurrent mint holds."""

    def __init__(self) -> None:
        self.flag_requested = threading.Event()
        self.mint_finished = threading.Event()
        self.loop_stayed_free = False

    def __call__(self) -> str | None:
        return None

    @property
    def sign_in_pending(self) -> bool:
        self.flag_requested.set()
        # The mint finishes from the event loop, so it can only do so while the loop is free.
        self.loop_stayed_free = self.mint_finished.wait(timeout=2.0)
        return False


@pytest.mark.asyncio
async def test_serve_tunnel_reads_sign_in_pending_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flag read stuck behind the factory lock must not stall the runner's event loop."""
    factory = _ContendedSignInFactory()

    async def _serve_once(app: Any, **_kwargs: Any) -> None:
        del app
        raise asyncio.CancelledError

    async def _finish_mint_once_the_flag_is_read() -> None:
        while not factory.flag_requested.is_set():
            await asyncio.sleep(0.01)
        factory.mint_finished.set()

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    mint = asyncio.create_task(_finish_mint_once_the_flag_is_read())
    try:
        with pytest.raises(asyncio.CancelledError):
            await serve_tunnel(
                _noop_app,
                server_url="https://ws.cloud.databricks.com/api/2.0/omnigent",
                runner_id="runner_sign_in_flag_off_loop",
                runner_version="0.1.0",
                auth_token_factory=factory,
            )
    finally:
        mint.cancel()
        await asyncio.gather(mint, return_exceptions=True)

    assert factory.loop_stayed_free


@pytest.mark.asyncio
async def test_serve_tunnel_reauth_hint_uses_wrapper_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OMNIGENT_WRAPPER_COMMAND`` names the wrapper CLI in the login hint.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_WRAPPER_COMMAND", "isaac omni")

    async def _serve_once(app: Any, **_kwargs: Any) -> None:
        """Raise 401.

        :param app: Runner ASGI app.
        :raises InvalidStatus: Always with 401.
        """
        del app
        raise InvalidStatus(Response(401, "Unauthorized", [], b""))

    async def _sleep(_delay: float) -> None:
        """No-op sleep.

        :param _delay: Reconnect delay (unused).
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(
        RuntimeError,
        match=r"run `isaac omni login https://example.databricksapps\.com` to re-authenticate",
    ):
        await serve_tunnel(
            _noop_app,
            server_url="https://example.databricksapps.com",
            runner_id="runner_env_hint",
            runner_version="0.1.0",
            auth_token="tok-expired",
        )


def test_websocket_auth_redirect_url_detects_https_redirect() -> None:
    """An ``InvalidURI`` carrying an https:// target is classified as auth.

    Mirrors the real failure mode in Databricks Apps deployments:
    an unauthenticated WS handshake is 302'd to the OAuth
    ``/oidc/oauth2/v2.0/authorize?…`` URL, and the websockets
    library surfaces that via :class:`InvalidURI`. We must catch
    that case so the runner can stop retrying.

    :returns: None.
    """
    login_url = (
        "https://example.databricks.com/oidc/oauth2/v2.0/authorize"
        "?client_id=abc&response_type=code"
    )
    exc = InvalidURI(login_url, "scheme isn't ws or wss")
    assert _websocket_auth_redirect_url(exc) == login_url


def test_websocket_auth_redirect_url_ignores_non_redirect_invalid_uri() -> None:
    """A bare malformed ``ws://`` URL is NOT an auth redirect.

    A literal ``ws://`` with bad syntax should fall through to
    the existing retry path — it could be a transient typo from
    the caller and the regular reconnect machinery handles it.
    Only HTTP(S) targets are the "server is redirecting to a
    login page" signal we treat as fatal.

    :returns: None.
    """
    exc = InvalidURI("ws://bad host/path", "invalid")
    assert _websocket_auth_redirect_url(exc) is None


def test_websocket_auth_redirect_url_ignores_non_invalid_uri_exceptions() -> None:
    """Non-``InvalidURI`` exceptions return ``None`` (no false fatals).

    The helper is consulted on the generic ``WebSocketException``
    branch, so it must reject every other exception class even
    if they happen to carry a ``uri`` attribute.

    :returns: None.
    """
    assert _websocket_auth_redirect_url(WebSocketException("boom")) is None
    assert _websocket_auth_redirect_url(RuntimeError("other")) is None


@pytest.mark.asyncio
async def test_serve_tunnel_fails_loud_on_auth_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A never-connected runner exits after persistent login redirects.

    A runner that has never completed a WS upgrade in this process is
    almost certainly unauthenticated, so a login-page redirect that
    persists across a few attempts (allowing for a server mid-restart)
    raises a fatal ``RuntimeError`` carrying the login URL, and lets
    the runner exit via ``_entry.main`` so the parent CLI surfaces
    the failure with the log-path hint.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    login_url = (
        "https://example.databricks.com/oidc/oauth2/v2.0/authorize"
        "?client_id=abc&response_type=code"
    )
    attempts: list[int] = []
    sleeps: list[float] = []
    reconnects: list[int] = []

    async def _on_reconnect() -> None:
        """Record a catch-up scan that must never fire pre-upgrade.

        :returns: None.
        """
        reconnects.append(1)

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Simulate websockets following a redirect into an OAuth URL.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :raises InvalidURI: Always, carrying the OAuth target.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        attempts.append(1)
        raise InvalidURI(login_url, "scheme isn't ws or wss")

    async def _sleep(delay: float) -> None:
        """Record retry backoff delays without waiting.

        :param delay: Reconnect delay.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    # Pin jitter to 0 so sleep delays are the unjittered backoff curve.
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_args, **_kw: 0.0)

    with pytest.raises(RuntimeError) as exc_info:
        await serve_tunnel(
            _noop_app,
            server_url="https://example.databricksapps.com",
            runner_id="runner_redirected",
            runner_version="0.1.0",
            on_reconnect=_on_reconnect,
        )
    # A couple of retries rule out a transient server restart, then fatal.
    assert len(attempts) == 3
    assert sleeps == [0.5, 1.0]
    # No upgrade was ever accepted, so the catch-up scan never runs
    # during the initial login-redirect loop.
    assert reconnects == []
    message = str(exc_info.value)
    # The standard rejection prefix is preserved so
    # ``_entry.main`` recognizes the failure as the fatal class
    # and exits instead of re-raising; the type marks it as a sign-in problem.
    assert isinstance(exc_info.value, serve_module.RunnerTunnelAuthRejectedError)
    assert "runner tunnel rejected by server" in message
    # The actual redirect target shows up so the user can see
    # what the server is asking for.
    assert login_url in message
    # User-actionable next step.
    assert "omnigent setup" in message


@pytest.mark.asyncio
async def test_serve_tunnel_auth_redirect_hint_uses_wrapper_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OMNIGENT_WRAPPER_COMMAND`` names the wrapper CLI in the redirect hints.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setenv("OMNIGENT_WRAPPER_COMMAND", "isaac omni")

    async def _serve_once(app: Any, **_kwargs: Any) -> None:
        """Redirect every upgrade to the OAuth login page.

        :param app: Runner ASGI app.
        :raises InvalidURI: Always, carrying the OAuth target.
        """
        del app
        raise InvalidURI(
            "https://example.databricks.com/oidc/oauth2/v2.0/authorize", "scheme isn't ws or wss"
        )

    async def _sleep(_delay: float) -> None:
        """No-op sleep.

        :param _delay: Reconnect delay (unused).
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(RuntimeError) as exc_info:
        await serve_tunnel(
            _noop_app,
            server_url="https://example.databricksapps.com",
            runner_id="runner_redirect_env_hint",
            runner_version="0.1.0",
        )

    message = str(exc_info.value)
    assert message.startswith(serve_module.RUNNER_TUNNEL_REJECTION_PREFIX)
    # Both hints name the wrapper the user actually runs, not the naked binary.
    assert "`isaac omni login https://example.databricksapps.com` to re-authenticate" in message
    assert "run `isaac omni setup` to configure credentials" in message
    assert "`omnigent " not in message


@pytest.mark.asyncio
async def test_serve_tunnel_retries_auth_redirect_after_successful_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Login redirects on an ever-connected runner retry, not exit.

    Databricks Apps signals an expired bearer as a redirect to the
    OAuth login page, not a 401 — e.g. after the machine slept
    through the token's lifetime. A runner that has already served
    this tunnel must keep retrying (the loop-top refresh mints a
    fresh token each attempt) instead of exiting and killing the
    session with ``runner_disconnected``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    login_url = "https://example.databricks.com/oidc/oauth2/v2.0/authorize"
    redirects_after_connect = 5
    attempts: list[int] = []
    sleeps: list[float] = []

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        on_connected: Any = None,
        **_kwargs: Any,
    ) -> None:
        """Connect once, then redirect every reconnect to the login page.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :param on_connected: Successful-upgrade callback from the loop.
        :raises InvalidURI: On every attempt after the first.
        :raises asyncio.CancelledError: Once enough redirects were retried.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        attempts.append(1)
        if len(attempts) == 1:
            on_connected()
            return
        if len(attempts) > 1 + redirects_after_connect:
            raise asyncio.CancelledError
        raise InvalidURI(login_url, "scheme isn't ws or wss")

    async def _sleep(delay: float) -> None:
        """Record retry backoff delays without waiting.

        :param delay: Reconnect delay.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    # Pin jitter to 0 so sleep delays are the unjittered backoff curve.
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_args, **_kw: 0.0)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="https://example.databricksapps.com",
            runner_id="runner_redirect_retry",
            runner_version="0.1.0",
        )

    # One successful connect, then well past the never-connected fatal
    # streak without raising, ending only via the test's cancellation.
    assert len(attempts) == 2 + redirects_after_connect
    # Redirect retries back off (no fatal, no prompt-reconnect reset):
    # 0.5 after the clean first connection, then doubling per redirect
    # up to the 10 s cap.
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 10.0]


@pytest.mark.asyncio
async def test_serve_tunnel_replaces_rejected_host_bootstrap_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected host bearer activates local refresh before tunnel retry."""
    login_url = "https://example.databricks.com/oidc/oauth2/v2.0/authorize"
    seen_tokens: list[str | None] = []

    class _BootstrapFactory:
        """Factory double that switches token when invalidated."""

        def __init__(self) -> None:
            self.invalidated = False

        def __call__(self) -> str:
            return "runner-refreshed-token" if self.invalidated else "host-bootstrap-token"

        def invalidate(self) -> bool:
            if self.invalidated:
                return False
            self.invalidated = True
            return True

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Reject the host token, then stop after observing the replacement."""
        del app, tunnel_url, server_url, runner_id, runner_version, tunnel_token
        seen_tokens.append(auth_token)
        if len(seen_tokens) == 1:
            raise InvalidURI(login_url, "scheme isn't ws or wss")
        raise asyncio.CancelledError

    factory = _BootstrapFactory()
    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="https://example.databricksapps.com",
            runner_id="runner_bootstrap_refresh",
            runner_version="0.1.0",
            auth_token="host-bootstrap-token",
            auth_token_factory=factory,
        )

    assert seen_tokens == ["host-bootstrap-token", "runner-refreshed-token"]


@pytest.mark.asyncio
@pytest.mark.parametrize("keepalive", [(17.0, 41.0), (None, None)], ids=["enabled", "disabled"])
async def test_serve_tunnel_once_sends_bearer_header(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    keepalive: tuple[float | None, float | None],
) -> None:
    """Authenticated remote tunnels pass the bearer on the WS handshake.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import websockets

    class _ConnectKwargs(TypedDict, total=False):
        """Expected kwargs passed to ``websockets.connect``.

        :param additional_headers: Optional handshake headers.
        :param close_timeout: WebSocket close-handshake timeout.
        :param max_size: Maximum inbound WebSocket message size.
        :param ping_interval: Protocol keepalive ping interval (seconds).
        :param ping_timeout: Protocol keepalive PONG timeout (seconds).
        """

        additional_headers: dict[str, str] | None
        close_timeout: float
        open_timeout: float
        max_size: int
        ping_interval: float
        ping_timeout: float
        sock: socket.socket | None

    captured: dict[str, str | _ConnectKwargs] = {}

    class _FakeWS(_CleanCloseWS):
        """WebSocket stub that accepts hello then closes the connection."""

        # Deliberately differ from the requested defaults: read the connection.
        ping_interval, ping_timeout = keepalive
        # What a real connection retains after the peer's clean 1001 close.
        close_code = 1001
        close_reason = "server shutdown"
        protocol = SimpleNamespace(
            close_rcvd=Close(1001, "server shutdown"), close_sent=Close(1001, "")
        )

        async def send(self, data: str) -> None:
            """
            Record the hello frame payload.

            :param data: Encoded tunnel frame JSON.
            :returns: None.
            """
            captured["sent"] = data

    class _ConnectContext:
        """Async context manager returned by fake ``websockets.connect``."""

        async def __aenter__(self) -> _FakeWS:
            """
            Enter and yield the fake WebSocket.

            :returns: The fake WebSocket.
            """
            return _FakeWS()

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> None:
            """
            Exit without suppressing exceptions.

            :param exc_type: Exception type from the context, if any.
            :param exc: Exception value from the context, if any.
            :param tb: Traceback from the context, if any.
            :returns: None.
            """
            del exc_type, exc, tb

    def _fake_connect(url: str, **kwargs: Unpack[_ConnectKwargs]) -> _ConnectContext:
        """
        Capture connection arguments.

        :param url: WebSocket URL passed to ``websockets.connect``.
        :param kwargs: Additional connection keyword arguments.
        :returns: Fake async context manager for the connection.
        """
        captured["url"] = url
        captured["kwargs"] = kwargs
        return _ConnectContext()

    monkeypatch.setattr(websockets, "connect", _fake_connect)
    # No recorded ?o= selector, so no workspace-routing header rides the
    # handshake (keeps the asserted header set exact).
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _server_url: None)

    import logging

    caplog.set_level(logging.INFO, logger="omnigent.runner.transports.ws_tunnel.serve")
    monkeypatch.setenv("OMNIGENT_RUNNER_PRIMARY_SESSION_ID", "session_auth")
    connected: list[int] = []
    close = await _serve_tunnel_once(
        _noop_app,
        tunnel_url="wss://example.databricksapps.com/v1/runners/runner_auth/tunnel",
        server_url="https://example.databricksapps.com",
        runner_id="runner_auth",
        runner_version="0.1.0",
        auth_token="tok-auth",
        tunnel_token="bind-token",
        on_connected=lambda: connected.append(1),
    )

    # The accepted upgrade fires the connected callback exactly once —
    # serve_tunnel relies on it to mark the runner as ever-connected.
    assert connected == [1]
    # A clean close ends the iteration without an exception; the details the
    # connection retains are returned so the reconnect loop's row can name them.
    assert close == serve_module._CloseDetails(1001, "server shutdown", 1001, 1001)
    connected_rows = [
        r for r in caplog.records if getattr(r, "event_name", None) == "runner_connected"
    ]
    assert len(connected_rows) == 1
    assert connected_rows[0].session_id == "session_auth"
    assert connected_rows[0].attributes["runner_id"] == "runner_auth"
    assert connected_rows[0].levelno == logging.INFO
    # The row identifies this socket and process, and the hello carried the
    # same connection id so the server's row joins to it.
    attributes = connected_rows[0].attributes
    assert attributes["reconnect"] is False
    assert attributes["attempt"] == 1
    assert attributes["pid"] == os.getpid()
    assert attributes["downtime_s"] is None
    # A first connect reports how long the process took to come up.
    assert attributes["process_age_ms"] >= 0
    assert attributes["protocol_keepalive_source"] == "websockets_connection"
    assert attributes["protocol_ping_interval_s"] == keepalive[0]
    assert attributes["protocol_ping_timeout_s"] == keepalive[1]
    assert attributes["last_sent_frame_age_s"] >= 0
    sent = captured["sent"]
    assert isinstance(sent, str)
    assert json.loads(sent)["connection_id"] == attributes["connection_id"]

    assert captured["url"] == "wss://example.databricksapps.com/v1/runners/runner_auth/tunnel"
    # A wss:// tunnel carries a verifying SSL context (asserted separately since
    # an SSLContext isn't equality-comparable to a literal).
    kwargs = dict(captured["kwargs"])
    assert isinstance(kwargs.pop("ssl"), ssl.SSLContext)
    # The runner also sends the first-party Origin sentinel so the server's
    # CSWSH origin guard admits the tunnel (a non-browser client), in
    # addition to the bearer and tunnel-binding token.
    assert kwargs == {
        "additional_headers": {
            "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
            "Authorization": "Bearer tok-auth",
            RUNNER_TUNNEL_TOKEN_HEADER: "bind-token",
        },
        # Passed separately so websockets sends the runner's UA instead of adding its own.
        "user_agent_header": client_user_agent(),
        "close_timeout": serve_module._RUNNER_TUNNEL_CLOSE_TIMEOUT_S,
        "open_timeout": serve_module._RUNNER_TUNNEL_OPEN_TIMEOUT_S,
        "max_size": serve_module.RUNNER_TUNNEL_MAX_MESSAGE_BYTES,
        "ping_interval": serve_module.TUNNEL_KEEPALIVE_PING_INTERVAL_S,
        "ping_timeout": serve_module.TUNNEL_KEEPALIVE_PING_TIMEOUT_S,
        "sock": None,
    }
    assert isinstance(captured["sent"], str)
    from omnigent.inner.native_attachments import CAP_FILESYSTEM_ATTACHMENTS
    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, decode_frame

    hello = decode_frame(captured["sent"])
    assert isinstance(hello, HelloFrame)
    assert CAP_NATIVE_STREAM_RECOVERY in hello.capabilities
    # The server learns the same startup time the runner's own row reports.
    assert hello.process_age_ms == attributes["process_age_ms"]
    assert CAP_FILESYSTEM_ATTACHMENTS in hello.capabilities
    from omnigent.harnesses.codex_native.side_chat import CAP_SIDE_CHAT_SETTINGS

    assert CAP_SIDE_CHAT_SETTINGS in hello.capabilities
    from omnigent.host.frames import CAP_CODEX_SIDE_CHAT_RESUME

    assert CAP_CODEX_SIDE_CHAT_RESUME in hello.capabilities
    from omnigent.runner.background_titles.service import CAP_LONG_BACKGROUND_TITLE_INSTRUCTIONS

    assert CAP_LONG_BACKGROUND_TITLE_INSTRUCTIONS in hello.capabilities
    from omnigent.runtime.project_instructions_notice import CAP_PROJECT_INSTRUCTION_REFRESH

    assert CAP_PROJECT_INSTRUCTION_REFRESH in hello.capabilities
    assert CAP_CONNECTION_DELIVERY_NOTICE in hello.capabilities
    from omnigent.runner.transports.ws_tunnel.frames import CAP_REQUEST_BODY_CHUNKS

    assert CAP_REQUEST_BODY_CHUNKS in hello.capabilities

    # A reconnect's row carries the id the loop minted, the streak position
    # and the outage it ended, measured from when the previous connection
    # dropped.
    await _serve_tunnel_once(
        _noop_app,
        tunnel_url="wss://example.databricksapps.com/v1/runners/runner_auth/tunnel",
        server_url="https://example.databricksapps.com",
        runner_id="runner_auth",
        runner_version="0.1.0",
        auth_token="tok-auth",
        tunnel_token="bind-token",
        connection_id="conn-reconnect",
        reconnect=True,
        attempt=2,
        disconnected_monotonic=time.monotonic() - 1.5,
    )
    reconnected = [
        r for r in caplog.records if getattr(r, "event_name", None) == "runner_connected"
    ][1].attributes
    assert reconnected["connection_id"] == "conn-reconnect"
    assert reconnected["reconnect"] is True
    assert reconnected["attempt"] == 2
    assert reconnected["downtime_s"] >= 1.5
    assert reconnected["process_age_ms"] is None
    assert json.loads(captured["sent"])["connection_id"] == "conn-reconnect"
    assert "process_age_ms" not in json.loads(captured["sent"])


async def test_serve_tunnel_once_sends_org_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded ?o= selector rides the tunnel handshake.

    The WS upgrade must name the workspace via ``X-Databricks-Org-Id`` or it
    routes to the account. The selector is keyed by the server URL, not the
    ws tunnel URL, so the handshake resolves it from *server_url*.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import websockets

    captured: dict[str, object] = {}

    class _FakeWS(_CleanCloseWS):
        async def send(self, data: str) -> None:
            del data

    class _Ctx:
        async def __aenter__(self) -> _FakeWS:
            return _FakeWS()

        async def __aexit__(self, *_exc: object) -> None:
            return None

    def _fake_connect(url: str, **kwargs: object) -> _Ctx:
        captured["headers"] = kwargs.get("additional_headers")
        return _Ctx()

    monkeypatch.setattr(websockets, "connect", _fake_connect)
    monkeypatch.setattr(
        "omnigent.cli_auth.load_databricks_org_id", lambda _server_url: "2850744067564480"
    )

    await _serve_tunnel_once(
        _noop_app,
        tunnel_url="wss://acme.databricks.com/v1/runners/r/tunnel",
        server_url="https://acme.databricks.com/api/2.0/omnigent",
        runner_id="r",
        runner_version="0.1.0",
        auth_token="tok",
    )

    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert headers["X-Databricks-Org-Id"] == "2850744067564480"


class _CleanCloseCtx:
    """Async-CM returned by a fake ``websockets.connect`` whose ``ws``
    is already cleanly closed with the given received code."""

    def __init__(self, code: int | None) -> None:
        self._code = code

    async def __aenter__(self) -> _CleanCloseWS:
        return _CleanCloseWS(self._code)

    async def __aexit__(self, *_exc: object) -> bool:
        return False


async def test_runner_retry_row_retains_application_heartbeat_observations(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import websockets

    class HeartbeatWS(_CleanCloseWS):
        ping_interval = 30.0
        ping_timeout = 90.0
        close_code = 1000
        close_reason = ""

        def __init__(self) -> None:
            super().__init__(1000)
            self.received_ping = False

        async def recv(self) -> str:
            if not self.received_ping:
                self.received_ping = True
                return encode_frame(PingFrame(ts=123))
            return await super().recv()

    attempts = 0

    @contextlib.asynccontextmanager
    async def connect(_url, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            raise asyncio.CancelledError
        yield HeartbeatWS()

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(serve_module, "_INITIAL_RECONNECT_DELAY_S", 0.001)
    caplog.set_level(logging.INFO, logger=serve_module.__name__)
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner-diag",
            runner_version="0.1.0",
        )
    connected = next(
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_connected"
    )
    closed = next(
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_tunnel_disconnected"
    )
    assert closed["connection_id"] == connected["connection_id"]
    assert closed["tunnel_side"] == "runner"
    assert closed["protocol_ping_timeout_s"] == 90.0
    assert closed["last_app_ping_received_age_s"] >= 0
    assert closed["last_app_pong_sent_age_s"] >= 0
    assert closed["last_app_pong_received_age_s"] is None
    assert closed["sends_in_flight"] == 0
    assert closed["send_errors"] == 0


async def test_runner_close_freezes_pending_response_send(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cancelling dispatch tasks during disconnect cannot hide an outstanding send."""
    import websockets

    from omnigent.runner.transports.ws_tunnel import diagnostics as diagnostics_module

    monkeypatch.setattr(diagnostics_module, "_SAMPLE_INTERVAL_S", 0.005)
    monkeypatch.setattr(diagnostics_module, "_SLOW_OPERATION_S", 0.01)
    send_entered = asyncio.Event()
    error = ConnectionClosedError(Close(1011, "keepalive ping timeout"), None, None)

    class BlockedWS(_CleanCloseWS):
        async def send(self, data: str) -> None:
            if json.loads(data)["kind"] == "response.head":
                send_entered.set()
                await asyncio.Future()

        async def recv(self) -> str:
            if not send_entered.is_set():
                if not hasattr(self, "requested"):
                    self.requested = True
                    return encode_frame(
                        RequestFrame(id="req-1", method="GET", path="/", headers={})
                    )
                await send_entered.wait()
            while not any(
                getattr(record, "event_name", None) == "runner_tunnel_health"
                for record in caplog.records
            ):
                await asyncio.sleep(0.001)
            raise error

    @contextlib.asynccontextmanager
    async def connect(_url, **_kwargs):
        yield BlockedWS()

    async def app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(websockets, "connect", connect)
    diagnostics = TunnelDiagnostics()
    tasks_before = asyncio.all_tasks()
    with pytest.raises(ConnectionClosedError) as raised:
        await asyncio.wait_for(
            _serve_tunnel_once(
                app,
                tunnel_url="ws://127.0.0.1:8000/v1/runners/runner-diag/tunnel",
                server_url="http://127.0.0.1:8000",
                runner_id="runner-diag",
                runner_version="0.1.0",
                connection_id="conn-blocked-response",
                diagnostics=diagnostics,
            ),
            timeout=2,
        )
    assert raised.value is error
    snapshot = diagnostics.snapshot()
    assert snapshot["sends_in_flight"] == 1
    assert snapshot["oldest_tracked_send_age_s"] >= 0
    assert snapshot["last_received_frame_age_s"] >= 0
    health = next(
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_tunnel_health"
    )
    assert health["connection_id"] == "conn-blocked-response"
    assert health["tunnel_side"] == "runner"
    assert asyncio.all_tasks() == tasks_before


@pytest.mark.parametrize(
    ("graceful_shutdown", "idle_stop"), [(False, False), (True, False), (True, True)]
)
async def test_runner_cancelled_pong_send_keeps_heartbeat_and_send_timings(
    monkeypatch: pytest.MonkeyPatch, graceful_shutdown: bool, idle_stop: bool
) -> None:
    import websockets

    pong_started = asyncio.Event()
    close_frames: list[tuple[int, str]] = []

    class BlockedPongWS(_CleanCloseWS):
        async def send(self, data: str) -> None:
            if json.loads(data)["kind"] == "pong":
                pong_started.set()
                await asyncio.Future()

        async def recv(self) -> str:
            return encode_frame(PingFrame(ts=123))

        async def close(self, code: int = 1000, reason: str = "") -> None:
            close_frames.append((code, reason))

    @contextlib.asynccontextmanager
    async def connect(_url, **_kwargs):
        yield BlockedPongWS()

    monkeypatch.setattr(websockets, "connect", connect)
    now = 100.0
    diagnostics = TunnelDiagnostics(clock=lambda: now)
    tasks_before = asyncio.all_tasks()
    shutdown_event = asyncio.Event() if graceful_shutdown else None
    task = asyncio.create_task(
        _serve_tunnel_once(
            _noop_app,
            tunnel_url="ws://127.0.0.1:8000/v1/runners/runner-diag/tunnel",
            server_url="http://127.0.0.1:8000",
            runner_id="runner-diag",
            runner_version="0.1.0",
            diagnostics=diagnostics,
            shutdown_event=shutdown_event,
        )
    )
    try:
        await asyncio.wait_for(pong_started.wait(), timeout=2)
        now += 6
    finally:
        if idle_stop:
            assert shutdown_event is not None
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=2)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    snapshot = diagnostics.snapshot()
    assert snapshot["last_app_ping_received_age_s"] == 6.0
    assert snapshot["last_app_pong_sent_age_s"] is None
    assert snapshot["send_cancellations"] == 1
    assert snapshot["last_send_outcome"] == "cancelled"
    assert snapshot["send_duration_max_s"] == 6.0
    assert asyncio.all_tasks() == tasks_before
    assert close_frames == ([(1000, RUNNER_IDLE_SHUTDOWN_CLOSE_REASON)] if idle_stop else [])


@pytest.mark.asyncio
async def test_serve_tunnel_once_reraises_received_recycle_close_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean, server-sent 1001 must reach ``serve_tunnel``, not vanish.

    ``ws.recv()`` swallows an OK close code (``ConnectionClosedOK``) by
    design; a server-initiated recycle needs that code to escape so the
    reconnect loop can classify it and use the spread-jitter reconnect
    instead of treating it as an ordinary quiet clean close.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import websockets

    monkeypatch.setattr(websockets, "connect", lambda *_a, **_kw: _CleanCloseCtx(1001))
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _url: None)

    with pytest.raises(ConnectionClosedOK):
        await _serve_tunnel_once(
            _noop_app,
            tunnel_url="ws://127.0.0.1:8000/v1/runners/runner_recycle/tunnel",
            server_url="http://127.0.0.1:8000",
            runner_id="runner_recycle",
            runner_version="0.1.0",
        )


@pytest.mark.asyncio
async def test_serve_tunnel_once_swallows_non_recycle_clean_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain 1000 close still ends the read loop quietly, as before.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import websockets

    monkeypatch.setattr(websockets, "connect", lambda *_a, **_kw: _CleanCloseCtx(1000))
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _url: None)

    # No exception -> the function returned normally, same as today's
    # ``async for`` swallow of an ordinary clean close.
    await _serve_tunnel_once(
        _noop_app,
        tunnel_url="ws://127.0.0.1:8000/v1/runners/runner_clean/tunnel",
        server_url="http://127.0.0.1:8000",
        runner_id="runner_clean",
        runner_version="0.1.0",
    )


@pytest.mark.asyncio
async def test_graceful_drain_fires_hook_and_awaits_inflight_task() -> None:
    """``_graceful_drain`` runs the drain hook, then waits for in-flight tasks.

    The idle-reaper drain must (1) fire ``on_graceful_shutdown`` (which in
    production enqueues the ``[DONE]`` sentinels) and (2) let the in-flight
    ``GET /stream`` dispatch tasks finish emitting those end frames rather than
    cancelling them. Model that with a dispatch task that only completes once
    the hook has "delivered the sentinel".
    """
    drain_calls: list[str] = []
    sentinel_delivered = asyncio.Event()

    async def _inflight_stream() -> None:
        """A relay stream that ends only after the drain hook releases it."""
        await sentinel_delivered.wait()

    def _on_graceful_shutdown() -> None:
        drain_calls.append("drained")
        sentinel_delivered.set()

    task = asyncio.create_task(_inflight_stream())
    dispatch_tasks = {"req-1": task}

    await asyncio.wait_for(
        serve_module._graceful_drain(
            dispatch_tasks=dispatch_tasks,
            on_graceful_shutdown=_on_graceful_shutdown,
        ),
        timeout=5.0,
    )

    # Hook fired, and the in-flight task ran to completion before drain returned
    # (not left dangling) — the whole point of awaiting before the socket close.
    assert drain_calls == ["drained"]
    assert task.done()
    # Non-blocking (already done); re-raises if the task failed/was cancelled.
    assert task.result() is None


@pytest.mark.asyncio
async def test_graceful_drain_bounded_when_task_never_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that never drains must not wedge shutdown forever.

    ``_graceful_drain`` waits only up to its drain timeout; a task still
    running past it is left for the caller's ``_cancel_dispatch_tasks`` to
    clean up. Pin the timeout tiny so the test is fast.
    """
    monkeypatch.setattr(serve_module, "_GRACEFUL_SHUTDOWN_DRAIN_TIMEOUT_S", 0.05)

    async def _never_finishes() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(_never_finishes())
    try:
        # Returns despite the task never finishing — bounded by the timeout.
        await asyncio.wait_for(
            serve_module._graceful_drain(
                dispatch_tasks={"req-stuck": task},
                on_graceful_shutdown=lambda: None,
            ),
            timeout=2.0,
        )
        assert not task.done()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class _ShutdownFakeWS:
    """Fake tunnel socket whose ``recv`` blocks forever and records closes."""

    def __init__(self) -> None:
        self.closed = False
        self.close_frames: list[tuple[int, str]] = []
        self.receiving = asyncio.Event()

    async def send(self, data: str) -> None:
        del data

    async def recv(self) -> str:
        self.receiving.set()
        await asyncio.Event().wait()
        raise AssertionError("recv should have been cancelled")  # pragma: no cover

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_frames.append((code, reason))


def _install_shutdown_fake_ws(monkeypatch: pytest.MonkeyPatch) -> _ShutdownFakeWS:
    """Route ``websockets.connect`` to one :class:`_ShutdownFakeWS`."""
    import websockets

    ws = _ShutdownFakeWS()

    class _Ctx:
        async def __aenter__(self) -> _ShutdownFakeWS:
            return ws

        async def __aexit__(self, *_exc: object) -> None:
            ws.closed = True

    def _fake_connect(url: str, **kwargs: object) -> _Ctx:
        del url, kwargs
        return _Ctx()

    monkeypatch.setattr(websockets, "connect", _fake_connect)
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _server_url: None)
    return ws


@pytest.mark.asyncio
@pytest.mark.parametrize("same_tick_request", [False, True])
async def test_serve_tunnel_once_graceful_shutdown_returns_and_closes(
    monkeypatch: pytest.MonkeyPatch,
    same_tick_request: bool,
) -> None:
    """Shutdown cancels a pending read or drops a simultaneous work frame."""
    shutdown_event = asyncio.Event()
    drain_calls: list[str] = []
    admitted: list[bool] = []
    dispatched: list[str] = []
    ws = _install_shutdown_fake_ws(monkeypatch)
    tasks_before = asyncio.all_tasks()

    async def receive_final_request() -> str:
        shutdown_event.set()
        return encode_frame(
            RequestFrame(
                id="shutdown-race", method="POST", path="/v1/sessions/conv/events", headers={}
            )
        )

    async def app(scope, receive, send):
        dispatched.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    if same_tick_request:
        monkeypatch.setattr(ws, "recv", receive_final_request)
    else:
        shutdown_event.set()

    await asyncio.wait_for(
        _serve_tunnel_once(
            app,
            tunnel_url="wss://acme.databricks.com/v1/runners/r/tunnel",
            server_url="https://acme.databricks.com",
            runner_id="r",
            runner_version="0.1.0",
            auth_token="tok",
            shutdown_event=shutdown_event,
            on_activity=lambda: admitted.append(True),
            on_graceful_shutdown=lambda: drain_calls.append("drained"),
        ),
        timeout=5.0,
    )

    assert drain_calls == ["drained"]
    assert ws.close_frames == [(1000, RUNNER_IDLE_SHUTDOWN_CLOSE_REASON)]
    assert ws.closed is True
    assert admitted == []
    assert dispatched == []
    assert asyncio.all_tasks() == tasks_before


@pytest.mark.asyncio
async def test_serve_tunnel_once_cancelled_shutdown_omits_idle_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal-driven stop cancels the tunnel without attesting idle work.

    SIGTERM and host stops cancel the tunnel task instead of setting the idle
    shutdown event, so their close must not carry the idle-shutdown reason.
    """
    ws = _install_shutdown_fake_ws(monkeypatch)
    task = asyncio.create_task(
        _serve_tunnel_once(
            _noop_app,
            tunnel_url="wss://acme.databricks.com/v1/runners/r/tunnel",
            server_url="https://acme.databricks.com",
            runner_id="r",
            runner_version="0.1.0",
            auth_token="tok",
            shutdown_event=asyncio.Event(),
        )
    )
    await asyncio.wait_for(ws.receiving.wait(), timeout=5.0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert ws.closed is True
    assert ws.close_frames == []


@pytest.mark.asyncio
async def test_serve_tunnel_stops_reconnecting_after_graceful_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a graceful shutdown, ``serve_tunnel`` returns instead of looping.

    Normally ``_serve_tunnel_once`` returning triggers a reconnect. When the
    shutdown event is set, the reconnect loop must exit instead — the idle
    reaper is tearing the tunnel down for good.
    """
    shutdown_event = asyncio.Event()
    calls = 0

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Simulate a connection that ends via graceful shutdown."""
        del app, tunnel_url, server_url, runner_id, runner_version
        del auth_token, tunnel_token
        nonlocal calls
        calls += 1
        shutdown_event.set()

    async def _sleep(delay: float) -> None:
        """Fail loudly if a reconnect backoff is ever reached."""
        del delay
        raise AssertionError("serve_tunnel should not reconnect after graceful shutdown")

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    await asyncio.wait_for(
        serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_graceful",
            runner_version="0.1.0",
            shutdown_event=shutdown_event,
        ),
        timeout=5.0,
    )

    # Exactly one connection attempt, then a clean return (no reconnect).
    assert calls == 1


@pytest.mark.asyncio
async def test_serve_tunnel_disconnect_row_names_local_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A close that breaks while the runner is stopping is a local shutdown.

    The disconnect row shares its classification inputs with the OTel
    counter, so a reset close handshake during shutdown is not reported as a
    transport error announcing a retry the loop never makes.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    import logging

    caplog.set_level(logging.INFO, logger="omnigent.runner.transports.ws_tunnel.serve")
    shutdown_event = asyncio.Event()

    async def _serve_once(app: Any, *, on_connected: Any = None, **_kwargs: Any) -> None:
        """Connect, then lose the socket while shutdown is already requested."""
        del app
        on_connected()
        shutdown_event.set()
        raise ConnectionError("close handshake reset")

    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    await asyncio.wait_for(
        serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_shutdown_reset",
            runner_version="0.1.0",
            shutdown_event=shutdown_event,
        ),
        timeout=5.0,
    )

    rows = [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_tunnel_disconnected"
    ]
    assert [r["disconnect_reason"] for r in rows] == ["local_shutdown"]
    assert rows[0]["connected"] is True
    assert rows[0]["error_type"] == "ConnectionError"
    # The loop slept once and then honoured the shutdown instead of reconnecting.
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_serve_tunnel_disconnect_row_names_clean_close_frames(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A peer's clean 1001 close is attributed from the connection, not an error.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    import logging

    caplog.set_level(logging.INFO, logger="omnigent.runner.transports.ws_tunnel.serve")
    outcomes = iter(["clean_close", "stop"])

    async def _serve_once(app: Any, *, on_connected: Any = None, **_kwargs: Any) -> Any:
        """Connect and end with the peer's 1001, then cancel to end the test."""
        del app
        if next(outcomes) == "clean_close":
            on_connected()
            return serve_module._CloseDetails(1001, "server shutdown", 1001, 1001)
        raise asyncio.CancelledError

    async def _sleep(delay: float) -> None:
        del delay

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_clean_close",
            runner_version="0.1.0",
        )

    rows = [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_tunnel_disconnected"
    ]
    assert len(rows) == 1
    assert rows[0]["disconnect_reason"] == "peer_closed"
    assert rows[0]["connected"] is True
    assert rows[0]["error_type"] is None
    assert (rows[0]["close_code"], rows[0]["close_reason"]) == (1001, "server shutdown")
    assert (rows[0]["close_rcvd_code"], rows[0]["close_sent_code"]) == (1001, 1001)


@pytest.mark.parametrize(
    "malformed",
    [
        pytest.param("not even json", id="bad-json"),
        pytest.param('{"kind": "alien_kind"}', id="unknown-kind"),
        pytest.param('{"kind": "response.head"}', id="missing-required-fields"),
        pytest.param(
            '{"kind":"request","id":"r","method":"GET","path":"/","headers":123}',
            id="bad-optional-field",
        ),
        pytest.param(b"\xff\xfe\xfd", id="bytes-not-utf8"),
    ],
)
@pytest.mark.asyncio
async def test_handle_tunnel_frame_drops_malformed_frame(
    malformed: str | bytes,
) -> None:
    """Malformed frames must be logged and skipped, not raised.

    :param malformed: A raw WebSocket payload that fails to decode.
    :returns: None.
    """
    sent: list[str] = []

    async def _send_text(text: str) -> None:
        """Capture frames the handler would write back.

        :param text: Encoded frame payload.
        :returns: None.
        """
        sent.append(text)

    dispatch_tasks: dict[str, asyncio.Task[None]] = {}

    await _handle_tunnel_frame(_noop_app, malformed, _send_text, dispatch_tasks, {})

    assert dispatch_tasks == {}
    assert sent == []


def _report_keep_warm_failure() -> bool:
    raise RuntimeError("activity state unavailable")


@pytest.mark.parametrize(
    ("report_keep_warm", "expected"),
    [
        pytest.param(None, None, id="not-reported"),
        pytest.param(lambda: True, True, id="keep-warm"),
        pytest.param(lambda: False, False, id="let-it-stop"),
        # Keeping a sandbox warm one extra interval beats stopping an in-use one.
        pytest.param(_report_keep_warm_failure, True, id="failing-report-keeps-warm"),
    ],
)
@pytest.mark.asyncio
async def test_pong_carries_the_runners_keep_warm_report(
    report_keep_warm: Callable[[], bool] | None, expected: bool | None
) -> None:
    """A ping is answered with a pong carrying the runner's keep-warm report.

    :param report_keep_warm: The runner's keep-warm callback, or ``None``.
    :param expected: The ``keep_warm`` value the pong must carry.
    :returns: None.
    """
    sent: list[str] = []

    async def _send_text(text: str) -> None:
        sent.append(text)

    await _handle_tunnel_frame(
        _noop_app,
        encode_frame(PingFrame(ts=123)),
        _send_text,
        {},
        {},
        report_keep_warm=report_keep_warm,
    )

    assert [decode_frame(text) for text in sent] == [PongFrame(ts=123, keep_warm=expected)]


@pytest.mark.asyncio
async def test_handle_tunnel_frame_dispatches_after_malformed_frame() -> None:
    """A valid request following a malformed frame still dispatches.

    :returns: None.
    """
    sent: list[str] = []

    async def _send_text(text: str) -> None:
        """Capture frames the handler would write back.

        :param text: Encoded frame payload.
        :returns: None.
        """
        sent.append(text)

    dispatch_tasks: dict[str, asyncio.Task[None]] = {}

    await _handle_tunnel_frame(_noop_app, "not json", _send_text, dispatch_tasks, {})
    assert dispatch_tasks == {}

    valid = encode_frame(
        RequestFrame(id="req-after-bad", method="GET", path="/health"),
    )
    await _handle_tunnel_frame(_noop_app, valid, _send_text, dispatch_tasks, {})

    task = dispatch_tasks.get("req-after-bad")
    assert task is not None, (
        "Valid request after malformed frame should spawn a dispatch task. "
        "If None, the malformed frame poisoned the handler state."
    )
    await asyncio.gather(task, return_exceptions=True)
    assert task.exception() is None


@pytest.mark.asyncio
async def test_handle_tunnel_frame_marks_request_activity() -> None:
    """HTTP request frames reset the runner idle timer.

    :returns: None.
    """
    activities: list[str] = []

    async def _send_text(text: str) -> None:
        """Ignore response frames from the dispatched request.

        :param text: Encoded tunnel frame.
        :returns: None.
        """
        del text

    dispatch_tasks: dict[str, asyncio.Task[None]] = {}
    raw = encode_frame(RequestFrame(id="req-activity", method="GET", path="/health"))

    await _handle_tunnel_frame(
        _noop_app,
        raw,
        _send_text,
        dispatch_tasks,
        {},
        on_activity=lambda: activities.append("activity"),
    )

    task = dispatch_tasks.get("req-activity")
    assert task is not None
    await asyncio.gather(task, return_exceptions=True)
    assert activities == ["activity"]


@pytest.mark.asyncio
async def test_handle_tunnel_frame_does_not_mark_ping_activity() -> None:
    """Tunnel pings are keepalives and must not prevent idle shutdown.

    :returns: None.
    """
    activities: list[str] = []
    sent: list[str] = []

    async def _send_text(text: str) -> None:
        """Capture the pong frame.

        :param text: Encoded tunnel frame.
        :returns: None.
        """
        sent.append(text)

    await _handle_tunnel_frame(
        _noop_app,
        encode_frame(PingFrame(ts=123)),
        _send_text,
        {},
        {},
        on_activity=lambda: activities.append("activity"),
    )

    assert activities == []
    assert sent, "ping should still receive a pong even though it is not activity"


@pytest.mark.asyncio
async def test_handle_tunnel_frame_marks_websocket_channel_activity() -> None:
    """Tunneled WebSocket channel frames reset the idle timer.

    :returns: None.
    """
    activities: list[str] = []

    async def _send_text(text: str) -> None:
        """Ignore frames emitted by the ASGI websocket task.

        :param text: Encoded tunnel frame.
        :returns: None.
        """
        del text

    ws_channels: dict[str, serve_module._RunnerWSChannel] = {}
    await _handle_tunnel_frame(
        _noop_app,
        encode_frame(WSOpenFrame(ch_id="ch-1", path="/ws")),
        _send_text,
        {},
        ws_channels,
        on_activity=lambda: activities.append("activity"),
    )
    await _handle_tunnel_frame(
        _noop_app,
        encode_frame(WSFrame(ch_id="missing", data="payload")),
        _send_text,
        {},
        ws_channels,
        on_activity=lambda: activities.append("activity"),
    )
    await _handle_tunnel_frame(
        _noop_app,
        encode_frame(WSCloseFrame(ch_id="missing")),
        _send_text,
        {},
        ws_channels,
        on_activity=lambda: activities.append("activity"),
    )

    for channel in list(ws_channels.values()):
        if channel.task is not None:
            channel.task.cancel()
            await asyncio.gather(channel.task, return_exceptions=True)

    assert activities == ["activity", "activity", "activity"]


@pytest.mark.asyncio
async def test_handle_tunnel_frame_marks_request_cancel_activity() -> None:
    """Request-cancel frames reset the idle timer.

    :returns: None.
    """
    activities: list[str] = []

    async def _send_text(text: str) -> None:
        """Ignore outbound frames.

        :param text: Encoded tunnel frame.
        :returns: None.
        """
        del text

    await _handle_tunnel_frame(
        _noop_app,
        encode_frame(RequestCancelFrame(id="missing")),
        _send_text,
        {},
        {},
        on_activity=lambda: activities.append("activity"),
    )

    assert activities == ["activity"]


# ── Auth token refresh tests ─────────────────────────────


@pytest.mark.asyncio
async def test_serve_tunnel_calls_factory_on_each_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token factory is called before each connection attempt.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    tokens: list[str] = []
    call_count = 0

    def _factory() -> str:
        """Return incrementing tokens.

        :returns: Token string.
        """
        nonlocal call_count
        call_count += 1
        return f"tok-{call_count}"

    iteration = 0

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Record the token used for each connection attempt.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token for this attempt.
        :param tunnel_token: Tunnel binding token.
        :returns: None.
        """
        del app, tunnel_url, runner_id, runner_version, tunnel_token
        nonlocal iteration
        iteration += 1
        if auth_token is not None:
            tokens.append(auth_token)

    async def _sleep(delay: float) -> None:
        """Stop after the second reconnect.

        :param delay: Reconnect delay.
        :raises asyncio.CancelledError: After two iterations.
        """
        del delay
        if iteration >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_refresh",
            runner_version="0.1.0",
            auth_token="tok-initial",
            auth_token_factory=_factory,
        )

    # Factory is called before each reconnect, so each iteration
    # gets a fresh token. If tokens are all "tok-initial", the
    # factory was never called.
    assert tokens == ["tok-1", "tok-2"]


@pytest.mark.asyncio
async def test_serve_tunnel_401_with_factory_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 401 triggers a factory refresh and retries with backoff sleep.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    attempt = 0
    sleep_calls = 0

    def _factory() -> str:
        """Return a fresh token.

        :returns: Token string.
        """
        return "tok-refreshed"

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """First call raises 401; second succeeds.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token for this attempt.
        :param tunnel_token: Tunnel binding token.
        :raises InvalidStatus: On first call with 401.
        :returns: None on second call.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise InvalidStatus(Response(401, "Unauthorized", [], b""))

    async def _sleep(_delay: float) -> None:
        """Let the first sleep pass (after 401); cancel after the second.

        :param _delay: Reconnect delay (unused).
        :raises asyncio.CancelledError: On second call.
        """
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    # Should NOT raise RuntimeError — the 401 is retried after
    # refresh with backoff. CancelledError comes from the sleep
    # after the successful second attempt.
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_401_retry",
            runner_version="0.1.0",
            auth_token="tok-expired",
            auth_token_factory=_factory,
        )

    # Two attempts: first 401 → refresh+sleep → second succeeds.
    assert attempt == 2


@pytest.mark.asyncio
async def test_serve_tunnel_401_without_factory_is_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 401 without a factory retries up to the streak cap then fails.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.runner.transports.ws_tunnel.serve import (
        _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS,
    )

    attempt = 0

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Raise 401.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token.
        :param tunnel_token: Tunnel binding token.
        :raises InvalidStatus: Always with 401.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        nonlocal attempt
        attempt += 1
        raise InvalidStatus(Response(401, "Unauthorized", [], b""))

    async def _sleep(_delay: float) -> None:
        """No-op sleep so the streak increments without real waiting.

        :param _delay: Reconnect delay (unused).
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    # No factory → streak hits cap → 401 is fatal.
    with pytest.raises(RuntimeError, match="HTTP 401"):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_no_factory",
            runner_version="0.1.0",
            auth_token="tok-stale",
        )

    assert attempt == _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS


@pytest.mark.asyncio
async def test_serve_tunnel_403_with_factory_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 403 triggers a token refresh and retries with backoff sleep.

    A 403 can occur when a valid token expires while the machine is
    offline (the server returns 403, not 401, in that case). The
    runner refreshes the token, sleeps (normal backoff), and retries.
    If the second attempt succeeds, no RuntimeError is raised.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    attempt = 0
    sleep_calls = 0

    def _factory() -> str:
        """Return a fresh token.

        :returns: Token string.
        """
        return "tok-refreshed"

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """First call raises 403; second succeeds.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token for this attempt.
        :param tunnel_token: Tunnel binding token.
        :raises InvalidStatus: On first call with 403.
        :returns: None on second call.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise InvalidStatus(Response(403, "Forbidden", [], b""))  # type: ignore[arg-type]

    async def _sleep(_delay: float) -> None:
        """Let the first sleep pass; cancel after the second.

        The first sleep follows the 403 (backoff before retry).
        The second sleep follows the successful connection.

        :param _delay: Reconnect delay (unused).
        :raises asyncio.CancelledError: On second call.
        """
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    # Should NOT raise RuntimeError — the 403 is retried after
    # refresh with backoff. CancelledError comes from the sleep
    # after the successful second attempt.
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_403_retry",
            runner_version="0.1.0",
            auth_token="tok-expired",
            auth_token_factory=_factory,
        )

    # Two attempts: first 403 → refresh+sleep → second succeeds.
    assert attempt == 2


@pytest.mark.asyncio
async def test_serve_tunnel_403_persistent_is_fatal_with_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 403 that persists across _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS is fatal.

    After the streak limit is reached the runner raises RuntimeError
    regardless of whether the factory can produce a fresh token.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.runner.transports.ws_tunnel.serve import (
        _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS,
    )

    attempt = 0

    def _factory() -> str:
        """Always return a token (simulates a factory that never goes None).

        :returns: Token string.
        """
        return "tok-refreshed"

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Raise 403 unconditionally.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token.
        :param tunnel_token: Tunnel binding token.
        :raises InvalidStatus: Always with 403.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        nonlocal attempt
        attempt += 1
        raise InvalidStatus(Response(403, "Forbidden", [], b""))  # type: ignore[arg-type]

    async def _sleep(_delay: float) -> None:
        """No-op sleep so the streak increments without real waiting.

        :param _delay: Reconnect delay (ignored).
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    # Persistent 403 → streak hits the cap → RuntimeError.
    with pytest.raises(RuntimeError, match="HTTP 403"):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_403_persistent",
            runner_version="0.1.0",
            auth_token="tok-stale",
            auth_token_factory=_factory,
        )

    # Exactly _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS attempts before giving up.
    assert attempt == _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS


@pytest.mark.asyncio
async def test_serve_tunnel_403_without_factory_is_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 403 without a token factory reaches the streak cap and is fatal.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.runner.transports.ws_tunnel.serve import (
        _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS,
    )

    attempt = 0

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Raise 403.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token.
        :param tunnel_token: Tunnel binding token.
        :raises InvalidStatus: Always with 403.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        nonlocal attempt
        attempt += 1
        raise InvalidStatus(Response(403, "Forbidden", [], b""))  # type: ignore[arg-type]

    async def _sleep(_delay: float) -> None:
        """No-op sleep so the streak increments without real waiting.

        :param _delay: Reconnect delay (ignored).
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    # No factory → streak still hits cap → RuntimeError.
    with pytest.raises(RuntimeError, match="HTTP 403"):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_403_no_factory",
            runner_version="0.1.0",
            auth_token="tok-stale",
        )

    assert attempt == _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS


@pytest.mark.asyncio
async def test_serve_tunnel_reconnect_uses_fresh_token_not_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a disconnect, reconnect sends the REFRESHED token, not
    the initial one.

    This is the integration test for the 1-hour token expiry fix.
    The old code cached the initial token and never called the
    factory for the WebSocket ``Authorization`` header on reconnect.
    Sessions died after the token expired with no way to recover.

    **What a failure proves:** if ``tokens`` contains
    ``"tok-initial"`` on the second attempt, the factory was not
    called before reconnect — the stale token was reused.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    call_count = 0

    def _factory() -> str:
        """Simulate the Databricks SDK minting a fresh token.

        :returns: Token string with incrementing sequence number.
        """
        nonlocal call_count
        call_count += 1
        return f"tok-fresh-{call_count}"

    tokens_used: list[str | None] = []
    iteration = 0

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Record the auth token used per connection, then simulate
        a clean close (disconnect).

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token for this connection attempt.
        :param tunnel_token: Tunnel binding token.
        :returns: None.
        """
        del app, tunnel_url, runner_id, runner_version, tunnel_token
        nonlocal iteration
        iteration += 1
        tokens_used.append(auth_token)

    async def _sleep(delay: float) -> None:
        """Stop after two reconnects so the test terminates.

        :param delay: Reconnect delay.
        :raises asyncio.CancelledError: After two iterations.
        """
        del delay
        if iteration >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_refresh_integration",
            runner_version="0.1.0",
            auth_token="tok-initial",
            auth_token_factory=_factory,
        )

    # Both attempts must use FRESH tokens from the factory, not
    # the stale initial token. "tok-initial" appearing anywhere
    # means the factory was bypassed for that attempt.
    assert len(tokens_used) == 2, f"Expected 2 connection attempts, got {len(tokens_used)}"
    assert "tok-initial" not in tokens_used, (
        f"Stale initial token was reused on reconnect: {tokens_used}. "
        f"The factory should produce fresh tokens for every attempt."
    )
    assert tokens_used == ["tok-fresh-1", "tok-fresh-2"], (
        f"Expected incrementing fresh tokens, got {tokens_used}. "
        f"If both are the same, the factory was cached. If either is "
        f"'tok-initial', the factory was not called before reconnect."
    )


class _StubWS(_CleanCloseWS):
    """Minimal websocket: accepts the hello frame, then closes immediately."""

    async def send(self, _text: str) -> None:
        return None


class _StubConnect:
    """Captures the kwargs passed to ``websockets.connect`` for assertions."""

    def __init__(self, captured: dict[str, Any]) -> None:
        self._captured = captured

    def __call__(self, url: str, **kwargs: Any) -> _StubConnect:
        self._captured["url"] = url
        self._captured["kwargs"] = kwargs
        return self

    async def __aenter__(self) -> _StubWS:
        return _StubWS()

    async def __aexit__(self, *_exc: object) -> bool:
        return False


async def _capture_connect_kwargs(
    monkeypatch: pytest.MonkeyPatch, tunnel_url: str
) -> dict[str, Any]:
    """Drive one ``_serve_tunnel_once`` and return the captured connect kwargs."""
    import websockets

    captured: dict[str, Any] = {}
    monkeypatch.setattr(websockets, "connect", _StubConnect(captured))
    monkeypatch.setattr("omnigent.cli_auth.databricks_request_headers", lambda *_a, **_k: {})
    await _serve_tunnel_once(
        None,  # type: ignore[arg-type]  # app unused: the stub ws closes immediately
        tunnel_url=tunnel_url,
        server_url="https://example.databricks.com",
        runner_id="runner_test",
        runner_version="0.1.0",
    )
    return captured


@pytest.mark.asyncio
async def test_serve_tunnel_passes_ssl_context_for_wss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wss:// tunnel gets a verifying SSL context (fixes empty-trust-store)."""
    captured = await _capture_connect_kwargs(
        monkeypatch, "wss://example.databricks.com/v1/runners/runner_test/tunnel"
    )
    assert isinstance(captured["kwargs"]["ssl"], ssl.SSLContext)


@pytest.mark.asyncio
async def test_serve_tunnel_no_ssl_context_for_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain ws:// tunnel (local runner) passes ssl=None — the library default."""
    captured = await _capture_connect_kwargs(
        monkeypatch, "ws://127.0.0.1:6767/v1/runners/runner_test/tunnel"
    )
    assert captured["kwargs"]["ssl"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("no_proxy", ["", "server.sandbox.test"])
async def test_serve_tunnel_proxy_socket(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    no_proxy: str,
) -> None:
    import logging

    caplog.set_level(logging.INFO, logger=serve_module.__name__)
    proxy_url = "http://proxyuser:proxysecret@127.0.0.1:3128"
    tunnel_url = "ws://server.sandbox.test:8000/v1/runners/runner_test/tunnel"
    monkeypatch.setenv("http_proxy", proxy_url)
    monkeypatch.setenv("no_proxy", no_proxy)

    with socket.socket() as proxy_sock:
        dial = AsyncMock(return_value=proxy_sock)
        monkeypatch.setattr(serve_module, "open_proxy_connect_socket", dial)
        captured = await _capture_connect_kwargs(monkeypatch, tunnel_url)
        proxied = not no_proxy
        assert captured["url"] == tunnel_url
        assert captured["kwargs"]["sock"] is (proxy_sock if proxied else None)
        if proxied:
            dial.assert_awaited_once_with(
                proxy_url, tunnel_url, timeout=serve_module._PROXY_CONNECT_TIMEOUT_S
            )
            assert "via CONNECT proxy http://127.0.0.1:3128" in caplog.text
        else:
            dial.assert_not_awaited()
        assert "proxysecret" not in caplog.text


@pytest.mark.asyncio
async def test_serve_tunnel_dials_direct_when_proxy_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A proxy that cannot open the tunnel leaves the runner on its old direct route."""
    monkeypatch.setenv("http_proxy", "http://proxyuser:proxysecret@127.0.0.1:3128")
    monkeypatch.setattr(
        serve_module,
        "open_proxy_connect_socket",
        AsyncMock(side_effect=OSError("proxy refused CONNECT with status 403")),
    )
    captured = await _capture_connect_kwargs(
        monkeypatch, "ws://server.sandbox.test:8000/v1/runners/runner_test/tunnel"
    )
    assert captured["kwargs"]["sock"] is None
    assert "status 403" in caplog.text
    assert "proxysecret" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("constructor", ConnectionError("test rejection")),
        ("enter", ConnectionError("test rejection")),
        ("enter", asyncio.CancelledError()),
    ],
    ids=["constructor", "enter", "enter-cancelled"],
)
async def test_serve_tunnel_closes_proxy_socket_when_connect_fails(
    monkeypatch: pytest.MonkeyPatch, failure: str, error: BaseException
) -> None:
    """A connect failure before the loop adopts the proxied socket must not leak it."""
    import websockets

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:3128")
    monkeypatch.setattr("omnigent.cli_auth.databricks_request_headers", lambda *_a, **_k: {})
    connect = Mock(return_value=AsyncMock())
    if failure == "constructor":
        connect.side_effect = error
    else:
        connect.return_value.__aenter__.side_effect = error
    monkeypatch.setattr(websockets, "connect", connect)

    with socket.socket() as proxy_sock:
        monkeypatch.setattr(
            serve_module, "open_proxy_connect_socket", AsyncMock(return_value=proxy_sock)
        )
        with pytest.raises(type(error)) as raised:
            await _serve_tunnel_once(
                None,  # type: ignore[arg-type]
                tunnel_url="ws://server.sandbox.test:8000/v1/runners/runner_test/tunnel",
                server_url="https://server.example.test",
                runner_id="runner_test",
                runner_version="0.1.0",
            )
        assert raised.value is error
        assert connect.call_args.kwargs["sock"] is proxy_sock
        assert proxy_sock.fileno() == -1


@pytest.mark.asyncio
async def test_serve_tunnel_403_refreshes_rejected_host_bootstrap_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403-rejected host bearer activates local refresh before retry.

    The local-host launch path hands the runner a one-time snapshot of
    the host's bearer (``_InitialAuthTokenFactory``). When the apiproxy
    edge 403s it (expired), the refreshable-status handler invalidates
    that snapshot so the loop-top refresh resolves the runner's own
    refreshable auth, then retries with the replacement token instead of
    exiting fatally.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    seen_tokens: list[str | None] = []

    class _BootstrapFactory:
        """Factory double that switches token when invalidated."""

        def __init__(self) -> None:
            self.invalidated = False

        def __call__(self) -> str:
            return "runner-refreshed-token" if self.invalidated else "host-bootstrap-token"

        def invalidate(self) -> bool:
            if self.invalidated:
                return False
            self.invalidated = True
            return True

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Reject the host token with 403, then stop after the replacement.

        :raises InvalidStatus: On the first attempt (host bearer).
        :raises asyncio.CancelledError: Once the refreshed token is seen.
        """
        del app, tunnel_url, server_url, runner_id, runner_version, tunnel_token
        seen_tokens.append(auth_token)
        if len(seen_tokens) == 1:
            raise InvalidStatus(Response(403, "Forbidden", [], b""))  # type: ignore[arg-type]
        raise asyncio.CancelledError

    async def _sleep(_delay: float) -> None:
        """Skip the reconnect backoff.

        :param _delay: Reconnect delay (unused).
        :returns: None.
        """

    factory = _BootstrapFactory()
    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_403_bootstrap_refresh",
            runner_version="0.1.0",
            auth_token="host-bootstrap-token",
            auth_token_factory=factory,
        )

    # First attempt used the host bootstrap token (403'd); the second used
    # the runner-local refreshed token — invalidate-and-refresh recovered
    # the session instead of exiting fatally.
    assert seen_tokens == ["host-bootstrap-token", "runner-refreshed-token"]
    assert factory.invalidated is True


@pytest.mark.asyncio
async def test_serve_tunnel_retries_403_forever_once_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403 streak past the fatal bound is survivable once upgraded.

    A runner that already completed an upgrade proved its credentials, so a
    later 403 is almost always a network-path artifact (a dropped VPN whose
    proxy answers the upgrade before it reaches the server) or a credential
    that needs a new sign-in. Exiting would take down every conversation on the
    runner, so the fatal streak applies only before the first successful upgrade.
    Past the first, refreshed retry it waits the slower auth backoff instead, up to
    its 5 minute cap, and keeps retrying there.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.util.tunnel_limits import TUNNEL_AUTH_RETRY_BASE_ENV_VAR

    rejections_after_connect = 12
    attempts: list[int] = []
    sleeps: list[float] = []

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        on_connected: Any = None,
        **_kwargs: Any,
    ) -> None:
        """Connect once, then reject every later upgrade with HTTP 403.

        :param app: Runner ASGI app.
        :param tunnel_url: Tunnel URL.
        :param runner_id: Runner id.
        :param runner_version: Runner version.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :param on_connected: Successful-upgrade callback from the loop.
        :raises InvalidStatus: On every attempt after the first.
        :raises asyncio.CancelledError: Once enough rejections were retried.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        attempts.append(1)
        if len(attempts) == 1:
            on_connected()
            return
        if len(attempts) > 1 + rejections_after_connect:
            raise asyncio.CancelledError
        raise InvalidStatus(Response(403, "Forbidden", [], b""))  # type: ignore[arg-type]

    async def _sleep(delay: float) -> None:
        """Record retry backoff delays without waiting.

        :param delay: Reconnect delay.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.delenv(TUNNEL_AUTH_RETRY_BASE_ENV_VAR, raising=False)
    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    # Pin jitter to 0 so sleep delays are the unjittered backoff curve.
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_args, **_kw: 0.0)

    # No RuntimeError: the rejection count is well past
    # _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS, which would have exited before.
    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_retry_403_forever",
            runner_version="0.1.0",
        )

    assert len(attempts) == 2 + rejections_after_connect
    # The clean close and the first refusal keep the usual short delays; later
    # refusals wait the auth backoff, doubling from 5 s to its 5 min cap and staying
    # there, instead of the 10 s reconnect cap.
    assert sleeps == [0.5, 1.0, 5.0, 10.0, 20.0, 40.0, 80.0, 160.0, *[300.0] * 5]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "quoted"),
    [
        (b"", "no response body"),
        (
            b"<html>\n  <title>403 Forbidden</title>\n" + b"x" * 400,
            ("<html> <title>403 Forbidden</title> " + "x" * 400)[:300] + "…",
        ),
    ],
    ids=["empty", "multiline_html"],
)
async def test_connected_runner_refusal_warning_quotes_response_body(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    body: bytes,
    quoted: str,
) -> None:
    """A refused upgrade after connecting logs the refusal's body as one bounded line.

    An edge or proxy that answers the upgrade usually names itself in the body.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Pytest log capture fixture.
    :param body: Response body sent with the 403.
    :param quoted: Text the warning should end with.
    :returns: None.
    """
    import logging

    attempts = 0

    async def _serve_once(app: Any, *, on_connected: Any = None, **_kwargs: Any) -> None:
        """Connect once, refuse the next upgrade with HTTP 403, then stop.

        :param app: Runner ASGI app.
        :param on_connected: Successful-upgrade callback from the loop.
        :raises InvalidStatus: On the second attempt.
        :raises asyncio.CancelledError: On the third attempt.
        """
        del app
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            on_connected()
            return
        if attempts == 2:
            raise InvalidStatus(Response(403, "Forbidden", Headers(), body))
        raise asyncio.CancelledError

    async def _sleep(_delay: float) -> None:
        """Skip the reconnect backoff.

        :param _delay: Reconnect delay (unused).
        :returns: None.
        """

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    caplog.set_level(logging.WARNING, logger=serve_module.__name__)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_refusal_body",
            runner_version="0.1.0",
        )

    [warning] = [
        record.getMessage()
        for record in caplog.records
        if "after a successful upgrade" in record.getMessage()
    ]
    assert warning.endswith(f"every 5 minutes: {quoted}")


@pytest.mark.asyncio
async def test_connected_runner_backoff_grows_through_other_failures_until_it_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a successful upgrade resets a connected runner's refused-upgrade backoff.

    A 429 or a network failure between refusals keeps the count, so the auth backoff
    keeps growing through the mix instead of falling back to its first step.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.util.tunnel_limits import (
        TUNNEL_AUTH_RETRY_BASE_ENV_VAR,
        tunnel_auth_retry_delay_s,
    )

    steps = ["connect", "403", "403", "429", "403", "network", "403", "connect", "403"]
    streaks: list[int] = []
    auth_waits: list[float | None] = []
    sleeps: list[float] = []

    def _auth_wait(refusals: int) -> float | None:
        streaks.append(refusals)
        auth_waits.append(tunnel_auth_retry_delay_s(refusals))
        return auth_waits[-1]

    async def _serve_once(app: Any, *, on_connected: Any = None, **_kwargs: Any) -> None:
        """Play the next scripted attempt.

        :param app: Runner ASGI app.
        :param on_connected: Successful-upgrade callback from the loop.
        :raises InvalidStatus: For a scripted refusal or rate limit.
        :raises OSError: For a scripted network failure.
        :raises asyncio.CancelledError: Once the script is exhausted.
        """
        del app
        if not steps:
            raise asyncio.CancelledError
        step = steps.pop(0)
        if step == "connect":
            on_connected()
            return
        if step == "network":
            raise OSError("network unreachable")
        raise InvalidStatus(Response(int(step), "Refused", Headers(), b""))

    async def _sleep(delay: float) -> None:
        """Record retry backoff delays without waiting.

        :param delay: Reconnect delay.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.delenv(TUNNEL_AUTH_RETRY_BASE_ENV_VAR, raising=False)
    monkeypatch.setattr(serve_module, "tunnel_auth_retry_delay_s", _auth_wait)
    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_args, **_kw: 0.0)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_backoff_through_other_failures",
            runner_version="0.1.0",
        )

    assert steps == []
    # The 429 and the network failure kept the count; the second connection reset it.
    assert streaks == [1, 2, 3, 4, 1]
    assert auth_waits == [None, 5.0, 10.0, 20.0, None]
    # The runner slept those waits after the 2nd, 3rd and 4th refusals (attempts 3, 5, 7).
    assert [sleeps[2], sleeps[4], sleeps[6]] == [5.0, 10.0, 20.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_shutdown", [False, True])
@pytest.mark.parametrize("application_traffic", [False, True])
async def test_server_silence_reconnects_despite_protocol_pongs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    with_shutdown: bool,
    application_traffic: bool,
) -> None:
    """A live proxy's control PONGs cannot hide a dead application tunnel."""
    import websockets
    from websockets.asyncio.server import ServerConnection

    protocol_pong = asyncio.Event()
    timeout_s = 1.0 if application_traffic else 0.5
    monkeypatch.setattr(serve_module, "RUNNER_TUNNEL_SILENCE_TIMEOUT_S", timeout_s, raising=False)
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _url: None)

    async def peer(ws: ServerConnection) -> None:
        await ws.recv()  # Runner hello.
        await (await ws.ping())
        protocol_pong.set()
        if application_traffic:
            for n in range(8):
                await asyncio.sleep(timeout_s * 0.25)
                await ws.send(encode_frame(PingFrame(ts=n)))
                pong = json.loads(await ws.recv())
                assert pong == {"kind": "pong", "ts": n}
            await ws.close()
        else:
            await ws.wait_closed()

    async with websockets.serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        call = _serve_tunnel_once(
            _noop_app,
            tunnel_url=f"ws://127.0.0.1:{port}/v1/runners/runner_silent/tunnel",
            server_url=f"http://127.0.0.1:{port}",
            runner_id="runner_silent",
            runner_version="0.1.0",
            shutdown_event=asyncio.Event() if with_shutdown else None,
        )
        async with asyncio.timeout(budget(10)):
            if application_traffic:
                await call
            else:
                with pytest.raises(ConnectionError, match="server application ping timeout"):
                    await call

    assert protocol_pong.is_set()
    timeouts = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_server_silence_timeout"
    ]
    assert len(timeouts) == (0 if application_traffic else 1)


@pytest.mark.asyncio
async def test_server_silence_reconnects_the_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The outer tunnel loop replaces a silent socket without stopping its runner."""
    import websockets
    from websockets.asyncio.server import ServerConnection

    shutdown = asyncio.Event()
    hellos: list[dict[str, Any]] = []
    reconnects: list[bool] = []
    monkeypatch.setattr(serve_module, "RUNNER_TUNNEL_SILENCE_TIMEOUT_S", 0.1, raising=False)
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _url: None)

    async def reconnected() -> None:
        reconnects.append(True)

    async def peer(ws: ServerConnection) -> None:
        hellos.append(json.loads(await ws.recv()))
        await (await ws.ping())
        if len(hellos) == 2:
            shutdown.set()
        await ws.wait_closed()

    async with websockets.serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with asyncio.timeout(5):
            await serve_tunnel(
                _noop_app,
                server_url=f"http://127.0.0.1:{port}",
                runner_id="runner_silent",
                runner_version="0.1.0",
                shutdown_event=shutdown,
                on_reconnect=reconnected,
            )

    assert len(hellos) == 2
    assert reconnects == [True]


@pytest.mark.asyncio
async def test_serve_tunnel_once_suspend_resume_aborts_tunnel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A detected wake from system suspend aborts the live tunnel at once.

    On laptop wake the socket is half-open — the server already dropped it —
    so waiting out the ~90s keepalive would leave the session offline that
    whole time. The per-connection suspend watcher must abort the transport
    (unblocking the read) and note the resume so ``serve_tunnel`` reconnects
    promptly.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import websockets

    class _FakeTransport:
        """asyncio-transport stub whose ``abort()`` kills the pending recv."""

        def __init__(self, dead: asyncio.Event) -> None:
            self._dead = dead
            self.aborted = False

        def abort(self) -> None:
            """Record the abort and unblock the fake ``recv``.

            :returns: None.
            """
            self.aborted = True
            self._dead.set()

    class _FakeWS:
        """WebSocket stub whose ``recv()`` blocks until the transport aborts."""

        def __init__(self) -> None:
            self._dead = asyncio.Event()
            self.transport = _FakeTransport(self._dead)
            self.sent: list[str] = []

        async def send(self, data: str) -> None:
            """Accept the hello frame.

            :param data: Encoded frame payload.
            :returns: None.
            """
            self.sent.append(data)

        async def recv(self) -> str:
            """Block until aborted, then fail like a dropped socket.

            :returns: Never returns a frame.
            :raises ConnectionClosedError: Once the transport is aborted.
            """
            await self._dead.wait()
            raise ConnectionClosedError(None, None)

    ws = _FakeWS()

    class _Ctx:
        """Async-CM returned by the fake ``websockets.connect``."""

        async def __aenter__(self) -> _FakeWS:
            """Yield the fake WebSocket.

            :returns: The fake WebSocket.
            """
            return ws

        async def __aexit__(self, *exc_info: object) -> bool:
            """Propagate any exception.

            :param exc_info: Standard ``__aexit__`` triple (unused).
            :returns: ``False`` so the disconnect propagates.
            """
            del exc_info
            return False

    async def _fake_watch(on_resume: Any, **_kwargs: Any) -> None:
        """Fire one resume (simulating a wake), then block until cancelled.

        :param on_resume: The watcher callback under test.
        :param _kwargs: Ignored watcher tuning args.
        :returns: None.
        """
        on_resume(3600.0)
        await asyncio.Event().wait()

    monkeypatch.setattr(websockets, "connect", lambda *_a, **_kw: _Ctx())
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _url: None)
    monkeypatch.setattr(serve_module, "watch_for_resume", _fake_watch)

    noted: list[bool] = []
    # shutdown_event unset -> the production read loop (races recv vs shutdown).
    with pytest.raises(ConnectionClosedError):
        await _serve_tunnel_once(
            _noop_app,
            tunnel_url="ws://127.0.0.1:8000/v1/runners/runner_wake/tunnel",
            server_url="http://127.0.0.1:8000",
            runner_id="runner_wake",
            runner_version="0.1.0",
            shutdown_event=asyncio.Event(),
            on_resume_note=lambda: noted.append(True),
        )

    assert ws.transport.aborted is True
    assert noted == [True]
    # The hello went out before the wake, proving the connection was live.
    assert ws.sent


@pytest.mark.asyncio
async def test_serve_tunnel_wake_forces_prompt_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A noted resume resets the reconnect backoff to the base delay.

    Without the reset, the abrupt close an aborted tunnel produces would ride
    the escalating backoff (e.g. 1s after one prior failure), leaving the
    session unregistered longer than necessary right when the user reopened
    the lid. A wake behaves like a server recycle: reconnect promptly.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    outcomes = iter(["error", "wake", "stop"])
    sleeps: list[float] = []

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        on_resume_note: Any = None,
        **_kwargs: Any,
    ) -> None:
        """Fail once, then simulate a wake-aborted connection, then stop.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param server_url: Server base URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param on_resume_note: Resume-note callback ``serve_tunnel`` passes in.
        :raises ConnectionError: On the first attempt (escalates backoff).
        :raises ConnectionClosedError: On the wake attempt, after noting it.
        :raises asyncio.CancelledError: On the final attempt to end the test.
        """
        del app, tunnel_url, server_url, runner_id, runner_version
        outcome = next(outcomes)
        if outcome == "error":
            raise ConnectionError("temporary outage")
        if outcome == "wake":
            if on_resume_note is not None:
                on_resume_note()
            raise ConnectionClosedError(None, None)
        raise asyncio.CancelledError

    async def _sleep(delay: float) -> None:
        """Record reconnect delays without waiting.

        :param delay: Delay passed to ``asyncio.sleep``.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_args, **_kw: 0.0)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_wake_reset",
            runner_version="0.1.0",
        )

    # Attempt 1 (error) escalates 0.5 -> 1.0; attempt 2 (wake) resets to 0.5
    # instead of sleeping the escalated 1.0.
    assert sleeps == [0.5, 0.5]


@pytest.mark.asyncio
@pytest.mark.parametrize("latch", ["declined_by_server_error", "declined_without_proxy_bearer"])
async def test_serve_tunnel_403_clears_recoverable_decline_and_remints(
    monkeypatch: pytest.MonkeyPatch,
    latch: str,
) -> None:
    """An upgrade 403 clears a recoverable mint decline so the tunnel re-mints.

    When an intermediary 5xx latched the managed-mint factory's ``declined``
    while the server was down, or a no-bearer 401/403 latched it before the
    server would mint for this runner, the factory returns ``None`` without
    touching the network. If the tunnel handshake itself requires the minted
    bearer, the runner must recover without an HTTP callback triggering the
    reset first: the upgrade rejection is the re-auth signal, so the tunnel
    clears the latch and the loop-top refresh re-mints on the next attempt.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param latch: The recoverable-decline attribute the factory latched.
    :returns: None.
    """
    attempt = 0
    tokens: list[str | None] = []

    class _DeclinedFactory:
        """Managed-mint factory stand-in with a recoverable decline."""

        def __init__(self) -> None:
            self.declined = True
            self.declined_by_server_error = latch == "declined_by_server_error"
            self.declined_without_proxy_bearer = latch == "declined_without_proxy_bearer"

        def __call__(self) -> str | None:
            if self.declined:
                return None
            return "tok-reminted"

        def reset_decline(self) -> None:
            self.declined = False
            self.declined_by_server_error = False
            self.declined_without_proxy_bearer = False

    factory = _DeclinedFactory()

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """First (bare) attempt gets 403; the re-minted attempt succeeds.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token for this attempt.
        :param tunnel_token: Tunnel binding token.
        :raises InvalidStatus: On the first, bare attempt.
        :returns: None on the re-minted attempt.
        """
        del app, tunnel_url, runner_id, runner_version, tunnel_token
        nonlocal attempt
        attempt += 1
        tokens.append(auth_token)
        if attempt == 1:
            raise InvalidStatus(Response(403, "Forbidden", [], b""))  # type: ignore[arg-type]

    sleep_calls = 0

    async def _sleep(_delay: float) -> None:
        """Let the post-403 backoff pass; cancel after the success.

        :param _delay: Reconnect delay (unused).
        :raises asyncio.CancelledError: On second call.
        """
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_decline_recovery",
            runner_version="0.1.0",
            auth_token=None,
            auth_token_factory=factory,
        )

    # Attempt 1 goes bare (declined latch); the 403 clears the latch, so
    # attempt 2 carries the re-minted bearer.
    assert tokens == [None, "tok-reminted"]
    assert factory.declined is False


@pytest.mark.asyncio
async def test_serve_tunnel_403_keeps_genuine_no_auth_decline_latched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upgrade 403 does NOT clear a decline from a genuine server refusal.

    A decline latched by HTTP 400/404 (no-auth/header-mode server) is
    definitive; the tunnel rejection path must not re-probe the mint
    endpoint on every retry for a server that already refused to mint.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    resets: list[int] = []

    class _RefusedFactory:
        """Managed-mint factory stand-in with a definitive decline."""

        def __init__(self) -> None:
            self.declined = True
            self.declined_by_server_error = False

        def __call__(self) -> str | None:
            return None

        def reset_decline(self) -> None:
            resets.append(1)

    attempt = 0

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Reject the first attempt with 403, then succeed.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Bearer token for this attempt.
        :param tunnel_token: Tunnel binding token.
        :raises InvalidStatus: On the first attempt.
        :returns: None on later attempts.
        """
        del app, tunnel_url, runner_id, runner_version, auth_token, tunnel_token
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise InvalidStatus(Response(403, "Forbidden", [], b""))  # type: ignore[arg-type]

    sleep_calls = 0

    async def _sleep(_delay: float) -> None:
        """Cancel after the second sleep.

        :param _delay: Reconnect delay (unused).
        :raises asyncio.CancelledError: On second call.
        """
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_definitive_decline",
            runner_version="0.1.0",
            auth_token=None,
            auth_token_factory=_RefusedFactory(),
        )


# ── reconnect backoff stability reset ────────────────────────────────────────


@pytest.mark.asyncio
async def test_serve_tunnel_resets_backoff_after_stable_connection_drops(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An abnormal drop after a stable connection resets the reconnect backoff.

    The backoff must track *consecutive* failures, not cumulative ones.  Two
    early failures escalate it (0.5 → 1.0); a third attempt that connects and
    stays live past the stability window resets it so the very next reconnect
    sleeps the initial 0.5 s instead of the accumulated 2.0 s.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    import logging

    caplog.set_level(logging.INFO, logger="omnigent.runner.transports.ws_tunnel.serve")
    outcomes = iter(["error", "error", "stable_drop", "stop"])
    sleeps: list[float] = []
    handshakes: list[tuple[int, bool, float | None]] = []
    # Provide controlled start/end times for the connected attempt and fall
    # back to the real clock for all other callers (e.g. the asyncio loop).
    _real_monotonic = serve_module.time.monotonic
    controlled = [0.0, 6.0]
    controlled_idx = [0]

    def _fake_monotonic() -> float:
        if controlled_idx[0] < len(controlled):
            val = controlled[controlled_idx[0]]
            controlled_idx[0] += 1
            return val
        return _real_monotonic()

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        on_connected: Any = None,
        **_kwargs: Any,
    ) -> None:
        """Fail twice, then connect-and-drop past the stability window.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param server_url: Server base URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :param on_connected: Upgrade-success callback from the loop.
        :raises ConnectionError: For the first two attempts.
        :raises ConnectionError: For the third attempt after marking connected.
        :raises asyncio.CancelledError: On the final attempt to end the test.
        """
        del app, tunnel_url, server_url, runner_id, runner_version, auth_token, tunnel_token
        handshakes.append(
            (_kwargs["attempt"], _kwargs["reconnect"], _kwargs["disconnected_monotonic"])
        )
        outcome = next(outcomes)
        if outcome == "error":
            raise ConnectionError("outage")
        if outcome == "stable_drop":
            if on_connected is not None:
                on_connected()
            raise ConnectionError("1006 abrupt close")
        raise asyncio.CancelledError

    async def _sleep(delay: float) -> None:
        """Record delays without waiting.

        :param delay: Delay from the reconnect loop.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_a, **_k: 0.0)
    monkeypatch.setattr(serve_module.time, "monotonic", _fake_monotonic)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_stable_drop_reset",
            runner_version="0.1.0",
        )

    # Attempt 1 (error): sleep 0.5 (initial), then double → 1.0
    # Attempt 2 (error): sleep 1.0, then double → 2.0
    # Attempt 3 (stable_drop): connected for 6 s ≥ 5 s → reset delay to 0.5
    # Attempt 4 (stop): CancelledError before sleep
    assert sleeps == [0.5, 1.0, 0.5]
    # Each attempt's row explains the wait: the failed attempts escalate, the
    # stable connection's drop carries its age and the backoff reset.
    rows = [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_tunnel_disconnected"
    ]
    assert [r["attempt"] for r in rows] == [1, 2, 3]
    assert [r["connected"] for r in rows] == [False, False, True]
    assert [r["backoff_reset"] for r in rows] == [False, False, True]
    assert [r["delay_s"] for r in rows] == [0.5, 1.0, 0.5]
    assert [r["connection_age_s"] for r in rows] == [None, None, 6.0]
    assert rows[2]["disconnect_reason"] == "transport_error"
    assert rows[2]["error_type"] == "ConnectionError"
    assert len({r["connection_id"] for r in rows}) == 3
    # The failed attempts count up one streak; the reconnect after the stable
    # drop starts a fresh one and carries when that connection ended, which
    # becomes the connected row's downtime.
    assert handshakes == [(1, False, None), (2, False, None), (3, False, None), (1, True, 6.0)]


@pytest.mark.asyncio
async def test_serve_tunnel_escalates_backoff_without_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consecutive failures with no successful upgrade escalate to the cap.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    attempt = 0
    sleeps: list[float] = []

    async def _serve_once(app: Any, **_kwargs: Any) -> None:
        """Fail every attempt without connecting.

        :param app: Runner ASGI app.
        :raises ConnectionError: Always, to drive backoff escalation.
        :raises asyncio.CancelledError: After enough attempts to reach the cap.
        """
        del app
        nonlocal attempt
        attempt += 1
        if attempt > 6:
            raise asyncio.CancelledError
        raise ConnectionError("unreachable")

    async def _sleep(delay: float) -> None:
        """Record delays without waiting.

        :param delay: Delay from the reconnect loop.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_a, **_k: 0.0)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_pure_escalation",
            runner_version="0.1.0",
        )

    # 0.5 → 1.0 → 2.0 → 4.0 → 8.0 → 10.0 (capped), then CancelledError
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 10.0]


@pytest.mark.asyncio
async def test_serve_tunnel_keeps_escalating_after_brief_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection that drops before the stability window does not reset backoff.

    Flaps (connections that die within a couple of seconds) must not reset the
    counter; otherwise a server that repeatedly accepts then immediately drops
    would hold the delay at the initial value forever.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    outcomes = iter(["error", "error", "brief_drop", "stop"])
    sleeps: list[float] = []
    # Provide controlled start/end times for the brief-drop attempt and fall
    # back to the real clock for all other callers (e.g. the asyncio loop).
    _real_monotonic = serve_module.time.monotonic
    controlled = [0.0, 2.0]
    controlled_idx = [0]

    def _fake_monotonic() -> float:
        if controlled_idx[0] < len(controlled):
            val = controlled[controlled_idx[0]]
            controlled_idx[0] += 1
            return val
        return _real_monotonic()

    async def _serve_once(
        app: Any,
        *,
        tunnel_url: str,
        server_url: str = "",
        runner_id: str,
        runner_version: str,
        auth_token: str | None = None,
        tunnel_token: str | None = None,
        on_connected: Any = None,
        **_kwargs: Any,
    ) -> None:
        """Fail twice, then connect and drop within the stability window.

        :param app: Runner ASGI app.
        :param tunnel_url: WebSocket URL.
        :param server_url: Server base URL.
        :param runner_id: Stable runner id.
        :param runner_version: Runner version string.
        :param auth_token: Optional bearer token.
        :param tunnel_token: Optional tunnel binding token.
        :param on_connected: Upgrade-success callback from the loop.
        :raises ConnectionError: For the first two attempts.
        :raises ConnectionError: For the third attempt (brief: 2 s < 5 s window).
        :raises asyncio.CancelledError: On the final attempt to end the test.
        """
        del app, tunnel_url, server_url, runner_id, runner_version, auth_token, tunnel_token
        outcome = next(outcomes)
        if outcome == "error":
            raise ConnectionError("outage")
        if outcome == "brief_drop":
            if on_connected is not None:
                on_connected()
            raise ConnectionError("dropped quickly")
        raise asyncio.CancelledError

    async def _sleep(delay: float) -> None:
        """Record delays without waiting.

        :param delay: Delay from the reconnect loop.
        :returns: None.
        """
        sleeps.append(delay)

    monkeypatch.setattr(serve_module, "_serve_tunnel_once", _serve_once)
    monkeypatch.setattr(serve_module.asyncio, "sleep", _sleep)
    monkeypatch.setattr(serve_module.random, "uniform", lambda *_a, **_k: 0.0)
    monkeypatch.setattr(serve_module.time, "monotonic", _fake_monotonic)

    with pytest.raises(asyncio.CancelledError):
        await serve_tunnel(
            _noop_app,
            server_url="http://127.0.0.1:8000",
            runner_id="runner_brief_drop_no_reset",
            runner_version="0.1.0",
        )

    # Attempt 1 (error): sleep 0.5, double → 1.0
    # Attempt 2 (error): sleep 1.0, double → 2.0
    # Attempt 3 (brief_drop): connected for 2 s < 5 s; no reset → sleep 2.0
    # Attempt 4 (stop): CancelledError before sleep
    assert sleeps == [0.5, 1.0, 2.0]


class _SilentTunnel:
    """Fake tunnel connection plus an event-loop clock the test can step."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import websockets

        self.incoming: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.pong_started = asyncio.Event()
        self.pong_released = asyncio.Event()
        self.pong_released.set()
        self.transport = Mock()
        self._clock_offset_s = 0.0
        loop = asyncio.get_running_loop()
        real_time = loop.time
        monkeypatch.setattr(loop, "time", lambda: real_time() + self._clock_offset_s)
        monkeypatch.setattr(
            websockets, "connect", lambda *_args, **_kwargs: contextlib.nullcontext(self)
        )
        monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _url: None)

    def advance(self, seconds: float) -> None:
        self._clock_offset_s += seconds

    async def recv(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def send(self, data: str) -> None:
        frame = json.loads(data)
        if frame["kind"] == "pong":
            self.pong_started.set()
            await self.pong_released.wait()
        self.sent.append(frame)

    def pongs(self) -> list[int]:
        return [frame["ts"] for frame in self.sent if frame["kind"] == "pong"]

    def serve(self, app: Any, *, with_shutdown: bool) -> asyncio.Task[Any]:
        return asyncio.create_task(
            _serve_tunnel_once(
                app,
                tunnel_url="ws://127.0.0.1:8000/v1/runners/runner_silent/tunnel",
                server_url="http://127.0.0.1:8000",
                runner_id="runner_silent",
                runner_version="0.1.0",
                shutdown_event=asyncio.Event() if with_shutdown else None,
            )
        )


async def _stop(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_shutdown", [False, True])
@pytest.mark.parametrize(
    "frame",
    [
        RequestFrame(id="work", method="POST", path="/v1/sessions/conv/events", headers=[]),
        WSOpenFrame(ch_id="work", path="/unknown-websocket"),
    ],
    ids=["request", "websocket"],
)
async def test_busy_silent_tunnel_drops_within_the_server_grace(
    monkeypatch: pytest.MonkeyPatch,
    with_shutdown: bool,
    frame: RequestFrame | WSOpenFrame,
) -> None:
    """In-flight work doesn't keep a half-open tunnel past the silence timeout."""
    tunnel = _SilentTunnel(monkeypatch)
    started = asyncio.Event()

    async def app(scope: Any, receive: Any, send: Any) -> None:
        del scope, receive, send
        started.set()
        await asyncio.Event().wait()

    task = tunnel.serve(app, with_shutdown=with_shutdown)
    try:
        tunnel.incoming.put_nowait(encode_frame(frame))
        await asyncio.wait_for(started.wait(), timeout=budget(10))
        tunnel.advance(serve_module.RUNNER_TUNNEL_SILENCE_TIMEOUT_S + 1)
        done, _pending = await asyncio.wait({task}, timeout=budget(5))
        assert done, "in-flight work kept a silent tunnel open"
        with pytest.raises(ConnectionError, match="application ping timeout"):
            task.result()
        tunnel.transport.abort.assert_called_once()
    finally:
        await _stop(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_shutdown", [False, True])
@pytest.mark.parametrize("late_event", ["buffered_frame", "pong", "close"])
async def test_stalled_loop_does_not_renew_an_expired_tunnel(
    monkeypatch: pytest.MonkeyPatch, with_shutdown: bool, late_event: str
) -> None:
    """Timely pings renew the tunnel; anything finishing after the deadline doesn't."""
    tunnel = _SilentTunnel(monkeypatch)
    timeout_s = serve_module.RUNNER_TUNNEL_SILENCE_TIMEOUT_S
    task = tunnel.serve(_noop_app, with_shutdown=with_shutdown)

    async def pong_count(expected: int) -> None:
        async with asyncio.timeout(budget(10)):
            while len(tunnel.pongs()) < expected:
                await asyncio.sleep(0)

    try:
        for ts in (1, 2):
            tunnel.incoming.put_nowait(encode_frame(PingFrame(ts=ts)))
            await pong_count(ts)
            tunnel.advance(timeout_s * 0.75)

        if late_event == "pong":
            tunnel.pong_started.clear()
            tunnel.pong_released.clear()
            tunnel.incoming.put_nowait(encode_frame(PingFrame(ts=3)))
            await asyncio.wait_for(tunnel.pong_started.wait(), timeout=budget(10))
            tunnel.pong_released.set()
        elif late_event == "close":
            tunnel.incoming.put_nowait(ConnectionClosedOK(Close(1001, "going away"), None))
        else:
            tunnel.incoming.put_nowait(encode_frame(PingFrame(ts=3)))
        # Same tick: the loop next runs with the event ready and the deadline passed.
        tunnel.advance(timeout_s)

        done, _pending = await asyncio.wait({task}, timeout=budget(5))
        assert done, "late progress renewed an expired tunnel"
        # A late close still reports its own code, which picks the reconnect policy.
        expected_error = ConnectionClosedOK if late_event == "close" else ConnectionError
        with pytest.raises(expected_error):
            task.result()
        assert tunnel.pongs() == ([1, 2, 3] if late_event == "pong" else [1, 2])
    finally:
        await _stop(task)


@pytest.mark.parametrize("graceful_shutdown", [False, True])
@pytest.mark.parametrize("late_request", [False, True])
@pytest.mark.parametrize("peer_mode", ["silent", "blocked_pong", "pinging"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/sessions/conv/stream"),
        ("POST", "/v1/sessions/conv/events"),
        ("WS", "/unknown-websocket"),
    ],
)
async def test_application_progress_bounds_connection_owned_requests(
    monkeypatch: pytest.MonkeyPatch,
    graceful_shutdown: bool,
    late_request: bool,
    peer_mode: str,
    method: str,
    path: str,
) -> None:
    """Server pings keep long requests alive; silence or a stuck pong ends them."""
    import websockets
    from websockets.asyncio.client import ClientConnection

    blocked_pong = peer_mode == "blocked_pong"
    finishes = peer_mode == "pinging"
    monkeypatch.setattr(serve_module, "RUNNER_TUNNEL_SILENCE_TIMEOUT_S", 0.5)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    finish = asyncio.Event()
    checked = asyncio.Event()
    pong_started = asyncio.Event()
    pong_cancelled = asyncio.Event()
    original_send = ClientConnection.send

    async def send_with_backpressure(self, data, *args, **kwargs):
        if isinstance(data, str) and json.loads(data).get("kind") == "pong":
            if not pong_started.is_set():
                pong_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pong_cancelled.set()
                    raise
        return await original_send(self, data, *args, **kwargs)

    if blocked_pong:
        monkeypatch.setattr(ClientConnection, "send", send_with_backpressure)

    async def app(scope, receive, send):
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
        started.set()
        try:
            await finish.wait()
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1000})
            else:
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def peer(ws):
        await ws.recv()
        if late_request:
            await asyncio.sleep(0.25)
        frame = (
            WSOpenFrame(ch_id="work", path=path)
            if method == "WS"
            else RequestFrame(id="work", method=method, path=path, headers={})
        )
        await ws.send(encode_frame(frame))
        await asyncio.wait_for(started.wait(), timeout=budget(10))
        if blocked_pong:
            await ws.send(encode_frame(PingFrame(ts=122)))
            await asyncio.wait_for(pong_started.wait(), timeout=budget(10))
            await asyncio.wait_for(await ws.ping(), timeout=budget(10))
        if finishes:
            for ts in range(8):
                await asyncio.sleep(0.125)
                await ws.send(encode_frame(PingFrame(ts=ts)))
            assert not cancelled.is_set()
            finish.set()
            while json.loads(await ws.recv())["kind"] not in {"response.end", "ws.close"}:
                pass
        else:
            await asyncio.wait_for(cancelled.wait(), timeout=budget(10))
        checked.set()
        await ws.close()

    async with websockets.serve(peer, "127.0.0.1", 0, ping_interval=None) as server:
        port = server.sockets[0].getsockname()[1]
        task = asyncio.create_task(
            _serve_tunnel_once(
                app,
                tunnel_url=f"ws://127.0.0.1:{port}",
                server_url=f"http://127.0.0.1:{port}",
                runner_id="ownership-control",
                runner_version="test",
                shutdown_event=asyncio.Event() if graceful_shutdown else None,
            )
        )
        try:
            await asyncio.wait_for(checked.wait(), timeout=budget(10))
            if finishes:
                await asyncio.wait_for(task, timeout=budget(10))
            else:
                with pytest.raises(ConnectionError, match="application ping timeout"):
                    await task
            if blocked_pong:
                assert pong_cancelled.is_set() == (not finishes)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                await task


@pytest.mark.asyncio
async def test_pending_sign_in_cancellation_clears_launch_marker(tmp_path, monkeypatch) -> None:
    from omnigent.runner.identity import RUNNER_CONNECT_MARKER_ENV_VAR, sign_in_pending_marker_path

    marker = tmp_path / "runner.connected"
    monkeypatch.setenv(RUNNER_CONNECT_MARKER_ENV_VAR, str(marker))
    task = asyncio.create_task(
        serve_tunnel(
            _noop_app,
            server_url="http://synthetic.invalid",
            runner_id="runner-owned",
            runner_version="0.1",
            auth_token_factory=_SignInFactory(pending_calls=10_000, token=None),
        )
    )
    try:
        async with asyncio.timeout(1):
            while not sign_in_pending_marker_path(marker).exists():
                await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not sign_in_pending_marker_path(marker).exists()
        assert not marker.exists()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
