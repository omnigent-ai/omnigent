"""Tests for server-side harness-login refresh coordination.

Lease/fencing primitives, refresh-on-vend, fail-closed outcomes, the
status machine and the background sweep. The cipher and every refresher
here are labelled fakes — no vendor OAuth, no login broker.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.connections.harness_logins import HarnessLoginConnectionStore
from omnigent.server.harness_logins import (
    HarnessLoginConfig,
    HarnessLoginRefreshRejected,
    HarnessLoginRefreshResult,
    HarnessLoginRefreshSweeper,
    HarnessLoginRefreshUnavailable,
    derive_harness_login_status,
    harness_login_sweep_due,
    refresh_harness_login,
    resolve_harness_login_credential,
    sweep_harness_login_refreshes,
)
from omnigent.server.routes.connections_harness_logins import (
    create_connections_harness_login_router,
)

_ALICE = "alice@example.com"


class FakeSecretBox:  # fake SecretCipher: key- and context-bound
    def __init__(self, key: str = "enc") -> None:
        self._key = key

    def encrypt(self, plaintext: str, *, context) -> str:
        return base64.b64encode(
            json.dumps({"k": self._key, "c": dict(context), "p": plaintext}).encode()
        ).decode("ascii")

    def decrypt(self, ciphertext: str, *, context):
        try:
            data = json.loads(base64.b64decode(ciphertext.encode("ascii")))
        except ValueError:
            return None
        return data["p"] if data["k"] == self._key and data["c"] == dict(context) else None


def _store(db_uri: str, cli: str = "claude") -> HarnessLoginConnectionStore:
    return HarnessLoginConnectionStore(db_uri, FakeSecretBox(), provider=cli)


def _seed(
    store: HarnessLoginConnectionStore,
    *,
    user_id: str = _ALICE,
    expires_in: float = 120,
    secret: dict | None = None,
    metadata: dict | None = None,
) -> None:
    store.upsert(
        user_id,
        secret=secret or {"access_token": "old-access", "refresh_token": "old-refresh"},
        metadata=metadata
        or {
            "expires_at": time.time() + expires_in,
            "status": "connected",
            "tenant": {"organization_id": "org-example"},
        },
    )


class FakeRefresher:
    """Labelled fake refresher: records calls, returns/raises as configured."""

    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._result = result
        self._error = error

    async def __call__(self, user_id: str, cli: str, secret) -> HarnessLoginRefreshResult:
        self.calls.append((cli, dict(secret)))
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return HarnessLoginRefreshResult(
            secret={"access_token": "new-access", "refresh_token": "new-refresh"},
            metadata={"expires_at": time.time() + 3600},
        )


# --- Lease primitives -----------------------------------------------------


def test_lease_contention_one_winner(db_uri: str) -> None:
    store_a, store_b = _store(db_uri), _store(db_uri)  # two "replicas"
    _seed(store_a)
    lease_a = store_a.acquire_refresh_lease(_ALICE, owner="attempt-a", ttl_seconds=60)
    lease_b = store_b.acquire_refresh_lease(_ALICE, owner="attempt-b", ttl_seconds=60)
    assert lease_a is not None
    assert lease_b is None
    assert store_a.release_refresh_lease(_ALICE, lease=lease_a) is True
    lease_b = store_b.acquire_refresh_lease(_ALICE, owner="attempt-b", ttl_seconds=60)
    assert lease_b is not None
    assert lease_b.generation > lease_a.generation


def test_stale_generation_write_is_fenced(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store)
    stale = store.acquire_refresh_lease(_ALICE, owner="attempt-a", ttl_seconds=10, now=1000)
    assert stale is not None
    # Lease expires; a second refresher takes over at a higher generation.
    current = store.acquire_refresh_lease(_ALICE, owner="attempt-b", ttl_seconds=10, now=1011)
    assert current is not None and current.generation > stale.generation
    assert (
        store.write_refreshed(
            _ALICE,
            lease=stale,
            secret={"access_token": "stale-access"},
            metadata={"status": "connected"},
        )
        is False
    )
    assert (
        store.write_refreshed(
            _ALICE,
            lease=current,
            secret={"access_token": "fresh-access", "refresh_token": "fresh-refresh"},
            metadata={"status": "connected", "expires_at": time.time() + 3600},
        )
        is True
    )
    connection = store.get(_ALICE, with_tokens=True)
    assert connection is not None and connection.secret is not None
    assert connection.secret["access_token"] == "fresh-access"


def test_reconnect_fences_in_flight_refresh(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store)
    lease = store.acquire_refresh_lease(_ALICE, owner="attempt-a", ttl_seconds=60)
    assert lease is not None
    _seed(store, secret={"access_token": "reconnected", "refresh_token": "r2"})
    assert (
        store.write_refreshed(_ALICE, lease=lease, secret={"access_token": "stale"}, metadata={})
        is False
    )
    connection = store.get(_ALICE, with_tokens=True)
    assert connection is not None and connection.secret is not None
    assert connection.secret["access_token"] == "reconnected"


# --- Status machine --------------------------------------------------------


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"status": "connected", "expires_at": 10_000}, "connected"),
        ({"status": "connected", "expires_at": 500}, "expiring"),  # within 900s
        ({"status": "connected", "expires_at": 900}, "expiring"),  # boundary
        ({"status": "connected", "expires_at": 901}, "connected"),
        ({"status": "connected", "expires_at": 0}, "needs_relogin"),
        ({"status": "connected", "expires_at": None}, "connected"),
        ({"status": "needs_relogin", "expires_at": 10_000}, "needs_relogin"),
        ({"status": "revoked", "expires_at": 10_000}, "revoked"),
    ],
)
def test_status_machine_derivation(metadata: dict, expected: str) -> None:
    assert derive_harness_login_status(metadata, now=0) == expected


# --- Refresh on vend --------------------------------------------------------


@pytest.mark.asyncio
async def test_vend_refreshes_within_margin_access_only(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=120)  # inside the 300s refresh margin
    refresher = FakeRefresher()
    config = HarnessLoginConfig(cli="claude", refresher=refresher)
    vend = await resolve_harness_login_credential(_ALICE, store=store, client=config)
    assert vend is not None and vend["token"] == "new-access"
    assert "new-refresh" not in json.dumps(vend)
    assert refresher.calls[0][1]["refresh_token"] == "old-refresh"
    stored = store.get(_ALICE, with_tokens=True)
    assert stored is not None and stored.secret is not None
    assert stored.secret["refresh_token"] == "new-refresh"
    assert stored.metadata["status"] == "connected"


@pytest.mark.asyncio
async def test_vend_outside_margin_does_not_refresh(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=3600)
    refresher = FakeRefresher()
    config = HarnessLoginConfig(cli="claude", refresher=refresher)
    vend = await resolve_harness_login_credential(_ALICE, store=store, client=config)
    assert vend is not None and vend["token"] == "old-access"
    assert refresher.calls == []


@pytest.mark.asyncio
async def test_unknown_outcome_fails_closed_and_never_retries(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=-60)  # expired; rotation may have happened
    refresher = FakeRefresher(error=RuntimeError("broker died mid-refresh"))
    config = HarnessLoginConfig(cli="claude", refresher=refresher)
    assert await resolve_harness_login_credential(_ALICE, store=store, client=config) is None
    stored = store.get(_ALICE)
    assert stored is not None
    assert stored.metadata["status"] == "needs_relogin"
    assert stored.metadata["status_reason"] == "refresh_unknown_outcome"
    # A second vend must not present the possibly-rotated chain again.
    assert await resolve_harness_login_credential(_ALICE, store=store, client=config) is None
    assert len(refresher.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status", "reason"),
    [
        (HarnessLoginRefreshRejected("invalid_grant"), "needs_relogin", "refresh_rejected"),
        (HarnessLoginRefreshRejected("seat gone", revoked=True), "revoked", "revoked"),
    ],
)
async def test_definitive_failure_status(db_uri: str, error, status, reason) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=60)
    config = HarnessLoginConfig(cli="claude", refresher=FakeRefresher(error=error))
    assert await resolve_harness_login_credential(_ALICE, store=store, client=config) is None
    stored = store.get(_ALICE)
    assert stored is not None
    assert stored.metadata["status"] == status
    assert stored.metadata["status_reason"] == reason


@pytest.mark.asyncio
async def test_unavailable_refresher_vends_until_expiry_then_needs_relogin(
    db_uri: str,
) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=120)
    config = HarnessLoginConfig(cli="claude")  # no refresher plugged in
    vend = await resolve_harness_login_credential(_ALICE, store=store, client=config)
    assert vend is not None and vend["token"] == "old-access"  # still valid
    _seed(store, expires_in=-60)
    assert await resolve_harness_login_credential(_ALICE, store=store, client=config) is None
    stored = store.get(_ALICE)
    assert stored is not None
    assert stored.metadata["status"] == "needs_relogin"
    assert stored.metadata["status_reason"] == "refresh_unavailable"
    # Retryable: once a refresher exists, vend refreshes and recovers.
    config.refresher = FakeRefresher()
    vend = await resolve_harness_login_credential(_ALICE, store=store, client=config)
    assert vend is not None and vend["token"] == "new-access"


@pytest.mark.asyncio
async def test_refresh_unavailable_exception_is_retryable(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=-60)
    config = HarnessLoginConfig(
        cli="claude", refresher=FakeRefresher(error=HarnessLoginRefreshUnavailable())
    )
    outcome = await refresh_harness_login(_ALICE, config=config, store=store)
    assert outcome == "needs_relogin"
    stored = store.get(_ALICE)
    assert stored is not None
    assert stored.metadata["status_reason"] == "refresh_unavailable"


@pytest.mark.asyncio
async def test_allowlist_rechecked_after_refresh(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=60)
    refresher = FakeRefresher(
        result=HarnessLoginRefreshResult(
            secret={"access_token": "new-access", "refresh_token": "new-refresh"},
            metadata={
                "expires_at": time.time() + 3600,
                "tenant": {"organization_id": "org-other"},
            },
        )
    )
    config = HarnessLoginConfig(
        cli="claude",
        allowlists={"allowed_organization_ids": ("org-example",)},
        refresher=refresher,
    )
    assert await resolve_harness_login_credential(_ALICE, store=store, client=config) is None
    stored = store.get(_ALICE, with_tokens=True)
    assert stored is not None and stored.secret is not None
    assert stored.metadata["status"] == "revoked"
    assert stored.metadata["status_reason"] == "allowlist"
    assert stored.secret["access_token"] == "old-access"  # refreshed secret not stored


@pytest.mark.asyncio
async def test_lease_held_vends_still_valid_token(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store, expires_in=120)
    held = store.acquire_refresh_lease(_ALICE, owner="other-replica", ttl_seconds=60)
    assert held is not None
    refresher = FakeRefresher()
    config = HarnessLoginConfig(cli="claude", refresher=refresher)
    vend = await resolve_harness_login_credential(_ALICE, store=store, client=config)
    assert vend is not None and vend["token"] == "old-access"
    assert refresher.calls == []  # no double refresh of a rotating chain


# --- Sweep ------------------------------------------------------------------


def test_sweep_selection() -> None:
    now = 10_000.0
    config = HarnessLoginConfig(cli="claude", refresher=FakeRefresher())
    due = {"status": "connected", "expires_at": now + 600}  # expiring window
    assert harness_login_sweep_due(config, due, now=now) is True
    assert harness_login_sweep_due(config, {**due, "expires_at": now + 3600}, now=now) is False
    assert harness_login_sweep_due(config, {**due, "status": "revoked"}, now=now) is False
    terminal = {**due, "status": "needs_relogin", "status_reason": "refresh_rejected"}
    assert harness_login_sweep_due(config, terminal, now=now) is False
    retryable = {**due, "status": "needs_relogin", "status_reason": "refresh_unavailable"}
    assert harness_login_sweep_due(config, retryable, now=now) is True
    assert harness_login_sweep_due(config, {"status": "connected"}, now=now) is False
    # Without a refresher, only unmarked expired connections are selected.
    bare = HarnessLoginConfig(cli="claude")
    assert harness_login_sweep_due(bare, due, now=now) is False
    assert harness_login_sweep_due(bare, {**due, "expires_at": now - 1}, now=now) is True
    assert harness_login_sweep_due(bare, {**retryable, "expires_at": now - 1}, now=now) is False


@pytest.mark.asyncio
async def test_sweep_refreshes_due_only_and_flag_gates(db_uri: str) -> None:
    store = _store(db_uri)
    _seed(store, user_id="due@example.com", expires_in=600)  # sweep horizon, not vend margin
    _seed(store, user_id="fresh@example.com", expires_in=7200)
    _seed(
        store,
        user_id="revoked@example.com",
        expires_in=60,
        metadata={"expires_at": time.time() + 60, "status": "revoked", "tenant": {}},
    )
    refresher = FakeRefresher()
    config = HarnessLoginConfig(cli="claude", refresher=refresher)
    counts = await sweep_harness_login_refreshes([(config, store)])
    assert counts == {"refreshed": 1}
    assert len(refresher.calls) == 1
    # Flag off: the pass does nothing at all.
    config.enabled = lambda: False
    _seed(store, user_id="due@example.com", expires_in=60)
    assert await sweep_harness_login_refreshes([(config, store)]) == {}
    assert len(refresher.calls) == 1


@pytest.mark.asyncio
async def test_sweeper_no_loop_while_flag_off(db_uri: str) -> None:
    store = _store(db_uri)
    config = HarnessLoginConfig(cli="claude", enabled=lambda: False)
    sweeper = HarnessLoginRefreshSweeper([(config, store)], interval_seconds=0.01)
    sweeper.ensure_started()
    assert sweeper._task is None
    config.enabled = lambda: True
    sweeper.ensure_started()
    assert sweeper._task is not None
    config.enabled = lambda: False
    await asyncio.wait_for(sweeper._task, timeout=2)  # loop exits when flag off
    await sweeper.stop()


# --- Status API -------------------------------------------------------------


class _HeaderAuth:
    def get_user_id(self, request) -> str | None:
        return request.headers.get("x-test-user")


def test_status_api_connection_status_additive(db_uri: str) -> None:
    store = _store(db_uri)
    config = HarnessLoginConfig(cli="claude")
    app = FastAPI()
    app.include_router(
        create_connections_harness_login_router(config, store, auth_provider=_HeaderAuth()),
        prefix="/v1",
    )
    client = TestClient(app)
    headers = {"x-test-user": _ALICE}
    _seed(store, expires_in=600)
    body = client.get("/v1/connections/claude/status", headers=headers).json()
    assert body["connected"] is True
    assert body["status"] == "connected"  # existing field unchanged
    assert body["connection_status"] == "expiring"
    _seed(
        store,
        metadata={
            "expires_at": time.time() + 3600,
            "status": "revoked",
            "status_reason": "revoked",
            "tenant": {},
        },
    )
    body = client.get("/v1/connections/claude/status", headers=headers).json()
    assert body["connection_status"] == "revoked"
    assert body["status_reason"] == "revoked"


async def test_broker_refresher_adapter_parses_harvested_credential() -> None:
    """Broker refresh output (connect-payload shape) becomes secret+metadata."""
    from omnigent.server.harness_login_broker import BrokerError
    from omnigent.server.harness_logins import _broker_refresher

    class FakeBroker:  # labelled fake broker client
        async def refresh(self, *, user_id, cli, credential):
            assert user_id == "alice@example.com" and cli == "claude"
            return {
                "credential": {
                    "claudeAiOauth": {
                        "accessToken": "new-access",
                        "refreshToken": "new-refresh",
                        "expiresAt": (time.time() + 3600) * 1000,
                        "subscriptionType": "enterprise",
                    }
                },
                "tenant": {"organization_id": "org-example"},
                "email": "alice@example.com",
            }

    result = await _broker_refresher(FakeBroker())(
        "alice@example.com", "claude", {"access_token": "old", "refresh_token": "old-r"}
    )
    assert result.secret == {"access_token": "new-access", "refresh_token": "new-refresh"}
    assert result.metadata["tenant"]["organization_id"] == "org-example"
    assert result.metadata["expires_at"] > time.time()

    class FailingBroker:  # labelled fake
        async def refresh(self, *, user_id, cli, credential):
            raise BrokerError("refresh failed")

    with pytest.raises(HarnessLoginRefreshRejected):
        await _broker_refresher(FailingBroker())("alice@example.com", "claude", {})
