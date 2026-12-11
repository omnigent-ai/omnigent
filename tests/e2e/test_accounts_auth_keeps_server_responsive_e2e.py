"""E2E: accounts-mode identity and password routes on a slow database don't freeze the server.

The web app calls ``GET /v1/info`` and ``GET /auth/me`` on every page load in
accounts mode, and users change their own passwords from the account menu. If
these handlers run the account store on the server's event loop, a slow
database turns each request into a stall of every request and socket message
the server handles.

The server is real, runs in accounts mode on SQLite, and boots with an admin.
A bootstrap fault slows the accounts tables: while the test's delay file
exists, every statement on ``users`` or ``account_tokens`` waits that long, in
whichever thread runs it, and records whether that thread was the server's
event loop. A second fault file slows only the password write
(``UPDATE users SET … password_hash``).

- Three tests each send one request with the accounts tables slowed, while a
  probe GETs ``/health`` back to back: ``GET /auth/me``, ``GET /v1/info``, and
  ``POST /auth/users/me/password``. None of their accounts statements may run
  on the loop, and every probe call that overlaps the request must answer
  within the limit.
- The last test keeps the order the loop gave a password change and an admin
  reset of the same account: a reset sent while the change's write is held
  must wait for it, then apply. Its new password must be the one that works.

Run: uv run --no-sync pytest tests/e2e/test_accounts_auth_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.polling import poll_until

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay files per statement keeps
# setup fast: a delay applies only while the test's file exists.
_SLOW_ACCOUNTS_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_ACCOUNTS_DELAY_FILE = os.environ["E2E_ACCOUNTS_DELAY_FILE"]
_PASSWORD_WRITE_DELAY_FILE = os.environ["E2E_PASSWORD_WRITE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_ACCOUNTS_HITS_FILE"]
_ACCOUNTS_STATEMENT = re.compile(
    r"\\b(?:FROM|UPDATE|INTO|JOIN)\\s+(?:users|account_tokens)\\b", re.IGNORECASE
)
_PASSWORD_WRITE = re.compile(
    r"^\\s*UPDATE users SET\\b.*\\bpassword_hash\\b", re.IGNORECASE | re.DOTALL
)
_loop_threads = set()


def _delay(path):
    try:
        with open(path) as delay:
            return float(delay.read())
    except FileNotFoundError:
        return None


@event.listens_for(Engine, "before_cursor_execute")
def _slow_accounts(conn, cursor, statement, parameters, context, executemany):
    seconds = None
    if _PASSWORD_WRITE.search(statement):
        seconds = _delay(_PASSWORD_WRITE_DELAY_FILE)
    if seconds is None and _ACCOUNTS_STATEMENT.search(statement):
        seconds = _delay(_ACCOUNTS_DELAY_FILE)
    if seconds is None:
        return
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {where} {' '.join(statement.split()[:2])}\\n")
    time.sleep(seconds)


_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_ADMIN = {"username": "admin", "password": "admin-pw-12345"}
_ACCOUNTS_DELAY_S = 1.0
# A healthy call answers in milliseconds while the request runs; an accounts
# statement on the loop holds every call for at least the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 3
# Long enough that the reset reaches its account read well inside the held
# change, even on a loaded host.
_HELD_PASSWORD_WRITE_S = 3.0


@dataclass(frozen=True)
class _Server:
    base_url: str
    accounts_delay: Path
    password_write_delay: Path
    hits: Path
    admin_token: str


def _switch_fault_on(delay_file: Path, seconds: float) -> None:
    """Write a delay file atomically, so a concurrent statement never reads it half-written."""
    staged = delay_file.with_suffix(".tmp")
    staged.write_text(str(seconds))
    os.replace(staged, delay_file)


def _hits(path: Path) -> list[tuple[float, str, str]]:
    """The fault's record of each slowed statement: ``(wall time, loop|worker, verb)``."""
    if not path.exists():
        return []
    rows = (line.split(maxsplit=2) for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where, verb) for at, where, verb in rows]


