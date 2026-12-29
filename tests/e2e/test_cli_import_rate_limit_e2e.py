"""E2E: ``omnigent import`` waits out a rate limit, reports one it can't, and stops on Ctrl-C.

A real server runs behind an in-test proxy that rate-limits ``POST /v1/imports``; the real CLI
imports synthetic Claude Code transcripts from an isolated HOME.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server, isolated_process_env
from tests.e2e.test_cli_server_rejection_e2e import (
    _LONG_HINT_S,
    _RATE_LIMITED_EXIT_CODE,
    _SHORT_HINT_S,
    _crash_failures,
    _rate_limit,
    _RejectingProxy,
    _run_cli,
)

_IMPORTS_ROUTE = r"/v1/imports"
_BATCH_SIZE = 12
# A per-user bucket the batch's 8 workers outrun at once.
_BUCKET_RATE_PER_S = 2.0
_BUCKET_BURST = 3
# How long after Ctrl-C the CLI may take to exit, and to stop sending.
_INTERRUPT_EXIT_S = 10.0
_INTERRUPT_GRACE_S = 1.0


def _seed_claude_chats(home: Path, count: int) -> list[str]:
    """Write *count* Claude Code transcripts under *home*, newest last; return their ids."""
    project = home / ".claude" / "projects" / "-repo"
    project.mkdir(parents=True, exist_ok=True)
    start = time.time() - 600
    session_ids = []
    for index in range(count):
        session_id = str(uuid.uuid4())
        rows = [
            {
                "type": "user",
                "uuid": f"u-{index}",
                "cwd": "/repo",
                "message": {"role": "user", "content": f"chat {index}: inspect TODO.md"},
            },
            {
                "type": "assistant",
                "uuid": f"a-{index}",
                "parentUuid": f"u-{index}",
                "cwd": "/repo",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": f"reply {index}"}],
                },
            },
        ]
        path = project / f"{session_id}.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(path, (start + index, start + index))
        session_ids.append(session_id)
    return session_ids


class _BucketProxy(_RejectingProxy):
    """The proxy, rate-limiting imports with a token bucket and recording each chat's sends.

    A send that finds a token is forwarded; one that doesn't gets the server's 429 with
    ``Retry-After: 1``. ``sends`` maps each chat's ``external_session_id`` to its sends'
    monotonic times and whether each was forwarded. A rate and burst of 0 never lift.
    """

    def __init__(
        self, backend_url: str, rate_per_s: float = _BUCKET_RATE_PER_S, burst: int = _BUCKET_BURST
    ) -> None:
        super().__init__(backend_url, _rate_limit("POST", _IMPORTS_ROUTE, _SHORT_HINT_S, 0))
        self._rate_per_s = rate_per_s
        self._burst = burst
        self._tokens = float(burst)
        self._refilled = time.monotonic()
        self.sends: dict[str, list[tuple[float, bool]]] = defaultdict(list)

    def send_times(self) -> dict[str, list[float]]:
        """Each chat's send times so far, copied under the lock."""
        with self._lock:
            return {chat: [t for t, _ in sends] for chat, sends in self.sends.items()}

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("content-length") or 0)
        body = handler.rfile.read(length) if length else b""
        path = handler.path.split("?", 1)[0]
        if handler.command == "POST" and re.fullmatch(_IMPORTS_ROUTE, path):
            chat = json.loads(body).get("external_session_id", "")
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._refilled
                self._tokens = min(self._burst, self._tokens + elapsed * self._rate_per_s)
                self._refilled = now
                allowed = self._tokens >= 1
                if allowed:
                    self._tokens -= 1
                self.sends[chat].append((now, allowed))
            if not allowed:
                rejection = self._rejection
                payload = json.dumps(rejection.body).encode()
                self._respond(handler, rejection.status, rejection.headers, payload)
                return
        self._forward(handler, body)


def _server_session_count(base_url: str) -> int:
    """How many sessions the server holds, read directly, not through the proxy."""
    response = httpx.get(
        f"{base_url}/v1/sessions",
        params={"limit": 200, "visibility": "all"},
        timeout=30.0,
        trust_env=False,
    )
    response.raise_for_status()
    return len(response.json()["data"])


def _import(home: Path, server_url: str, *selector: str) -> subprocess.CompletedProcess[str]:
    """Run ``omnigent import --harness claude --no-host <selector>`` against *server_url*."""
    args = ["import", "--harness", "claude", "--no-host", *selector, "--server", server_url]
    return _run_cli(home, *args)


