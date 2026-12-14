"""E2E: a runner outage logs its traceback once, and every relayed session still reports it.

When a runner drops, every session the server relays through it loses its stream at
once, waits out the same disconnect grace, and then logs its outcome as a warning. Each
of those warnings carried the transport error's traceback, and formatting a traceback is
work on the event loop: with about 1.8k sessions on one runner the burst blocked the
loop for several seconds. Only the first session to report an outage of its runner
needs the traceback; the rest name the same error.

The server, runner and model client are real; the model endpoint is the e2e mock. The
runner's bootstrap hands every session one unused harness client instead of spawning a
harness process per session at bind (100 of them would exhaust a CI runner's memory);
binding, the relay and its stream stay real, and no turn runs. The test binds 100
sessions to one runner and waits until all 100 relays are connected.
Then it kills the runner, waits out the real disconnect grace and reads the server's
own log:

* every session logs exactly one outcome warning;
* at most 2 tracebacks of the transport error appear in the log (one per outage).

The slowest ``/health`` call during the burst is printed, not asserted.

Run:
    uv run --no-sync pytest tests/e2e/test_runner_outage_logs_one_traceback_e2e.py -v -s
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.loop_responsiveness import ResponsivenessProbe, rest_probe
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import set_fallback_mock_llm

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_server_version("0.26.0"),
    # 100 binds, then the real 90 s disconnect grace.
    pytest.mark.timeout(420),
]

_REPO = Path(__file__).resolve().parents[2]
_SESSIONS = 100
# One traceback per runner outage; the slack allows one more report of it.
_MAX_TRACEBACKS = 2
_READY = re.compile(r"Relay: runner stream ready for session=([0-9a-f]{32})")
# The outcome warning, e.g. "... for session=<id> (idle_no_failure)". The INFO line logged
# at the loss itself reads "(intentional=False, grace=90.0s)" and does not match.
_OUTCOME = re.compile(r"Relay: runner transport lost for session=([0-9a-f]{32}) \(([a-z_]+)\)")
_TRACEBACK = "_RelayTransportLost: runner stream transport lost"

# Starts the real runner after making HarnessProcessManager.get_client hand every session
# one shared, never-used client instead of spawning that session's harness process.
_NO_HARNESS_RUNNER_BOOTSTRAP = r"""
import runpy, sys

import httpx

from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

_unused_client = None


async def _no_harness(self, conversation_id, harness, env=None):
    global _unused_client
    if _unused_client is None:
        _unused_client = httpx.AsyncClient(base_url="http://harness-not-started.invalid")
    return _unused_client


HarnessProcessManager.get_client = _no_harness
sys.argv = ["omnigent.runner._entry"]
runpy.run_module("omnigent.runner._entry", run_name="__main__", alter_sys=True)
"""


def _server_log(stack: ServerRunner) -> str:
    """The server's own rolling process logs, in name order."""
    logs = sorted((stack.server_home / ".omnigent" / "logs").rglob("*.log"))
    return "".join(path.read_text(errors="replace") for path in logs)


def _wait_for(
    stack: ServerRunner, pattern: re.Pattern[str], ids: set[str], timeout_s: float
) -> str:
    """Wait until *pattern* has matched every session in *ids*; return the log read last."""
    deadline = time.monotonic() + timeout_s
    while True:
        log = _server_log(stack)
        seen = {match.group(1) for match in pattern.finditer(log)}
        if ids <= seen:
            return log
        if time.monotonic() > deadline:
            raise AssertionError(
                f"{len(ids - seen)} of {len(ids)} sessions never logged {pattern.pattern!r}"
            )
        time.sleep(1.0)


def test_a_runner_outage_logs_one_traceback_for_all_its_relayed_sessions(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    runner_tmp = tempfile.mkdtemp(prefix="outage-tb-", dir="/tmp")
    try:
        with server_runner(tmp_path / "stack", server_cwd=_REPO) as stack:
            stack.start_runner(
                cwd=_REPO, bootstrap=_NO_HARNESS_RUNNER_BOOTSTRAP, env={"TMPDIR": runner_tmp}
            )
            spec = {
                "name": f"outage-{uuid.uuid4().hex[:8]}",
                "prompt": "Answer the user.",
                "executor": {
                    "harness": "openai-agents",
                    "model": "gpt-4o",
                    "auth": {
                        "type": "api_key",
                        "api_key": "mock-key",
                        "base_url": f"{mock_url}/v1",
                    },
                },
                "skills_filter": "none",
            }
            with httpx.Client(base_url=stack.base_url, timeout=120.0, trust_env=False) as client:
                created = post_session_bundle(
                    client.post,
                    "/v1/sessions",
                    bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                )
                created.raise_for_status()
                first = created.json()["session_id"]
                agent_id = client.get(f"/v1/sessions/{first}").json()["agent_id"]

                def bound_session(index: int) -> str:
                    with httpx.Client(
                        base_url=stack.base_url, timeout=120.0, trust_env=False
                    ) as own:
                        if index == 0:
                            session_id = first
                        else:
                            response = own.post("/v1/sessions", json={"agent_id": agent_id})
                            response.raise_for_status()
                            session_id = str(response.json()["id"])
                        # Binding starts the session's relay and waits for its stream.
                        bind_session_runner(own.patch, "", session_id, stack.runner_id)
                        return session_id

                with ThreadPoolExecutor(8) as pool:
                    session_ids = set(pool.map(bound_session, range(_SESSIONS)))
            assert len(session_ids) == _SESSIONS
            _wait_for(stack, _READY, session_ids, timeout_s=120.0)
            tracebacks_before = _server_log(stack).count(_TRACEBACK)

            with (
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(health_call, name="health") as health,
            ):
                health.wait_for_samples(5)
                assert stack.runner is not None
                stack.runner.kill()
                stack.runner.wait(timeout=30)
                lost_at = ResponsivenessProbe.mark()
                log = _wait_for(stack, _OUTCOME, session_ids, timeout_s=90.0 + 120.0)
                window = health.window(lost_at, ResponsivenessProbe.mark(), label="GET /health")
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    outcomes = [match.groups() for match in _OUTCOME.finditer(log)]
    per_session = dict.fromkeys(session_ids, 0)
    for session_id, _decision in outcomes:
        if session_id in per_session:
            per_session[session_id] += 1
    tracebacks = log.count(_TRACEBACK) - tracebacks_before
    print(
        json.dumps(
            {
                "scenario": f"runner outage with {_SESSIONS} relayed sessions",
                "outcome_warnings": len(outcomes),
                "decisions": sorted({decision for _, decision in outcomes}),
                "transport_lost_tracebacks": tracebacks,
                "health": window.as_dict(),
            }
        )
    )
    # Positive evidence: every relayed session reported the outage, once.
    assert all(count == 1 for count in per_session.values()), {
        session_id: count for session_id, count in per_session.items() if count != 1
    }
    assert tracebacks <= _MAX_TRACEBACKS, (
        f"the server logged the runner outage's transport-error traceback {tracebacks} times "
        f"for {_SESSIONS} relayed sessions (expected at most {_MAX_TRACEBACKS}: one per outage)"
    )
