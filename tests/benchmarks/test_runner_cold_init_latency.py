"""E2E latency budget: a relaunched runner's session init must not import the database layer.

Sending to an idle session whose runner has exited makes its host relaunch a runner, and the
message waits for the new runner's session init. That init must not import the database layer
(SQLAlchemy and every ORM model), which a runner never uses, before it answers. This boots a real
``omnigent server``, ``omnigent host`` and runner (``BenchEnvironment(with_host=True)``,
``openai-agents`` harness, zero-latency mock model) and runs the repo's ``session_cold_restart``
journey: stop the session's runner, then POST a message and await its first token through the
automatic relaunch. Every relaunch is a fresh runner process.

The budget is on the interval the import sits in: the server's session-init request to the new
runner (``POST /v1/sessions`` over the runner tunnel), read from the server's own OpenTelemetry
client span. Relaunch → first token is printed for context; process start and tunnel connect
dominate it, so it is too noisy to budget.

Budgets are constants, identical on every branch. The module runs only with
``OMNIGENT_LATENCY_BUDGETS=1``:

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/benchmarks/test_runner_cold_init_latency.py -q -s
"""

from __future__ import annotations

import asyncio
import os
import statistics
import time
from dataclasses import dataclass
from typing import Any

import pytest

from dev.benchmarks.omnigent.environment import BenchEnvironment
from dev.benchmarks.omnigent.journeys import ALL_JOURNEYS, run_latency
from dev.benchmarks.omnigent.measure import RunResult
from tests._helpers.otlp import OtlpTraceCollector
from tests._helpers.polling import poll_until

pytestmark = pytest.mark.skipif(
    os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
    reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
)

RUNS = 5
ITERATIONS = 10
WARMUP = 1

# Median across runs of each run's median session-init round trip. Placeholder until calibrated
# at load <= 32 from base-vs-base and PR-vs-PR reruns.
SESSION_INIT_BUDGET_MS = 250.0


@dataclass
class ColdRun:
    """One journey run: its relaunch → first-token timings and its session-init spans."""

    result: RunResult
    session_init_ms: list[float]


def _is_session_init(span: dict[str, Any]) -> bool:
    """Whether *span* is the server's session-init request to a runner over its tunnel."""
    attributes = span["attributes"]
    url = attributes.get("url.full") or attributes.get("http.url") or ""
    method = attributes.get("http.request.method") or attributes.get("http.method")
    return method == "POST" and url == "http://runner/v1/sessions"


def _session_inits(collector: OtlpTraceCollector) -> list[dict[str, Any]]:
    """One span per session-init request, in start order.

    The runner can export its own span for the same request into the same trace, so keep each
    trace's longest matching span: the server's round trip.
    """
    by_trace: dict[str, dict[str, Any]] = {}
    for span in collector.snapshot():
        if _is_session_init(span):
            kept = by_trace.get(span["trace_id"])
            if kept is None or span["duration_ms"] > kept["duration_ms"]:
                by_trace[span["trace_id"]] = span
    return sorted(by_trace.values(), key=lambda span: span["start_unix_nano"])


def _wait_until_settled(collector: OtlpTraceCollector, quiet_s: float = 2.0) -> None:
    """Return once no new session-init span has arrived for *quiet_s* (exports batch at 200 ms)."""
    count, quiet_since = len(_session_inits(collector)), time.monotonic()
    while time.monotonic() - quiet_since < quiet_s:
        time.sleep(0.2)
        latest = len(_session_inits(collector))
        if latest != count:
            count, quiet_since = latest, time.monotonic()


async def _measure(collector: OtlpTraceCollector) -> list[ColdRun]:
    journey = ALL_JOURNEYS["session_cold_restart"]
    runs: list[ColdRun] = []
    async with BenchEnvironment(with_host=True) as env:
        for _ in range(RUNS):
            seen = len(_session_inits(collector))
            result = await run_latency(journey, env, iterations=ITERATIONS, warmup=WARMUP)
            if result.failures or result.n_success < ITERATIONS:
                # Report the journey's own failure rather than a span-wait timeout.
                runs.append(ColdRun(result, []))
                continue
            # The warmup relaunch, then one per measured relaunch, each a fresh runner; setup's
            # own launch may add one more. Wait for every export to land, then keep the last.
            expected = seen + WARMUP + ITERATIONS
            await asyncio.to_thread(
                poll_until,
                lambda expected=expected: len(_session_inits(collector)) >= expected,
                timeout_s=30,
                interval_s=0.2,
            )
            await asyncio.to_thread(_wait_until_settled, collector)
            measured = _session_inits(collector)[seen:][-ITERATIONS:]
            runs.append(ColdRun(result, [span["duration_ms"] for span in measured]))
    return runs


@pytest.fixture(scope="module")
def runs() -> list[ColdRun]:
    with OtlpTraceCollector() as collector, pytest.MonkeyPatch.context() as patch:
        # BenchEnvironment's server, host and runners inherit this environment.
        for key, value in collector.exporter_env().items():
            patch.setenv(key, value)
        results = asyncio.run(_measure(collector))
    for index, run in enumerate(results, 1):
        inits = run.session_init_ms or [float("nan")]
        print(
            f"[runner-cold-init-latency] r{index}:"
            f" session_init p50={statistics.median(inits):.1f} ms"
            f" (n={len(run.session_init_ms)}, max={max(inits):.1f})"
            f" relaunch_to_first_token p50={run.result.percentile(50):.1f} ms"
            f" failures={dict(run.result.failures)} loadavg={os.getloadavg()[0]:.1f}"
        )
    return results


def test_cold_restarts_succeed(runs: list[ColdRun]) -> None:
    for run in runs:
        assert not run.result.failures, f"cold restarts failed: {dict(run.result.failures)}"
        assert run.result.n_success == ITERATIONS
        assert len(run.session_init_ms) == ITERATIONS, run.session_init_ms


def test_session_init_within_budget(runs: list[ColdRun]) -> None:
    per_run = [statistics.median(run.session_init_ms) for run in runs]
    session_init = statistics.median(per_run)
    assert session_init <= SESSION_INIT_BUDGET_MS, (
        f"median session-init round trip {session_init:.1f} ms > budget "
        f"{SESSION_INIT_BUDGET_MS} ms; per run: {[round(ms, 1) for ms in per_run]}"
    )
