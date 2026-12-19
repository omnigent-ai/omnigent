"""E2E: a runner outage does not flood the server's thread pool with per-session reads.

When a runner drops, every session the server relays through it checks its stored
runner binding at the loss, waits out the same disconnect grace, and checks it again
as the grace expires. If each check is its own ``asyncio.to_thread`` store read, a
runner with N sessions puts N jobs on the default executor in one burst, twice, and
every unrelated request that needs a thread (such as the sidebar's
``GET /health?session_id=...`` online-dot check) queues behind them. With 1-2k
sessions that is a 1-5 s wait.

The server and runner are real, and so are each session's bind, relay and runner
stream. No session ever runs a turn, so the runner is started without spawning a
harness process per session: its bootstrap returns an unused client from the
process manager. A harness process per bound session would exhaust a CI machine
long before 300 sessions, and the server-side path under test never reaches one.
A thin wrapper around ``asyncio.to_thread``, installed before the server starts,
logs when each job was submitted and when a worker started it. The test binds 300
sessions to one runner and waits until all their relays are connected. Then it kills
the runner, waits out the real disconnect grace and checks:

* every session logs exactly one outcome warning, ``idle_no_failure`` (unchanged);
* the outage never puts more than 30 runner-liveness read jobs on the executor
  within 100 ms: the sessions' binding checks share their reads instead of taking a
  thread each. A liveness read job is one whose function is the per-session
  ``get_runner_liveness`` or a shared batch of them.

Printed, not asserted, because they depend on the machine or on other per-session
reads in the same outage:
* the largest burst of all executor jobs and its functions (an idle session whose
  status isn't cached still reads its conversation at grace expiry, one job each);
* the jobs' queue delay;
* the latency of ``GET /health?session_id=...`` during the outage.

Run:
    uv run --no-sync pytest tests/e2e/test_runner_outage_executor_herd_e2e.py -v -s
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
    # 300 binds, then the real 90 s disconnect grace.
    pytest.mark.timeout(600),
]

_REPO = Path(__file__).resolve().parents[2]
_SESSIONS = 300
# Most executor jobs the outage may submit within _BURST_WINDOW_S: a tenth of the sessions.
_MAX_BURST = _SESSIONS // 10
_BURST_WINDOW_S = 0.1
# Executor functions that read runner liveness for the relays: the per-session store
# read, or a batch of them. The /health route's _bulk_session_liveness is not one.
_LIVENESS_READ = re.compile(r"get_runner_liveness|_read_liveness_batch")
_READY = re.compile(r"Relay: runner stream ready for session=([0-9a-f]{32})")
_OUTCOME = re.compile(r"Relay: runner transport lost for session=([0-9a-f]{32}) \(([a-z_]+)\)")

# Starts the real server CLI after wrapping asyncio.to_thread to log, per job, the wall
# time it was submitted, the wall time a worker started it and the function's name.
_EXECUTOR_PROBE_BOOTSTRAP = r"""
import asyncio, asyncio.threads, json, os, threading, time

_log_path = os.environ["EXECUTOR_PROBE_LOG"]
_pending = []
_lock = threading.Lock()
_to_thread = asyncio.to_thread


async def _timed_to_thread(func, /, *args, **kwargs):
    submitted = time.time()
    name = getattr(func, "__qualname__", type(func).__name__)

    def run():
        started = time.time()
        with _lock:
            _pending.append((submitted, started, name))
        return func(*args, **kwargs)

    return await _to_thread(run)


def _flush():
    with open(_log_path, "a", encoding="utf-8") as out:
        while True:
            time.sleep(0.25)
            with _lock:
                batch = _pending[:]
                del _pending[:]
            for submitted, started, name in batch:
                out.write(json.dumps([submitted, started, name]) + "\n")
            out.flush()


asyncio.to_thread = _timed_to_thread
asyncio.threads.to_thread = _timed_to_thread
threading.Thread(target=_flush, name="executor-probe-flush", daemon=True).start()

from omnigent.cli import main

