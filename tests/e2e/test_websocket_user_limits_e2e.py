"""E2E: per-user WebSocket connection limits stop one user's socket flood.

Every open ``/v1/sessions/updates`` connection re-reads its watched session
rows on a timer, so one user who opens connections without bound loads the
server for everyone. A per-connection message limit can't stop that, nor a
client that reconnects to get a fresh message budget.

Against a real ``omnigent server`` configured with
``traffic_limits.websocket.sessions_updates.per_user``, these tests check that:

1. a burst of a user's connections up to ``max_connections`` is all served.
   The next one is accepted and then closed with ``1013`` and a JSON reason
   naming ``ws_connections``. The user's open connections and another user's
   connection keep working, and closing one of the user's connections frees
   its slot;
2. a user who keeps reconnecting gets ``connect_burst`` connections, then
   ``1013`` with ``ws_connects`` and a retry hint.

Runs without an LLM::

    .venv/bin/python -m pytest tests/e2e/test_websocket_user_limits_e2e.py -v
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import yaml
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from tests._helpers.live_server import isolated_local_server

_MAX_CONNECTIONS = 3
_CONNECT_BURST = 6
# One new connection per 100 s once the burst is spent, so refill during a
# slow test run can't admit an extra connection.
_CONNECTS_PER_SECOND = 0.01
_SLOT_WAIT_S = 15.0
_USERS = ("alice@example.com", "bob@example.com", "carol@example.com")


@pytest.fixture(scope="module")
def limited_server(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, dict[str, str]]]:
    """A real server with per-user ``sessions_updates`` limits and one session per user."""
    root = tmp_path_factory.mktemp("ws-user-limits")
    config = root / "server.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "traffic_limits": {
                    "websocket": {
                        "sessions_updates": {
                            "per_user": {
                                "max_connections": _MAX_CONNECTIONS,
                                "connects_per_second": _CONNECTS_PER_SECOND,
                                "connect_burst": _CONNECT_BURST,
                            }
                        }
                    }
                }
            }
        )
    )
    with isolated_local_server(root / "server", extra_args=["--config", str(config)]) as base_url:
        sessions: dict[str, str] = {}
        with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False) as client:
            for user in _USERS:
                headers = {"X-Forwarded-Email": user}
                agents = (
                    client.get("/v1/agents", headers=headers).raise_for_status().json()["data"]
                )
                created = client.post(
                    "/v1/sessions", json={"agent_id": agents[0]["id"]}, headers=headers
                )
                created.raise_for_status()
                sessions[user] = created.json()["id"]
        yield base_url, sessions


def _open_updates(base_url: str, user: str) -> ClientConnection:
    """Open ``/v1/sessions/updates`` as *user*; raises if the upgrade itself is refused."""
    return connect(
        base_url.replace("http://", "ws://", 1) + "/v1/sessions/updates",
        origin=base_url,  # type: ignore[arg-type]
        additional_headers={"X-Forwarded-Email": user},
        open_timeout=30,
    )


def _watch(ws: ClientConnection, session_id: str) -> list[str] | ConnectionClosed:
    """Send a ``watch`` and return the snapshot's ids, or how the server closed *ws*."""
    try:
        ws.send(json.dumps({"type": "watch", "session_ids": [session_id]}))
        deadline = time.monotonic() + 10.0
        while True:
            frame = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
            if frame.get("type") == "snapshot":
                return [item["id"] for item in frame["items"]]
    except ConnectionClosed as closed:
        return closed


def _assert_refused(outcome: list[str] | ConnectionClosed, limit: str, what: str) -> int:
    """Check *outcome* is a ``1013`` close naming *limit*; return its retry hint."""
    assert isinstance(outcome, ConnectionClosed), (
        f"the server served {what} (snapshot {outcome}); it should have closed it with 1013"
    )
    assert outcome.rcvd is not None, f"{what} ended without a close frame from the server"
    assert outcome.rcvd.code == 1013, outcome.rcvd
    reason = json.loads(outcome.rcvd.reason)
    assert reason["code"] == "rate_limited"
    assert reason["limit"] == limit
    retry_after = reason["retry_after_s"]
    assert isinstance(retry_after, int) and 1 <= retry_after <= 60, reason
    return retry_after


def test_connections_over_a_users_cap_are_closed(
    limited_server: tuple[str, dict[str, str]],
) -> None:
    base_url, sessions = limited_server
    alice, alice_session = _USERS[0], sessions[_USERS[0]]
    # A reconnect burst of up to the cap is all served.
    with ThreadPoolExecutor(max_workers=_MAX_CONNECTIONS) as pool:
        held = list(pool.map(lambda _: _open_updates(base_url, alice), range(_MAX_CONNECTIONS)))
    try:
        for ws in held:
            assert _watch(ws, alice_session) == [alice_session]

        # One more: accepted (the upgrade succeeds), then closed with the limit.
        with _open_updates(base_url, alice) as extra:
            _assert_refused(
                _watch(extra, alice_session),
                "ws_connections",
                f"alice's connection number {_MAX_CONNECTIONS + 1}",
            )

        # Alice's open connections and Bob's connection are untouched.
        for ws in held:
            assert _watch(ws, alice_session) == [alice_session]
        bob, bob_session = _USERS[1], sessions[_USERS[1]]
        with _open_updates(base_url, bob) as other_user:
            assert _watch(other_user, bob_session) == [bob_session]

        # Closing one of Alice's connections frees its slot.
        held.pop().close()
        deadline = time.monotonic() + _SLOT_WAIT_S
        while True:
            with _open_updates(base_url, alice) as replacement:
                outcome = _watch(replacement, alice_session)
            if outcome == [alice_session]:
                break
            assert time.monotonic() < deadline, f"no slot freed after a close: {outcome}"
            time.sleep(0.2)
    finally:
        for ws in held:
            ws.close()


def test_a_reconnecting_user_runs_out_of_connects(
    limited_server: tuple[str, dict[str, str]],
) -> None:
    base_url, sessions = limited_server
    carol, carol_session = _USERS[2], sessions[_USERS[2]]
    for attempt in range(1, _CONNECT_BURST + 1):
        with _open_updates(base_url, carol) as ws:
            assert _watch(ws, carol_session) == [carol_session], f"connect {attempt}"
    with _open_updates(base_url, carol) as ws:
        _assert_refused(
            _watch(ws, carol_session),
            "ws_connects",
            f"carol's connect number {_CONNECT_BURST + 1}",
        )
