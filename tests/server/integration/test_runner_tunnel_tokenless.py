"""Tokenless runner tunnels: refused by default, accepted only on the single-user opt-in."""

from __future__ import annotations

import pytest

from omnigent.runner.identity import (
    RUNNER_TUNNEL_TOKEN_HEADER,
    TOKENLESS_DISABLED_REASON,
    TOKENLESS_LIVE_TOKEN_TUNNEL_REASON,
    TOKENLESS_NOT_LOOPBACK_REASON,
    TOKENLESS_PROXIED_REASON,
    TOKENLESS_TOKEN_BOUND_ID_REASON,
    token_bound_runner_id,
)
from omnigent.server.routes.runner_tunnel import _is_proxied_request, _tokenless_tunnel_refusal
from tests.server.integration.test_runner_tunnel_route import (
    _connect_route,
    _send_hello,
    _tunnel_route_app,
)

_LOCAL_RUNNER_ID = "runner_local_stable"


def _close_message_of(communicator_output: dict[str, object]) -> tuple[object, object]:
    """Return the ``(code, reason)`` of a websocket.close message.

    :param communicator_output: The ASGI message the route sent.
    :returns: ``(code, reason)``.
    """
    assert communicator_output["type"] == "websocket.close"
    return communicator_output["code"], communicator_output["reason"]


async def test_a_tokenless_tunnel_is_refused_by_default() -> None:
    """A bare server refuses a loopback runner that sends no binding token."""
    route_app = _tunnel_route_app(allow_tokenless_runner_tunnel=False)
    communicator = await _connect_route(route_app.app, f"/v1/runners/{_LOCAL_RUNNER_ID}/tunnel")

    code, reason = _close_message_of(await communicator.receive_output(timeout=5))

    assert (code, reason) == (4004, TOKENLESS_DISABLED_REASON)
    assert route_app.registry.online_runner_ids() == []


async def test_the_opt_in_accepts_a_tokenless_loopback_runner() -> None:
    """On a single-user loopback server with the opt-in, a tokenless runner registers."""
    route_app = _tunnel_route_app(allow_tokenless_runner_tunnel=True)
    communicator = await _connect_route(route_app.app, f"/v1/runners/{_LOCAL_RUNNER_ID}/tunnel")

    await _send_hello(communicator, route_app.registry, runner_id=_LOCAL_RUNNER_ID)
    try:
        assert route_app.registry.online_runner_ids() == [_LOCAL_RUNNER_ID]
    finally:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})


async def test_the_opt_in_refuses_a_tokenless_tunnel_that_claims_a_token_bound_id() -> None:
    """A tokenless peer cannot register under the id a binding token would derive."""
    route_app = _tunnel_route_app(allow_tokenless_runner_tunnel=True)
    bound_id = token_bound_runner_id("some-binding-token")
    communicator = await _connect_route(route_app.app, f"/v1/runners/{bound_id}/tunnel")

    code, reason = _close_message_of(await communicator.receive_output(timeout=5))

    assert (code, reason) == (4004, TOKENLESS_TOKEN_BOUND_ID_REASON)
    assert route_app.registry.online_runner_ids() == []


async def test_the_opt_in_refuses_a_tokenless_tunnel_through_a_forwarding_proxy() -> None:
    """A request carrying proxy forwarding headers is not treated as local."""
    route_app = _tunnel_route_app(allow_tokenless_runner_tunnel=True)
    communicator = await _connect_route(
        route_app.app,
        f"/v1/runners/{_LOCAL_RUNNER_ID}/tunnel",
        headers=[(b"x-forwarded-for", b"203.0.113.7")],
    )

    code, reason = _close_message_of(await communicator.receive_output(timeout=5))

    assert (code, reason) == (4004, TOKENLESS_PROXIED_REASON)
    assert route_app.registry.online_runner_ids() == []