def _login(base_url: str, username: str, password: str) -> httpx.Response:
    return httpx.post(
        f"{base_url}/auth/login",
        json={"username": username, "password": password},
        trust_env=False,
        timeout=120.0,
    )


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _add_user(server: _Server, username: str, password: str) -> str:
    """Invite and register a non-admin user; return their session token."""
    invited = httpx.post(
        f"{server.base_url}/auth/invite",
        json={"is_admin": False},
        headers=_bearer(server.admin_token),
        trust_env=False,
        timeout=120.0,
    )
    invited.raise_for_status()
    registered = httpx.post(
        f"{server.base_url}/auth/register",
        json={"invite": invited.json()["token"], "username": username, "password": password},
        trust_env=False,
        timeout=120.0,
    )
    registered.raise_for_status()
    return str(registered.json()["token"])


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Server]:
    """One accounts-mode server with the fault installed and the admin signed in."""
    root = tmp_path_factory.mktemp("accounts-loop")
    accounts_delay, password_write_delay = root / "accounts-delay", root / "password-write-delay"
    hits = root / "accounts-hits"
    with isolated_local_server(
        root / "server",
        bootstrap=_SLOW_ACCOUNTS_BOOTSTRAP,
        env={
            "E2E_ACCOUNTS_DELAY_FILE": str(accounts_delay),
            "E2E_PASSWORD_WRITE_DELAY_FILE": str(password_write_delay),
            "E2E_ACCOUNTS_HITS_FILE": str(hits),
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_LOCAL_SINGLE_USER": None,
            "OMNIGENT_ACCOUNTS_BASE_URL": "http://127.0.0.1",
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": "ab" * 32,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": _ADMIN["username"],
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": _ADMIN["password"],
            "OMNIGENT_ACCOUNTS_AUTO_OPEN": "0",
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(root / "admin-creds"),
        },
        cwd=_REPO,
    ) as base_url:
        signed_in = _login(base_url, _ADMIN["username"], _ADMIN["password"])
        signed_in.raise_for_status()
        yield _Server(
            base_url, accounts_delay, password_write_delay, hits, str(signed_in.json()["token"])
        )


def _slow_request(
    server: _Server, label: str, send: Callable[[], httpx.Response]
) -> tuple[httpx.Response, list[str], float, ProbeWindow]:
    """Send one request with the accounts tables slowed, probing ``/health`` meanwhile.

    :returns: The response, where each slowed statement inside the request ran,
        how long the request took, and the probe window.
    """
    with (
        rest_probe(server.base_url, "/health") as health_call,
        ResponsivenessProbe(health_call, name="health") as health,
    ):
        health.wait_for_samples(5)
        _switch_fault_on(server.accounts_delay, _ACCOUNTS_DELAY_S)
        started, started_wall = ResponsivenessProbe.mark(), time.time()
        try:
            resp = send()
            ended, ended_wall = ResponsivenessProbe.mark(), time.time()
        finally:
            server.accounts_delay.unlink(missing_ok=True)
        window = health.window(started, ended, label=label)
    during = [where for at, where, _ in _hits(server.hits) if started_wall <= at <= ended_wall]
    took_s = ended_wall - started_wall
    print(
        json.dumps({"accounts_statements": during, "took_s": round(took_s, 3), **window.as_dict()})
    )
    return resp, during, took_s, window


def _assert_off_loop_and_responsive(during: list[str], took_s: float, window: ProbeWindow) -> None:
    # Positive evidence: the request ran slowed accounts statements and waited for them.
    assert during, "no accounts statement reached the slowed tables during the request"
    assert took_s >= _ACCOUNTS_DELAY_S, (took_s, during)
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"accounts-store statements on the event loop: {on_loop} (expected 0); "
        f"all statements: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)


def test_auth_me_with_a_slow_accounts_table_keeps_other_requests_fast(server: _Server) -> None:
    resp, during, took_s, window = _slow_request(
        server,
        "GET /health while GET /auth/me",
        lambda: httpx.get(
            f"{server.base_url}/auth/me",
            headers=_bearer(server.admin_token),
            trust_env=False,
            timeout=120.0,
        ),
    )
    resp.raise_for_status()
    assert resp.json()["id"] == _ADMIN["username"], resp.json()
    _assert_off_loop_and_responsive(during, took_s, window)


