"""E2E: refreshing an OAuth token while the grant store is slow doesn't freeze the server.

``POST /oauth/token`` with ``grant_type=refresh_token`` finds the grant by the
presented token, rotates it to a new refresh token and records the new access
token's issue, all in the grants table. If those statements run on the
server's event loop, a slow database turns every CLI, host or app token refresh
into a stall of every request and socket message the server handles.

The server is real and runs in accounts mode with the device flow on. The test
signs a device client in the way a CLI does: it starts a device flow, the admin
approves it through the consent route, and the device code is exchanged for a
rotating refresh token. Then a bootstrap fault makes the grants table slow: once
the test writes the delay file, every statement on ``device_grants`` waits that
long, in whichever thread runs it, and records when it fired. The test refreshes
the token while a probe GETs ``/health`` back to back. Every probe call that
overlaps the refresh must answer within the limit.

Run: uv run --no-sync pytest tests/e2e/test_oauth_refresh_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.server_runner import ServerRunner, server_runner

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only after the test writes the file.
_SLOW_GRANTS_BOOTSTRAP = """
import os
import re
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_GRANT_DELAY_FILE"]
_FAULT_LOG = os.environ["E2E_GRANT_FAULT_LOG"]
_GRANTS = re.compile(r"\\bdevice_grants\\b", re.IGNORECASE)


