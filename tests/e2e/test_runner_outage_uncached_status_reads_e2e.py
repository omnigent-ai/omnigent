"""E2E: a runner outage does not read each uncached session's full conversation.

When a runner drops and its disconnect grace expires, two paths decide for each
session bound to it whether the loss interrupted a turn: the session's relay, and
the server's offline sweep of the runner's sessions. Both need the session's saved
status when this replica has not cached it, which is every session that has sat
idle since the server started. Reading it with one ``get_conversation`` executor
job per session put a burst of hundreds of jobs on the default executor as the
relays woke together, then the sweep's serial pass read every session again, while
unrelated requests that need a thread (such as the sidebar's
``GET /health?session_id=...`` online-dot check) queued behind them.

The server and runner are real, and so are each session's bind, relay and runner
stream. No session ever runs a turn, so the runner is started without spawning a
harness process per session: its bootstrap returns an unused client from the
process manager. A thin wrapper around ``asyncio.to_thread``, installed before the
server starts, logs each job's submit and start times, its function and the
coroutines awaiting it. The test binds 300 sessions to one runner and waits until
their relays are connected. It restarts the server, so that the runner's reconnect
re-adopts every session with no status cached, like a replica that started after
its sessions last changed state. Then it kills the runner, waits out the real
disconnect grace and the sweep, and checks:

* every session's relay logs one outcome, ``idle_no_failure``, and every
  disconnect decision is ``idle_no_failure`` (unchanged);
* the disconnect decisions' ``get_conversation`` jobs number at most 30 within
  any 100 ms from the relays, and at most 30 in total from the sweep: uncached
  sessions share their status reads instead of taking a thread each.

Printed, not asserted, because they depend on the machine: the per-path job counts
and largest 100 ms bursts, the jobs' queue delay, and the latency of
``GET /health?session_id=...`` during the outage.

Run:
    uv run --no-sync pytest tests/e2e/test_runner_outage_uncached_status_reads_e2e.py -v -s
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
    # 300 binds, then the real 90 s disconnect grace and the sweep.
    pytest.mark.timeout(600),
]

_REPO = Path(__file__).resolve().parents[2]
_SESSIONS = 300
# Most get_conversation jobs either path may submit: a tenth of the sessions, within
# any 100 ms for the relays (which wake together) and in total for the sweep (serial).
_MAX_JOBS = _SESSIONS // 10
_BURST_WINDOW_S = 0.1
_READY = re.compile(r"Relay: runner stream ready for session=([0-9a-f]{32})")
_OUTCOME = re.compile(r"Relay: runner transport lost for session=([0-9a-f]{32}) \(([a-z_]+)\)")
_DECISION = re.compile(r"Runner disconnect for session=([0-9a-f]{32}): ([a-z_]+) \(")

# Starts the real server CLI after wrapping asyncio.to_thread to log, per job, the wall
# time it was submitted, the wall time a worker started it, the function's name and
# the names of the coroutines awaiting the submitting one.
_EXECUTOR_PROBE_BOOTSTRAP = r"""
import asyncio, asyncio.threads, json, os, sys, threading, time

_log_path = os.environ["EXECUTOR_PROBE_LOG"]
_pending = []
_lock = threading.Lock()
_to_thread = asyncio.to_thread


def _callers():
    frame, names = sys._getframe(2), []
    while frame is not None and len(names) < 8:
        names.append(frame.f_code.co_name)
        frame = frame.f_back
    return names


async def _timed_to_thread(func, /, *args, **kwargs):
    submitted = time.time()
    name = getattr(func, "__qualname__", type(func).__name__)
    callers = _callers()

    def run():
        started = time.time()
        with _lock:
            _pending.append((submitted, started, name, callers))
        return func(*args, **kwargs)

    return await _to_thread(run)


def _flush():
    with open(_log_path, "a", encoding="utf-8") as out:
        while True:
            time.sleep(0.25)
            with _lock:
                batch = _pending[:]
                del _pending[:]
            for job in batch:
                out.write(json.dumps(job) + "\n")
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

_Job = tuple[float, float, str, list[str]]


def _server_log(stack: ServerRunner) -> str:
    """The server's own rolling process log, in name order (not the CLI's copies of it)."""
    logs = sorted((stack.server_home / ".omnigent" / "logs" / "server").glob("*.log"))
    return "".join(path.read_text(errors="replace") for path in logs)


def _wait_for(
    stack: ServerRunner, pattern: re.Pattern[str], ids: set[str], times: int, timeout_s: float
) -> str:
    """Wait until *pattern* has matched each session in *ids* *times* times; return the log."""
    deadline = time.monotonic() + timeout_s
    while True:
        log = _server_log(stack)
        counts = dict.fromkeys(ids, 0)
        for match in pattern.finditer(log):
            if match.group(1) in counts:
                counts[match.group(1)] += 1
        short = [sid for sid, count in counts.items() if count < times]
        if not short:
            return log
        if time.monotonic() > deadline:
            raise AssertionError(
                f"{len(short)} of {len(ids)} sessions logged {pattern.pattern!r} "
                f"fewer than {times} time(s)"
            )
        time.sleep(1.0)