@pytest.mark.timeout(300)
def test_a_batch_import_under_a_per_user_limit_imports_every_chat_once(tmp_path: Path) -> None:
    """``--last 12`` under a 2/s, burst-3 bucket: each chat waits out its 429s, then imports.

    Each chat reaches the server exactly once, every re-send of a chat comes at least
    ``Retry-After`` after its 429, and the command succeeds with nothing failed.
    """
    home = tmp_path / "cli-home"
    chats = _seed_claude_chats(home, _BATCH_SIZE)
    with isolated_local_server(tmp_path / "server") as base_url:
        proxy = _BucketProxy(base_url)
        try:
            result = _import(home, proxy.url, "--last", str(_BATCH_SIZE))
        finally:
            proxy.close()
        stored = _server_session_count(base_url)

    output = result.stdout + result.stderr
    rejected = sum(not allowed for sends in proxy.sends.values() for _, allowed in sends)
    # Positive evidence: the batch's imports went through the proxy and hit the limit.
    assert set(proxy.sends) == set(chats), f"imports sent for {sorted(proxy.sends)}:\n{output}"
    assert rejected, f"the bucket never rate-limited the batch; output:\n{output}"

    failures = _crash_failures(home, output)
    if result.returncode != 0:
        failures.append(f"exit code {result.returncode}, expected 0 once each chat got through")
    if f"Imported: {_BATCH_SIZE}" not in result.stdout or "Failed: 0" not in result.stdout:
        failures.append(f"not every chat was imported ({rejected} send(s) were rate limited)")
    for chat, sends in sorted(proxy.sends.items()):
        forwarded = sum(allowed for _, allowed in sends)
        if forwarded != 1:
            failures.append(f"chat {chat} reached the server {forwarded} time(s), not once")
        gaps = [later - earlier for (earlier, _), (later, _) in itertools.pairwise(sends)]
        if gaps and min(gaps) < 0.9 * _SHORT_HINT_S:
            failures.append(f"chat {chat} was re-sent {min(gaps):.2f}s after a 429")
    if stored != _BATCH_SIZE:
        failures.append(f"the server holds {stored} sessions, expected {_BATCH_SIZE}")
    assert not failures, (
        "\n".join(failures) + f"\nexit code {result.returncode}; output:\n{output}"
    )


@pytest.mark.timeout(180)
@pytest.mark.parametrize("selector", ["session", "last"])
def test_a_limit_past_the_retry_budget_is_reported_at_once(tmp_path: Path, selector: str) -> None:
    """``Retry-After`` past the CLI's 60 s budget: one send per chat, then the rate-limit exit.

    A single import and a batch both end at once with the rate-limit message and exit
    code, with no retry announcement, nothing imported, and no crash report or
    ``omnigent stop`` advice.
    """
    home = tmp_path / "cli-home"
    chats = _seed_claude_chats(home, 1 if selector == "session" else 4)
    args = ["--session", chats[0]] if selector == "session" else ["--last", str(len(chats))]
    with isolated_local_server(tmp_path / "server") as base_url:
        proxy = _RejectingProxy(base_url, _rate_limit("POST", _IMPORTS_ROUTE, _LONG_HINT_S, None))
        try:
            result = _import(home, proxy.url, *args)
        finally:
            proxy.close()
        stored = _server_session_count(base_url)

    output = result.stdout + result.stderr
    # Positive evidence: the import reached the proxy and hit the limit.
    assert proxy.rejected, f"the CLI never sent POST {_IMPORTS_ROUTE}; output:\n{output}"

    failures = _crash_failures(home, output)
    if result.returncode != _RATE_LIMITED_EXIT_CODE:
        failures.append(
            f"exit code {result.returncode}, expected {_RATE_LIMITED_EXIT_CODE} (rate limited)"
        )
    if (len(proxy.rejected), len(proxy.forwarded)) != (len(chats), 0):
        failures.append(
            f"{len(proxy.rejected)} send(s) rejected and {len(proxy.forwarded)} forwarded; "
            f"expected one rejected send per chat ({len(chats)}) and none forwarded"
        )
    if "rate limit" not in output.lower() or f"{_LONG_HINT_S} s" not in output:
        failures.append(f"no 'rate limited, retry in {_LONG_HINT_S} s' message")
    if "retrying in" in output:
        failures.append("announced a retry it can't fit in the budget")
    if stored != 0:
        failures.append(f"the server holds {stored} sessions, expected none")
    assert not failures, (
        "\n".join(failures) + f"\nexit code {result.returncode}; output:\n{output}"
    )


