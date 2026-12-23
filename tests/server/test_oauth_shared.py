"""Tests for the helpers both OAuth grant routers share.

:mod:`omnigent.server.routes._oauth` holds the pieces the device grant and the
client-credentials grant answer with identically: the RFC 6749 §5.1 no-store
header pair, the error-response factory that carries it, and the per-key
sliding-window throttle. What is covered here is what a single shared object
makes possible to get wrong once for both grants — a mutated constant, or an
RFC 8628 §3.2 response that leaks its ``device_code`` into a cache.

The grant-specific behaviour lives in ``test_device_auth.py`` and
``test_client_credentials.py``.
"""

from __future__ import annotations

import random
from collections.abc import ItemsView
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.device_grant_store import DeviceGrantStore
from omnigent.server.routes._oauth import (
    NO_STORE_HEADERS,
    SlidingWindowRateLimiter,
    oauth_error,
)
from omnigent.server.routes.device_auth import create_device_auth_router

_COOKIE_SECRET = b"d" * 32


# ── The no-store header constant ──────────────────────────────────


def test_no_store_headers_are_immutable() -> None:
    """The documented constant cannot be edited by a caller.

    One mapping is handed to responses from both grant routers, so a mutable
    one would let any caller silently re-header every later token response in
    the process.
    """
    with pytest.raises(TypeError):
        NO_STORE_HEADERS["Cache-Control"] = "public"  # type: ignore[index]
    with pytest.raises(TypeError):
        NO_STORE_HEADERS["X-Added"] = "1"  # type: ignore[index]
    assert dict(NO_STORE_HEADERS) == {"Cache-Control": "no-store", "Pragma": "no-cache"}