async def test_the_opt_in_refuses_a_tokenless_tunnel_from_a_remote_peer() -> None:
    """The opt-in never admits a peer that is not loopback."""
    route_app = _tunnel_route_app(allow_tokenless_runner_tunnel=True)
    communicator = await _connect_route(
        route_app.app,
        f"/v1/runners/{_LOCAL_RUNNER_ID}/tunnel",
        client_host="10.1.2.3",
    )

    code, reason = _close_message_of(await communicator.receive_output(timeout=5))

    assert (code, reason) == (4004, TOKENLESS_NOT_LOOPBACK_REASON)


async def test_a_token_bearing_tunnel_is_not_affected_by_the_tokenless_refusal() -> None:
    """A runner that sends its binding token registers whether or not the opt-in is set."""
    token = "default-posture-token"
    runner_id = token_bound_runner_id(token)
    route_app = _tunnel_route_app(allow_tokenless_runner_tunnel=False)
    communicator = await _connect_route(
        route_app.app,
        f"/v1/runners/{runner_id}/tunnel",
        headers=[(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode("ascii"), token.encode("ascii"))],
    )

    await _send_hello(communicator, route_app.registry, runner_id=runner_id)
    try:
        assert route_app.registry.online_runner_ids() == [runner_id]
    finally:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})


def test_refused_tokenless_close_reasons_fit_the_websocket_limit() -> None:
    """Each refusal reason fits in a close frame (123 bytes at most)."""
    reasons = [
        TOKENLESS_DISABLED_REASON,
        TOKENLESS_NOT_LOOPBACK_REASON,
        TOKENLESS_TOKEN_BOUND_ID_REASON,
        TOKENLESS_PROXIED_REASON,
        TOKENLESS_LIVE_TOKEN_TUNNEL_REASON,
    ]
    assert len(set(reasons)) == len(reasons)
    assert all(len(reason.encode("utf-8")) <= 123 for reason in reasons)


@pytest.mark.parametrize(
    ("headers", "proxied"),
    [
        ({}, False),
        ({"host": "127.0.0.1:6767"}, False),
        ({"x-forwarded-for": "203.0.113.7"}, True),
        ({"X-Forwarded-Host": "example.test"}, True),
        ({"forwarded": "for=203.0.113.7"}, True),
        ({"via": "1.1 edge"}, True),
        ({"x-real-ip": "203.0.113.7"}, True),
    ],
    ids=["none", "host-only", "xff", "x-forwarded-host", "forwarded", "via", "x-real-ip"],
)
def test_forwarding_headers_mark_a_request_as_proxied(
    headers: dict[str, str], proxied: bool
) -> None:
    """Proxy forwarding headers are detected whatever their case.

    :param headers: Handshake headers under test.
    :param proxied: Whether the request must be treated as proxied.
    """
    assert _is_proxied_request(headers) is proxied


def test_the_live_token_tunnel_refusal_applies_to_a_tokenless_peer() -> None:
    """A tokenless tunnel is refused while a token-authenticated tunnel holds the id.

    The route refuses a token-bound id first; this checks the live-session rule on its own.
    """

    class _Session:
        token_authenticated = True

    class _Socket:
        headers: dict[str, str] = {}

    reason = _tokenless_tunnel_refusal(
        _Socket(),  # type: ignore[arg-type]
        _LOCAL_RUNNER_ID,
        is_loopback=True,
        allow_tokenless=True,
        live_session=_Session(),  # type: ignore[arg-type]
    )

    assert reason == TOKENLESS_LIVE_TOKEN_TUNNEL_REASON


async def test_the_router_default_refuses_a_tokenless_tunnel() -> None:
    """The production default, with no opt-in argument, refuses a tokenless loopback runner."""
    from fastapi import FastAPI

    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router

    registry = TunnelRegistry()
    app = FastAPI()
    app.include_router(create_runner_tunnel_router(registry), prefix="/v1")
    communicator = await _connect_route(app, f"/v1/runners/{_LOCAL_RUNNER_ID}/tunnel")

    code, reason = _close_message_of(await communicator.receive_output(timeout=5))

    assert (code, reason) == (4004, TOKENLESS_DISABLED_REASON)
    assert registry.online_runner_ids() == []
