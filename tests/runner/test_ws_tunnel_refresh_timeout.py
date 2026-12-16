"""Verify runner tunnel auth-token refresh times out instead of hanging startup."""

from __future__ import annotations

import threading
import time

import pytest

from omnigent.runner.transports.ws_tunnel import serve


@pytest.mark.asyncio
async def test_refresh_auth_token_times_out_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung token factory times out and falls back to the current token."""
    monkeypatch.setattr(serve, "_AUTH_TOKEN_REFRESH_TIMEOUT_S", 0.05)
    release = threading.Event()

    def _hung_factory() -> str | None:
        release.wait(timeout=5.0)
        return "too-late"

    started = time.monotonic()
    try:
        token = await serve._refresh_auth_token("previous-token", _hung_factory)
    finally:
        release.set()

    assert token == "previous-token"
    assert time.monotonic() - started < 1.0
