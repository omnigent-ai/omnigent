"""The token mint refuses a copied binding token while the runner's live tunnel answers."""

from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest

from omnigent.runner.identity import (
    RUNNER_NONCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.routes import runner_tunnel
from tests.server.integration.test_runner_tunnel_route import (
    _connect_route,
    _mint_route_app,
    _MintingAuthProvider,
    _send_hello,
)
from tests.server.integration.test_runner_tunnel_takeover import _answer_pings

_TOKEN = "mint-nonce-binding-canary"
_RUNNER_ID = token_bound_runner_id(_TOKEN)
_REAL_NONCE = "real-process-nonce"
_COPIED_NONCE = "copied-process-nonce"


def _mint_app() -> object:
    """A mint-capable app whose only owner is the test runner's launch owner.

    :returns: The FastAPI app with the mint and tunnel routes.
    """
    return _mint_route_app(
        auth_provider=_MintingAuthProvider(),
        resolve_managed_runner_owner=lambda rid: (
            "owner@example.com" if rid == _RUNNER_ID else None
        ),
    )


async def _post_mint(app: object, *, nonce: str | None) -> httpx.Response:
    """POST the token mint with the binding token and an optional nonce header.

    :param app: The mint-capable app.
    :param nonce: The ``X-Omnigent-Runner-Nonce`` header value, or ``None`` to omit it.
    :returns: The HTTP response.
    """
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    if nonce is not None:
        headers[RUNNER_NONCE_HEADER] = nonce
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        return await client.post(f"/v1/runners/{_RUNNER_ID}/token", headers=headers)


async def _connect_runner(app: object, nonce: str | None) -> object:
    """Connect the real runner's tunnel with its binding token and advertised nonce.

    :param app: The mint-capable app.
    :param nonce: The hello's runner nonce, or ``None`` for an older build.
    :returns: The connected communicator.
    """
    communicator = await _connect_route(
        app,
        f"/v1/runners/{_RUNNER_ID}/tunnel",
        headers=[(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode("ascii"), _TOKEN.encode("ascii"))],
    )
    await _send_hello(
        communicator, app.state.tunnel_registry, runner_id=_RUNNER_ID, runner_nonce=nonce
    )
    return communicator


@contextlib.asynccontextmanager
async def _answering_runner(app: object, nonce: str | None):
    """A live runner tunnel that answers every ping, torn down on exit.

    :param app: The mint-capable app.
    :param nonce: The hello's runner nonce, or ``None``.
    """
    communicator = await _connect_runner(app, nonce)
    responder = asyncio.create_task(_answer_pings(communicator))
    try:
        yield communicator
    finally:
        responder.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await responder
        communicator.stop()


async def test_a_copied_token_cannot_mint_while_the_real_runner_answers() -> None:
    """A different process presenting the binding token is refused a credential."""
    app = _mint_app()
    async with _answering_runner(app, _REAL_NONCE):
        copied = await _post_mint(app, nonce=_COPIED_NONCE)

    assert copied.status_code == 401, copied.text


async def test_a_copied_token_with_no_nonce_cannot_mint_while_the_runner_answers() -> None:
    """Presenting the token alone, with no process nonce, is refused the same way."""
    app = _mint_app()
    async with _answering_runner(app, _REAL_NONCE):
        copied = await _post_mint(app, nonce=None)

    assert copied.status_code == 401, copied.text


async def test_the_real_runner_renews_with_its_own_nonce() -> None:
    """The runner's own renewal carries the nonce its live tunnel advertised, so it mints."""
    app = _mint_app()
    async with _answering_runner(app, _REAL_NONCE):
        renewal = await _post_mint(app, nonce=_REAL_NONCE)

    assert renewal.status_code == 200, renewal.text
    assert renewal.json()["token"] == "minted-owner-token:owner@example.com:1800"


async def test_a_boot_mint_with_no_live_tunnel_succeeds() -> None:
    """Before the runner has connected there is no live tunnel to contradict the mint."""
    app = _mint_app()

    boot = await _post_mint(app, nonce=_REAL_NONCE)

    assert boot.status_code == 200, boot.text


async def test_an_older_live_tunnel_without_a_nonce_still_allows_the_mint() -> None:
    """A live tunnel from an older build advertises no nonce, so the mint proceeds as before."""
    app = _mint_app()
    async with _answering_runner(app, None):
        mint = await _post_mint(app, nonce=_COPIED_NONCE)

    assert mint.status_code == 200, mint.text


async def test_a_live_tunnel_that_does_not_answer_allows_the_mint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A silent live tunnel does not block the runner's recovery, so the mint proceeds.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(runner_tunnel, "_TAKEOVER_PROBE_TIMEOUT_S", 0.3)
    app = _mint_app()
    communicator = await _connect_runner(app, _REAL_NONCE)
    try:
        mint = await _post_mint(app, nonce=_COPIED_NONCE)
    finally:
        communicator.stop()

    assert mint.status_code == 200, mint.text