def _executor_jobs(path: Path, start: float, end: float) -> list[_Job]:
    """Executor jobs submitted between wall times *start* and *end*."""
    jobs: list[_Job] = []
    for line in path.read_text().splitlines():
        try:
            submitted, started, name, callers = json.loads(line)
        except ValueError:
            continue  # a line the flush thread is still writing
        if start <= submitted <= end:
            jobs.append((submitted, started, name, callers))
    return jobs


def _largest_burst(jobs: list[_Job], window_s: float) -> int:
    """The most jobs submitted within any *window_s* seconds."""
    ordered = sorted(job[0] for job in jobs)
    best = first = 0
    for last, submitted in enumerate(ordered):
        while submitted - ordered[first] >= window_s:
            first += 1
        best = max(best, last - first + 1)
    return best


def test_a_runner_outage_does_not_read_each_uncached_sessions_conversation(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    executor_log = tmp_path / "executor-jobs.jsonl"
    executor_log.touch()
    runner_tmp = tempfile.mkdtemp(prefix="outage-status-", dir="/tmp")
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
            _wait_for(stack, _READY, session_ids, times=1, timeout_s=240.0)
            # A restarted server re-adopts the runner's sessions when it reconnects,
            # with no status cached for any of them, like a replica that started after
            # its sessions last changed state.
            stack.restart_server()
            _wait_for(stack, _READY, session_ids, times=2, timeout_s=240.0)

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
                _wait_for(stack, _OUTCOME, session_ids, times=1, timeout_s=90.0 + 180.0)
                # The relay's decision, then the sweep's.
                _wait_for(stack, _DECISION, session_ids, times=2, timeout_s=180.0)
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

    outcomes = [m.groups() for m in _OUTCOME.finditer(log) if m.group(1) in session_ids]
    per_session = dict.fromkeys(session_ids, 0)
    for session_id, _decision in outcomes:
        per_session[session_id] += 1
    decisions = {m.group(2) for m in _DECISION.finditer(log) if m.group(1) in session_ids}
    # The disconnect decision's own reads, not other per-session work in the outage.
    reads = [
        job
        for job in jobs
        if job[2].endswith("get_conversation") and "_runner_disconnect_requires_failure" in job[3]
    ]
    relay_reads = [job for job in reads if "_relay_runner_stream" in job[3]]
    sweep_reads = [job for job in reads if "_mark_runner_sessions_offline_once" in job[3]]
    delays = sorted(started - submitted for submitted, started, _name, _callers in jobs)
    print(
        json.dumps(
            {
                "label": "runner outage uncached status reads",
                "scenario": f"runner outage with {_SESSIONS} idle, uncached relayed sessions",
                "decisions": sorted(decisions),
                "executor_jobs": len(jobs),
                "relay_get_conversation_jobs": len(relay_reads),
                "relay_get_conversation_largest_100ms": _largest_burst(
                    relay_reads, _BURST_WINDOW_S
                ),
                "sweep_get_conversation_jobs": len(sweep_reads),
                "sweep_get_conversation_largest_100ms": _largest_burst(
                    sweep_reads, _BURST_WINDOW_S
                ),
                "largest_burst_all_jobs_100ms": _largest_burst(jobs, _BURST_WINDOW_S),
                "executor_queue_delay_max_s": round(delays[-1], 3) if delays else None,
                "executor_queue_delay_p99_s": (
                    round(delays[int(0.99 * (len(delays) - 1))], 3) if delays else None
                ),
                "health_session": window.as_dict(),
            }
        )
    )
    # Positive evidence: every relayed session reported the outage, once, unchanged,
    # and the probe saw the outage's executor work.
    assert all(count == 1 for count in per_session.values()), {
        session_id: count for session_id, count in per_session.items() if count != 1
    }
    assert {decision for _, decision in outcomes} == {"idle_no_failure"}
    assert decisions == {"idle_no_failure"}
    assert jobs, "the executor probe recorded no jobs in the outage"
    relay_burst = _largest_burst(relay_reads, _BURST_WINDOW_S)
    assert relay_burst <= _MAX_JOBS, (
        f"one runner outage with {_SESSIONS} idle, uncached sessions put {relay_burst} "
        f"get_conversation jobs from the relays on the server's thread pool within "
        f"{_BURST_WINDOW_S * 1000:.0f} ms (at most {_MAX_JOBS} allowed): one per session "
        f"instead of shared status reads"
    )
    assert len(sweep_reads) <= _MAX_JOBS, (
        f"the offline sweep of {_SESSIONS} idle, uncached sessions put {len(sweep_reads)} "
        f"get_conversation jobs on the server's thread pool (at most {_MAX_JOBS} allowed): "
        f"one per session instead of one shared status read"
    )
