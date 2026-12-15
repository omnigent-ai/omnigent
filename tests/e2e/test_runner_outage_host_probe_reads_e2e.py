"""E2E: a runner outage's relays share the host-offline probe's reads.

When a runner drops and its disconnect grace expires, every relay streaming from it
asks, in the same moment, whether the runner's disconnect task is holding its turn
because the runner's host went offline too. Each relay used to answer from its own
full conversation read, a host-recovery check, its own ancestor walk (a sub-agent
has no host of its own and routes through its parent) and its own host lookup: a
burst of several default-executor jobs per session, while unrelated requests that
need a thread (such as the sidebar's ``GET /health?session_id=...`` online-dot
check) queued behind them.

The server, host, runner, relays and runner streams are real. A thin wrapper around
``asyncio.to_thread``, installed before the server starts, logs each job's submit
and start times, its function and the coroutines awaiting it. Sessions never run a
turn, except one held root turn below, so runners hand every other session an
unused harness client instead of spawning a harness process per session.

Two outage shapes, each with one root session and 299 of its sub-agents on a
single runner:

* ``held``: a host launches the runner. The root runs a turn that the mock model
  holds open, the host and its runner are killed together, and the disconnect task
  holds the turn for the offline host. Every relay decides ``held_host_offline``.
* ``idle``: a runner started without a host is killed. Every relay decides
  ``idle_no_failure``.

Checked: every session's relay logs one outcome, the shape's decision (unchanged),
and the probe submits at most 30 executor jobs within any 100 ms and 60 in total,
instead of one or more per session. Printed, not asserted, because they depend on the machine: the
probe's job counts by function, the jobs' queue delay, and the latency of
``GET /health?session_id=...`` during the outage.

Run:
    uv run --no-sync pytest tests/e2e/test_runner_outage_host_probe_reads_e2e.py -v -s
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import re
import shutil
import tempfile
import textwrap
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TypeVar

import httpx
import psutil
import pytest
import yaml

from tests._helpers.compat import compat_runner_python
from tests._helpers.loop_responsiveness import ResponsivenessProbe, rest_probe
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import (
    bind_session_runner,
    bundle_files,
    post_session_bundle,
    send_user_text,
)
from tests.e2e.conftest import configure_mock_llm, set_fallback_mock_llm

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_server_version("0.26.0"),
    pytest.mark.skipif(
        compat_runner_python() is not None,
        reason="the runner shim reaches runners through PYTHONPATH, which a pinned runner ignores",
    ),
    # 300 sessions, then the real 90 s disconnect grace.
    pytest.mark.timeout(600),
]

_REPO = Path(__file__).resolve().parents[2]
_SESSIONS = 300
# Most executor jobs the probe may submit within any 100 ms: a tenth of the sessions.
_MAX_JOBS = _SESSIONS // 10
# Most the probe may submit over the whole outage: a fifth of the sessions.
_MAX_TOTAL_JOBS = _SESSIONS // 5
_BURST_WINDOW_S = 0.1
_READY = re.compile(r"Relay: runner stream ready for session=([0-9a-f]{32})")
_OUTCOME = re.compile(r"Relay: runner transport lost for session=([0-9a-f]{32}) \(([a-z_]+)\)")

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

# Test environment only, loaded by runners through PYTHONPATH: the first session a
# runner sets up gets its real harness (the held shape's root runs a turn), and every
# later session one shared, never-used client instead of its own harness process.
_ONE_HARNESS_SITECUSTOMIZE = textwrap.dedent(
    """
    import importlib.abc
    import importlib.util
    import sys

    _TARGET = "omnigent.runtime.harnesses.process_manager"


    def _patch(module):
        manager = module.HarnessProcessManager
        real = manager.get_client
        first = []
        unused = []

        async def get_client(self, conversation_id, *args, **kwargs):
            if not first:
                first.append(conversation_id)
            if conversation_id == first[0]:
                return await real(self, conversation_id, *args, **kwargs)
            if not unused:
                import httpx

                unused.append(httpx.AsyncClient(base_url="http://harness-not-started.invalid"))
            return unused[0]

        manager.get_client = get_client


    class _PatchOnImport(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path, target=None):
            if name != _TARGET:
                return None
            sys.meta_path.remove(self)
            spec = importlib.util.find_spec(name)
            if spec is None or spec.loader is None:
                return spec
            exec_module = spec.loader.exec_module

            def patched(module):
                exec_module(module)
                _patch(module)

            spec.loader.exec_module = patched
            return spec


    sys.meta_path.insert(0, _PatchOnImport())
    """
)

_Job = tuple[float, float, str, list[str]]
T = TypeVar("T")


def _server_log(stack: ServerRunner) -> str:
    """The server's own rolling process log, in name order (not the CLI's copies of it)."""
    logs = sorted((stack.server_home / ".omnigent" / "logs" / "server").glob("*.log"))
    return "".join(path.read_text(errors="replace") for path in logs)


def _wait_for(
    stack: ServerRunner, pattern: re.Pattern[str], ids: set[str], timeout_s: float
) -> str:
    """Wait until *pattern* has matched every session in *ids*; return the log."""
    deadline = time.monotonic() + timeout_s
    while True:
        log = _server_log(stack)
        seen = {match.group(1) for match in pattern.finditer(log)}
        short = ids - seen
        if not short:
            return log
        if time.monotonic() > deadline:
            raise AssertionError(
                f"{len(short)} of {len(ids)} sessions never logged {pattern.pattern!r}"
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


def _poll_value(read: Callable[[], T | None], timeout_s: float) -> T:
    """Poll *read* until it returns a value; return that value."""
    found: list[T] = []

    def ready() -> bool:
        value = read()
        if value is not None:
            found.append(value)
        return value is not None

    poll_until(ready, timeout_s=timeout_s)
    return found[-1]


def _kill_tree(process: psutil.Process) -> None:
    """SIGKILL *process* and every descendant at once, as a crash or power loss would."""
    try:
        tree = [process, *process.children(recursive=True)]
    except psutil.NoSuchProcess:
        return
    for member in tree:
        with contextlib.suppress(psutil.NoSuchProcess):
            member.kill()
    psutil.wait_procs(tree, timeout=30)


@pytest.mark.parametrize("shape", ["held", "idle"])
def test_a_runner_outage_shares_the_host_offline_probe_reads(
    tmp_path: Path, isolated_mock_llm_server_url: str, shape: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    executor_log = tmp_path / "executor-jobs.jsonl"
    executor_log.touch()
    stub = tmp_path / "one-harness-runner"
    stub.mkdir()
    (stub / "sitecustomize.py").write_text(_ONE_HARNESS_SITECUSTOMIZE)
    shim_env = {"PYTHONPATH": os.pathsep.join([str(stub), str(_REPO)])}
    runner_tmp = tempfile.mkdtemp(prefix="outage-probe-", dir="/tmp")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    held_turn = f"HOLD_{uuid.uuid4().hex[:8]}"
    try:
        with server_runner(
            tmp_path / "stack",
            server_cwd=_REPO,
            server_bootstrap=_EXECUTOR_PROBE_BOOTSTRAP,
            server_env={"EXECUTOR_PROBE_LOG": str(executor_log)},
        ) as stack:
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
            bundle = bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()})
            with httpx.Client(base_url=stack.base_url, timeout=120.0, trust_env=False) as client:
                if shape == "held":
                    stack.start_host(env={**shim_env, "TMPDIR": runner_tmp}, cwd=_REPO)
                    host_id = _poll_value(
                        lambda: next(
                            (
                                host["host_id"]
                                for host in client.get("/v1/hosts").json().get("hosts", [])
                                if host.get("status") == "online"
                            ),
                            None,
                        ),
                        timeout_s=90,
                    )
                    created = post_session_bundle(
                        client.post,
                        "/v1/sessions",
                        bundle,
                        metadata={"host_id": host_id, "workspace": str(workspace)},
                    )
                    created.raise_for_status()
                    root = created.json()["session_id"]

                    def root_runner() -> str | None:
                        runner_id = client.get(f"/v1/sessions/{root}").json().get("runner_id")
                        if not runner_id:
                            return None
                        status = client.get(f"/v1/runners/{runner_id}/status")
                        online = status.status_code == 200 and status.json().get("online")
                        return runner_id if online else None

                    runner_id = _poll_value(root_runner, timeout_s=180)
                    # The root's turn stays open, so the outage holds it for its host.
                    configure_mock_llm(
                        mock_url, [{"text": "Never sent.", "block": True}], match=held_turn
                    )
                    send_user_text(client, session_id=root, text=held_turn)
                    poll_until(
                        lambda: (
                            client.get(f"/v1/sessions/{root}").json().get("status") == "running"
                        ),
                        timeout_s=120,
                    )
                    assert stack.host is not None
                    outage_process = psutil.Process(stack.host.pid)
                else:
                    stack.start_runner(cwd=_REPO, env={**shim_env, "TMPDIR": runner_tmp})
                    runner_id = stack.runner_id
                    created = post_session_bundle(client.post, "/v1/sessions", bundle)
                    created.raise_for_status()
                    root = created.json()["session_id"]
                    bind_session_runner(client.patch, "", root, runner_id)
                    assert stack.runner is not None
                    outage_process = psutil.Process(stack.runner.pid)

                def sub_agent(_index: int) -> str:
                    with httpx.Client(
                        base_url=stack.base_url, timeout=120.0, trust_env=False
                    ) as own:
                        response = post_session_bundle(
                            own.post, "/v1/sessions", bundle, metadata={"parent_session_id": root}
                        )
                        response.raise_for_status()
                        child = str(response.json()["session_id"])
                        # A sub-agent inherits its parent's runner; binding starts its relay.
                        bind_session_runner(own.patch, "", child, runner_id)
                        return child

                with ThreadPoolExecutor(8) as pool:
                    children = set(pool.map(sub_agent, range(_SESSIONS - 1)))
                session_ids = {root, *children}
                assert len(session_ids) == _SESSIONS
                bound = {
                    sid: client.get(f"/v1/sessions/{sid}").json().get("runner_id")
                    for sid in children
                }
                assert set(bound.values()) == {runner_id}, collections.Counter(bound.values())
                _wait_for(stack, _READY, session_ids, timeout_s=240.0)
                # An unrelated session the sidebar keeps checking during the outage.
                bystander = post_session_bundle(client.post, "/v1/sessions", bundle)
                bystander.raise_for_status()
                bystander_id = str(bystander.json()["session_id"])

            with (
                rest_probe(
                    stack.base_url, "/health", params={"session_id": bystander_id}
                ) as health_call,
                ResponsivenessProbe(health_call, interval_s=0.05, name="health") as health,
            ):
                health.wait_for_samples(5)
                outage_start = time.time()
                # The held shape loses the host with its runner; the idle one its runner.
                _kill_tree(outage_process)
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

    outcomes = [m.groups() for m in _OUTCOME.finditer(log) if m.group(1) in session_ids]
    per_session = collections.Counter(session_id for session_id, _ in outcomes)
    decisions = collections.Counter(decision for _, decision in outcomes)
    probe_jobs = [job for job in jobs if "_relay_turn_held_for_host" in job[3]]
    delays = sorted(started - submitted for submitted, started, _name, _callers in jobs)
    expected = "held_host_offline" if shape == "held" else "idle_no_failure"
    print(
        json.dumps(
            {
                "label": "runner outage host-offline probe reads",
                "scenario": f"{shape} runner outage, 1 root and {_SESSIONS - 1} sub-agents",
                "decisions": dict(decisions),
                "executor_jobs": len(jobs),
                "probe_jobs": len(probe_jobs),
                "probe_jobs_by_function": dict(collections.Counter(job[2] for job in probe_jobs)),
                "probe_largest_100ms": _largest_burst(probe_jobs, _BURST_WINDOW_S),
                "largest_burst_all_jobs_100ms": _largest_burst(jobs, _BURST_WINDOW_S),
                "executor_queue_delay_max_s": round(delays[-1], 3) if delays else None,
                "executor_queue_delay_p99_s": (
                    round(delays[int(0.99 * (len(delays) - 1))], 3) if delays else None
                ),
                "health_session": window.as_dict(),
            }
        )
    )
    # Positive evidence: every relayed session reported the outage once, with the
    # shape's decision, and the probe ran for the outage.
    assert all(per_session[session_id] == 1 for session_id in session_ids), {
        session_id: per_session[session_id]
        for session_id in session_ids
        if per_session[session_id] != 1
    }
    assert set(decisions) == {expected}, decisions
    assert probe_jobs, "the executor probe recorded no host-offline probe jobs in the outage"
    burst = _largest_burst(probe_jobs, _BURST_WINDOW_S)
    assert burst <= _MAX_JOBS, (
        f"a {shape} runner outage with {_SESSIONS} relayed sessions put {burst} host-offline "
        f"probe jobs on the server's thread pool within {_BURST_WINDOW_S * 1000:.0f} ms (at "
        f"most {_MAX_JOBS} allowed): reads per session instead of shared reads"
    )
    # Reads per session spread out over the outage would stay under the burst ceiling.
    assert len(probe_jobs) <= _MAX_TOTAL_JOBS, (
        f"a {shape} runner outage with {_SESSIONS} relayed sessions put {len(probe_jobs)} "
        f"host-offline probe jobs on the server's thread pool in total (at most "
        f"{_MAX_TOTAL_JOBS} allowed): reads per session instead of shared reads"
    )