main()
"""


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
    """The server's own rolling process log, in name order (not the CLI's copies of it)."""
    logs = sorted((stack.server_home / ".omnigent" / "logs" / "server").glob("*.log"))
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


def _executor_jobs(path: Path, start: float, end: float) -> list[tuple[float, float, str]]:
    """Executor jobs submitted between wall times *start* and *end*."""
    jobs = []
    for line in path.read_text().splitlines():
        try:
            submitted, started, name = json.loads(line)
        except ValueError:
            continue  # a line the flush thread is still writing
        if start <= submitted <= end:
            jobs.append((submitted, started, name))
    return jobs


def _largest_burst(
    jobs: list[tuple[float, float, str]], window_s: float
) -> list[tuple[float, float, str]]:
    """The most jobs submitted within any *window_s* seconds, in submission order."""
    ordered = sorted(jobs)
    best: list[tuple[float, float, str]] = []
    first = 0
    for last, (submitted, _started, _name) in enumerate(ordered):
        while submitted - ordered[first][0] >= window_s:
            first += 1
        if last - first + 1 > len(best):
            best = ordered[first : last + 1]
    return best


def test_a_runner_outage_does_not_queue_the_thread_pool_behind_per_session_reads(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    executor_log = tmp_path / "executor-jobs.jsonl"
    executor_log.touch()
    runner_tmp = tempfile.mkdtemp(prefix="outage-herd-", dir="/tmp")
    try:
        with server_runner(
            tmp_path / "stack",
            server_cwd=_REPO,
            server_bootstrap=_EXECUTOR_PROBE_BOOTSTRAP,
            server_env={"EXECUTOR_PROBE_LOG": str(executor_log)},
        ) as stack:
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
                # An unrelated session the sidebar keeps checking during the outage.
                bystander = client.post("/v1/sessions", json={"agent_id": agent_id})
                bystander.raise_for_status()
                bystander_id = str(bystander.json()["id"])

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
            _wait_for(stack, _READY, session_ids, timeout_s=240.0)

            with (
                rest_probe(
                    stack.base_url, "/health", params={"session_id": bystander_id}
                ) as health_call,
                ResponsivenessProbe(health_call, interval_s=0.05, name="health") as health,
            ):
                health.wait_for_samples(5)
                assert stack.runner is not None
                outage_start = time.time()
                stack.runner.kill()
                stack.runner.wait(timeout=30)
                lost_at = ResponsivenessProbe.mark()
                _wait_for(stack, _OUTCOME, session_ids, timeout_s=90.0 + 180.0)
                outage_end = time.time()
                window = health.window(
                    lost_at, ResponsivenessProbe.mark(), label="GET /health?session_id"
                )
            # Let the probe's flush thread write the last jobs, and any late duplicate log.
            time.sleep(2.0)
            jobs = _executor_jobs(executor_log, outage_start, outage_end)
            log = _server_log(stack)
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    outcomes = [match.groups() for match in _OUTCOME.finditer(log)]
    per_session = dict.fromkeys(session_ids, 0)
    for session_id, _decision in outcomes:
        if session_id in per_session:
            per_session[session_id] += 1
    delays = sorted(started - submitted for submitted, started, _name in jobs)
    burst = _largest_burst(jobs, _BURST_WINDOW_S)
    burst_functions: dict[str, int] = {}
    for _submitted, _started, name in burst:
        burst_functions[name] = burst_functions.get(name, 0) + 1
    liveness_jobs = [job for job in jobs if _LIVENESS_READ.search(job[2])]
    liveness_burst = _largest_burst(liveness_jobs, _BURST_WINDOW_S)
    print(
        json.dumps(
            {
                "label": "runner outage executor herd",
                "scenario": f"runner outage with {_SESSIONS} relayed sessions",
                "decisions": sorted({decision for _, decision in outcomes}),
                "executor_jobs": len(jobs),
                "liveness_read_jobs": len(liveness_jobs),
                "largest_liveness_burst_jobs": len(liveness_burst),
                "largest_burst_jobs": len(burst),
                "largest_burst_functions": burst_functions,
                "executor_queue_delay_max_s": round(delays[-1], 3) if delays else None,
                "executor_queue_delay_p99_s": (
                    round(delays[int(0.99 * (len(delays) - 1))], 3) if delays else None
                ),
                "health_session": window.as_dict(),
            }
        )
    )
    # Positive evidence: every relayed session reported the outage, once, unchanged.
    assert all(count == 1 for count in per_session.values()), {
        session_id: count for session_id, count in per_session.items() if count != 1
    }
    assert {decision for _, decision in outcomes} == {"idle_no_failure"}
    assert liveness_jobs, "the executor probe recorded no runner-liveness reads in the outage"
    assert len(liveness_burst) <= _MAX_BURST, (
        f"one runner outage with {_SESSIONS} relayed sessions put {len(liveness_burst)} "
        f"runner-liveness read jobs on the server's thread pool within "
        f"{_BURST_WINDOW_S * 1000:.0f} ms (at most {_MAX_BURST} allowed): one per session "
        f"instead of shared reads"
    )