@pytest.mark.timeout(180)
def test_a_single_import_waits_out_a_short_limit(tmp_path: Path) -> None:
    """``--session`` with two 429s (``Retry-After: 1``): waited out, announced, imported once."""
    home = tmp_path / "cli-home"
    [chat] = _seed_claude_chats(home, 1)
    with isolated_local_server(tmp_path / "server") as base_url:
        proxy = _RejectingProxy(base_url, _rate_limit("POST", _IMPORTS_ROUTE, _SHORT_HINT_S, 2))
        try:
            result = _import(home, proxy.url, "--session", chat)
        finally:
            proxy.close()
        stored = _server_session_count(base_url)

    output = result.stdout + result.stderr
    # Positive evidence: the import reached the proxy and hit the limit.
    assert proxy.rejected, f"the CLI never sent POST {_IMPORTS_ROUTE}; output:\n{output}"

    failures = _crash_failures(home, output)
    if result.returncode != 0:
        failures.append(f"exit code {result.returncode}, expected 0 once the limit lifted")
    if (len(proxy.rejected), len(proxy.forwarded)) != (2, 1):
        failures.append(
            f"the import was sent {len(proxy.rejected)} time(s) into the limit and "
            f"{len(proxy.forwarded)} after it; expected 2 and 1"
        )
    retrying = [line for line in result.stderr.splitlines() if "retrying in" in line]
    if len(retrying) != 2:
        failures.append(f"expected 2 'rate limited, retrying in N s' lines, got {retrying}")
    if stored != 1:
        failures.append(f"the server holds {stored} sessions, expected 1")
    assert not failures, (
        "\n".join(failures) + f"\nexit code {result.returncode}; output:\n{output}"
    )


@pytest.mark.timeout(240)
def test_ctrl_c_stops_a_batch_that_is_waiting_out_a_limit(tmp_path: Path) -> None:
    """Ctrl-C while ``--last 24`` waits out a limit that never lifts: a prompt exit, no new sends.

    The batch must first be waiting out the limit: a chat is re-sent after its 429 while
    the CLI runs. After SIGINT the CLI must exit within ``_INTERRUPT_EXIT_S``, start no
    queued import and send nothing more, with no crash report or ``omnigent stop`` advice.
    """
    home = tmp_path / "cli-home"
    _seed_claude_chats(home, 24)
    args = ["import", "--harness", "claude", "--no-host", "--last", "24"]
    with isolated_local_server(tmp_path / "server") as base_url:
        proxy = _BucketProxy(base_url, rate_per_s=0.0, burst=0)
        proc = subprocess.Popen(
            [sys.executable, "-c", "from omnigent.cli import main\n\nmain()\n", *args,
             "--server", proxy.url],
            env=isolated_process_env(home, {"TERM": "dumb", "COLUMNS": "200"}, None),
            cwd=home, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
            # A terminal's Ctrl-C reaches the CLI even when this test runs with SIGINT ignored.
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )  # fmt: skip
        try:
            deadline = time.monotonic() + 60
            resent = False
            while time.monotonic() < deadline and proc.poll() is None and not resent:
                resent = any(len(times) >= 2 for times in proxy.send_times().values())
                time.sleep(0.1)
            # A chat was re-sent after its 429, so the batch is waiting out the limit.
            waiting = resent and proc.poll() is None
            sigint_at = time.monotonic()
            if waiting:
                proc.send_signal(signal.SIGINT)
            try:
                stdout, stderr = proc.communicate(timeout=_INTERRUPT_EXIT_S)
                exited_after_s: float | None = time.monotonic() - sigint_at
            except subprocess.TimeoutExpired:
                exited_after_s = None
                proc.kill()
                stdout, stderr = proc.communicate()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            proxy.close()

    output = stdout + stderr
    times = proxy.send_times()
    # Positive evidence: the batch was waiting out the limit when it was interrupted.
    assert waiting, (
        f"no chat was re-sent after its 429 before the CLI exited ({proc.returncode}), so it "
        f"never waited out the limit; {sum(map(len, times.values()))} send(s); output:\n{output}"
    )

    failures = _crash_failures(home, output)
    if exited_after_s is None:
        failures.append(f"still running {_INTERRUPT_EXIT_S:g}s after Ctrl-C")
    late = [
        t - sigint_at
        for sends in times.values()
        for t in sends
        if t > sigint_at + _INTERRUPT_GRACE_S
    ]
    if late:
        failures.append(f"{len(late)} send(s) after Ctrl-C, the last {max(late):.1f}s after it")
    assert not failures, "\n".join(failures) + f"\nexit code {proc.returncode}; output:\n{output}"