@event.listens_for(Engine, "before_cursor_execute")
def _slow_grants(conn, cursor, statement, parameters, context, executemany):
    if not _GRANTS.search(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    with open(_FAULT_LOG, "a") as log:
        log.write(f"{time.time()}\\n")
    time.sleep(seconds)


from omnigent.cli import main

main()
"""
_GRANT_DELAY_S = 0.5
_ADMIN = {"username": "admin", "password": "admin-pw-12345"}
_DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
# A refresh runs several slowed statements, so it takes seconds at this delay. A
# healthy call answers in milliseconds meanwhile; with the grant work on the
# event loop, an overlapping call waits for all of it.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5


def _device_grant_refresh_token(client: httpx.Client) -> str:
    """Sign a device client in like a CLI does; return its (rotating) refresh token."""
    started = client.post("/oauth/device/authorize", json={"client_id": "e2e-loop-cli"})
    started.raise_for_status()
    flow = started.json()
    # The consent route accepts only a login made after the flow began.
    client.post("/auth/login", json=_ADMIN).raise_for_status()
    approved = client.post(
        "/oauth/device/approve",
        data={"user_code": flow["user_code"]},
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert approved.status_code == 200 and "Connected" in approved.text, approved.text
    client.cookies.clear()
    for _ in range(3):
        exchanged = httpx.post(
            f"{client.base_url}/oauth/token",
            data={"grant_type": _DEVICE_CODE_GRANT, "device_code": flow["device_code"]},
            timeout=60,
        )
        if exchanged.status_code == 200:
            return str(exchanged.json()["refresh_token"])
        assert exchanged.json().get("error") == "slow_down", exchanged.text
        time.sleep(flow["interval"] + 1)
    raise AssertionError(f"device code was never exchanged: {exchanged.text}")


def _refresh(base_url: str, refresh_token: str) -> httpx.Response:
    return httpx.post(
        f"{base_url}/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        timeout=120,
    )


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[tuple[ServerRunner, Path, Path]]:
    """Yield an accounts-mode server, its delay file and its fault log."""
    delay_file = tmp_path / "grant-delay-seconds"
    fault_log = tmp_path / "grant-faults.log"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_SLOW_GRANTS_BOOTSTRAP,
        server_env={
            "E2E_GRANT_DELAY_FILE": str(delay_file),
            "E2E_GRANT_FAULT_LOG": str(fault_log),
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_LOCAL_SINGLE_USER": None,
            "OMNIGENT_ACCOUNTS_BASE_URL": "http://127.0.0.1",
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": "ab" * 32,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": _ADMIN["username"],
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": _ADMIN["password"],
            "OMNIGENT_ACCOUNTS_AUTO_OPEN": "0",
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(tmp_path / "admin-creds"),
            "OMNIGENT_DEVICE_GRANT_ENABLED": "1",
        },
        server_cwd=_REPO,
        health_timeout=120,
    ) as owned:
        yield owned, delay_file, fault_log


def test_a_token_refresh_while_the_grant_store_is_slow_keeps_other_requests_fast(
    stack: tuple[ServerRunner, Path, Path],
) -> None:
    owned, delay_file, fault_log = stack
    with httpx.Client(base_url=owned.base_url, trust_env=False, timeout=60) as client:
        old_refresh = _device_grant_refresh_token(client)

    with (
        rest_probe(owned.base_url, "/health") as health_call,
        ResponsivenessProbe(health_call, name="health") as health,
    ):
        health.wait_for_samples(5)
        delay_file.write_text(str(_GRANT_DELAY_S))
        started_wall, started = time.time(), ResponsivenessProbe.mark()
        refreshed = _refresh(owned.base_url, old_refresh)
        ended_wall, ended = time.time(), ResponsivenessProbe.mark()
        delay_file.unlink()
        window = health.window(started, ended, label="GET /health during token refresh")

    # Positive evidence: the refresh minted a new access token and rotated the
    # refresh token, the slow statements fired inside the window, and the
    # rotation is real: the old token is now a replay.
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    new_refresh = body["refresh_token"]
    assert body["access_token"] and body["token_type"] == "Bearer", body
    assert new_refresh != old_refresh, body
    fault_times = [float(line) for line in fault_log.read_text().split()]
    in_window = [t for t in fault_times if started_wall <= t <= ended_wall]
    assert len(in_window) >= 3, (fault_times, started_wall, ended_wall)
    assert ended - started >= 3 * _GRANT_DELAY_S, ended - started
    replayed = _refresh(owned.base_url, old_refresh)
    assert replayed.status_code == 400 and replayed.json()["error"] == "invalid_grant"
    # Replaying a rotated-out token revokes the whole grant.
    after_replay = _refresh(owned.base_url, new_refresh)
    assert after_replay.status_code == 400 and after_replay.json()["error"] == "invalid_grant"

    print(json.dumps({"refresh_s": round(ended - started, 3), "grant_faults": len(in_window)}))
    print(json.dumps(window.as_dict()))
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)


def test_two_refreshes_of_one_token_at_once_still_revoke_the_grant(
    stack: tuple[ServerRunner, Path, Path],
) -> None:
    """Replay detection survives refreshes that overlap while the grant store is slow.

    Two clients present the same refresh token at the same time, as a thief
    racing the legitimate client would. One rotates the grant. The other then
    presents a rotated-out token, which must revoke the whole grant, so the
    winner's fresh token dies too. The slow store makes the two requests
    overlap for seconds, so any interleaving of their lookups would show.
    """
    owned, delay_file, _ = stack
    with httpx.Client(base_url=owned.base_url, trust_env=False, timeout=60) as client:
        token = _device_grant_refresh_token(client)

    start = threading.Barrier(2)
    results: list[httpx.Response] = []

    def present() -> None:
        start.wait()
        results.append(_refresh(owned.base_url, token))

    delay_file.write_text(str(_GRANT_DELAY_S))
    try:
        threads = [threading.Thread(target=present) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
    finally:
        delay_file.unlink(missing_ok=True)

    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 400], [r.text for r in results]
    winner = next(r for r in results if r.status_code == 200)
    loser = next(r for r in results if r.status_code == 400)
    assert loser.json()["error"] == "invalid_grant", loser.text
    # The loser presented a rotated-out token, so the grant is revoked and the
    # winner's replacement token no longer works.
    after = _refresh(owned.base_url, winner.json()["refresh_token"])
    assert after.status_code == 400 and after.json()["error"] == "invalid_grant", after.text