def test_oauth_error_carries_the_no_store_pair_and_merges_extras() -> None:
    """Extra headers merge over the pair without touching the constant."""
    response = oauth_error(
        "invalid_client", status_code=401, headers={"WWW-Authenticate": "Basic"}
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["www-authenticate"] == "Basic"
    assert dict(NO_STORE_HEADERS) == {"Cache-Control": "no-store", "Pragma": "no-cache"}


# ── The shared throttle ───────────────────────────────────────────


def test_sliding_window_allows_up_to_the_ceiling_then_refuses() -> None:
    """Hits are admitted up to the ceiling, then refused until they age out."""
    limiter = SlidingWindowRateLimiter(3, 60, 10)
    assert [limiter.allow("ip", 1000.0) for _ in range(4)] == [True, True, True, False]
    # A key whose hits have aged out is admitted again.
    assert limiter.allow("ip", 1061.0) is True


def test_saturated_limiter_reuses_unexpired_timestamps() -> None:
    """Rejected requests need not copy the full accepted-event window."""
    limiter = SlidingWindowRateLimiter(2048, 60, 10)
    for _ in range(2048):
        assert limiter.allow("ip", 1000.0)
    retained = limiter._hits["ip"]
    for _ in range(128):
        assert limiter.allow("ip", 1001.0) is False
        assert limiter._hits["ip"] is retained
    assert len(retained) == 2048


@pytest.mark.parametrize("maximum", [0, 1, 3, 64])
def test_sliding_window_matches_accepted_events_after_clock_changes(maximum: int) -> None:
    """Expiry follows timestamps even when a live key's clock moves backwards."""
    limiter = SlidingWindowRateLimiter(maximum, 60, 10)
    accepted: dict[str, list[float]] = {}
    generator = random.Random(429)
    now = 1000.0
    for _ in range(1000):
        now += generator.choice((-120.0, -1.0, 0.0, 0.001, 1.0, 60.0, 120.0))
        key = f"ip-{generator.randrange(3)}"
        retained = [stamp for stamp in accepted.get(key, ()) if stamp > now - 60]
        expected = len(retained) < maximum
        assert limiter.allow(key, now) is expected
        if expected:
            retained.append(now)
        accepted[key] = retained
        assert sorted(limiter._hits[key]) == sorted(retained)


def test_existing_key_expires_older_hits_after_clock_rollback() -> None:
    limiter = SlidingWindowRateLimiter(3, 60, 10)
    assert limiter.allow("ip", 1000.0)
    assert limiter.allow("ip", 1030.0)
    assert limiter.allow("ip", 1010.0)
    assert limiter.allow("ip", 1060.0)
    assert limiter.allow("ip", 1069.999) is False
    assert limiter.allow("ip", 1070.0)
    assert limiter.allow("ip", 1089.999) is False
    assert limiter.allow("ip", 1090.0)


def test_full_limiter_does_not_rescan_live_keys_on_every_unknown_key() -> None:
    """Fail-open traffic must not repeatedly scan a full, unexpired table."""

    class CountedHits(dict[str, list[float]]):
        entries_examined = 0

        def items(self) -> ItemsView[str, list[float]]:
            self.entries_examined += len(self)
            return super().items()

    limiter = SlidingWindowRateLimiter(1, 60, 64)
    hits = CountedHits()
    limiter._hits = hits
    for index in range(64):
        assert limiter.allow(f"tracked-{index}", 1000.0)
    for index in range(512):
        assert limiter.allow(f"overflow-{index}", 1001.0)
    assert len(hits) == 64
    assert limiter.allow("tracked-0", 1001.0) is False
    assert hits.entries_examined == 64


def test_full_limiter_reclaims_keys_at_the_exact_window_boundary() -> None:
    """The newest accepted hit, not the first hit, keeps a key live."""
    limiter = SlidingWindowRateLimiter(2, 60, 2)
    assert limiter.allow("refreshed", 1000.0)
    assert limiter.allow("earlier-expiry", 1010.0)
    assert limiter.allow("refreshed", 1050.0)
    assert limiter.allow("overflow", 1069.999)
    assert set(limiter._hits) == {"refreshed", "earlier-expiry"}
    assert limiter.allow("replacement", 1070.0)
    assert set(limiter._hits) == {"refreshed", "replacement"}
    assert limiter.allow("replacement", 1070.0)
    assert limiter.allow("replacement", 1070.0) is False


def test_full_limiter_handles_an_expired_key_refilled_before_the_next_sweep() -> None:
    limiter = SlidingWindowRateLimiter(1, 60, 2)
    assert limiter.allow("refilled", 1000.0)
    assert limiter.allow("later-expiry", 1050.0)
    assert limiter.allow("overflow", 1051.0)
    assert limiter.allow("refilled", 1060.0)
    assert limiter.allow("overflow", 1061.0)
    assert limiter.allow("replacement", 1110.0)
    assert set(limiter._hits) == {"refilled", "replacement"}
    assert limiter.allow("refilled", 1110.0) is False


def test_full_limiter_reclaims_new_keys_recorded_after_a_clock_rollback() -> None:
    """Wall time may move backwards while there is room for another key."""
    limiter = SlidingWindowRateLimiter(1, 60, 3)
    assert limiter.allow("old-a", 1000.0)
    assert limiter.allow("old-b", 1000.0)
    assert limiter.allow("future", 1100.0)
    assert limiter.allow("filler", 1110.0)
    assert limiter.allow("rolled-back", 1000.0)
    assert limiter.allow("replacement", 1060.0)
    assert set(limiter._hits) == {"future", "filler", "replacement"}
    assert limiter.allow("replacement", 1060.0) is False


# ── RFC 8628 §3.2: the device authorize response ──────────────────


def _device_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Mount only the device-grant router, with no client secret configured."""
    monkeypatch.delenv("OMNIGENT_DEVICE_CLIENT_SECRET", raising=False)
    provider = UnifiedAuthProvider(
        source="accounts",
        accounts_config=AccountsConfig(
            cookie_secret=_COOKIE_SECRET,
            session_ttl_hours=8,
            base_url="http://localhost:8000",
            init_admin_password=None,
            invite_ttl_seconds=3600,
            magic_ttl_seconds=300,
        ),
    )
    store = DeviceGrantStore(f"sqlite:///{tmp_path}/dg.db")
    app = FastAPI()
    app.include_router(create_device_auth_router(provider, store))
    return TestClient(app)


def test_device_authorize_response_is_not_cacheable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The authorize 200 carries ``device_code`` + ``user_code``, so no-store.

    RFC 8628 §3.2's body is as sensitive as a token response: the device_code is
    the bearer credential the client later redeems.
    """
    client = _device_app(tmp_path, monkeypatch)
    resp = client.post("/oauth/device/authorize", json={"client_id": "cli"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["device_code"]
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["pragma"] == "no-cache"