def test_server_info_with_a_slow_accounts_table_keeps_other_requests_fast(
    server: _Server,
) -> None:
    resp, during, took_s, window = _slow_request(
        server,
        "GET /health while GET /v1/info",
        lambda: httpx.get(f"{server.base_url}/v1/info", trust_env=False, timeout=120.0),
    )
    resp.raise_for_status()
    # The admin has a password, so first-run setup is not pending.
    assert resp.json()["needs_setup"] is False, resp.json()
    _assert_off_loop_and_responsive(during, took_s, window)


def test_a_password_change_with_a_slow_accounts_table_keeps_other_requests_fast(
    server: _Server,
) -> None:
    token = _add_user(server, "carol", "carol-old-pw-1")
    resp, during, took_s, window = _slow_request(
        server,
        "GET /health while POST /auth/users/me/password",
        lambda: httpx.post(
            f"{server.base_url}/auth/users/me/password",
            json={"old_password": "carol-old-pw-1", "new_password": "carol-new-pw-1"},
            headers=_bearer(token),
            trust_env=False,
            timeout=120.0,
        ),
    )
    assert resp.status_code == 204, resp.text
    assert _login(server.base_url, "carol", "carol-new-pw-1").status_code == 200
    assert _login(server.base_url, "carol", "carol-old-pw-1").status_code == 401
    _assert_off_loop_and_responsive(during, took_s, window)


def test_an_admin_reset_sent_during_a_password_change_waits_and_then_applies(
    server: _Server,
) -> None:
    """
    A reset and a change of one account keep the order they had on the event loop.

    The admin's reset is sent while the user's own change is still writing. It
    must wait for the change, then reset the password: the reset's password must
    be the one that signs in afterwards, and the changed one must not.
    """
    token = _add_user(server, "dave", "dave-old-pw-1")
    responses: dict[str, tuple[httpx.Response, float]] = {}

    def send(key: str, path: str, body: dict[str, str] | None, bearer: str) -> None:
        resp = httpx.post(
            f"{server.base_url}{path}",
            json=body,
            headers=_bearer(bearer),
            trust_env=False,
            timeout=120.0,
        )
        responses[key] = (resp, time.time())

    change = threading.Thread(
        target=send,
        args=(
            "change",
            "/auth/users/me/password",
            {"old_password": "dave-old-pw-1", "new_password": "dave-new-pw-1"},
            token,
        ),
    )
    reset = threading.Thread(
        target=send, args=("reset", "/auth/users/dave/reset", None, server.admin_token)
    )
    seen = len(_hits(server.hits))
    _switch_fault_on(server.password_write_delay, _HELD_PASSWORD_WRITE_S)
    try:
        change.start()
        # Wait until the change's password write is held by the fault.
        poll_until(lambda: len(_hits(server.hits)) > seen, timeout_s=60, interval_s=0.05)
        change_held_at = _hits(server.hits)[seen][0]
        reset_sent_at = time.time()
        reset.start()
    finally:
        # Later writes needn't be slow; the change's is already held.
        server.password_write_delay.unlink(missing_ok=True)
    change.join(timeout=120)
    reset.join(timeout=120)

    # Positive evidence: the reset was sent while the change's write was held,
    # and the change answered only after that.
    changed, change_done_at = responses["change"]
    reset_resp, _ = responses["reset"]
    assert change_held_at <= reset_sent_at < change_done_at, (
        change_held_at,
        reset_sent_at,
        change_done_at,
    )
    assert changed.status_code == 204, changed.text
    print(
        json.dumps({"reset_status": reset_resp.status_code, "reset_body": reset_resp.text[:200]})
    )
    assert reset_resp.status_code == 200, (
        "the admin's reset, sent while the user's password change was writing, did not wait "
        f"for the change and apply after it: HTTP {reset_resp.status_code} {reset_resp.text}"
    )
    reset_password = reset_resp.json()["new_password"]
    assert _login(server.base_url, "dave", reset_password).status_code == 200
    assert _login(server.base_url, "dave", "dave-new-pw-1").status_code == 401
