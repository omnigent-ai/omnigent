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
    return [span for span in collector.snapshot() if _is_session_init(span)]


async def _measure(collector: OtlpTraceCollector) -> list[ColdRun]:
    journey = ALL_JOURNEYS["session_cold_restart"]
    runs: list[ColdRun] = []
    async with BenchEnvironment(with_host=True) as env:
        for _ in range(RUNS):
            seen = len(_session_inits(collector))
            result = await run_latency(journey, env, iterations=ITERATIONS, warmup=WARMUP)
            # Setup's first launch, the warmup relaunch, then one per measured relaunch.
            expected = seen + 1 + WARMUP + ITERATIONS
            await asyncio.to_thread(
                poll_until,
                lambda expected=expected: len(_session_inits(collector)) >= expected,
                timeout_s=30,
                interval_s=0.2,
            )
            spans = sorted(_session_inits(collector)[seen:], key=lambda s: s["start_unix_nano"])
            measured = spans[1 + WARMUP :]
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
        print(
            f"[runner-cold-init-latency] r{index}:"
            f" session_init p50={statistics.median(run.session_init_ms):.1f} ms"
            f" (n={len(run.session_init_ms)}, max={max(run.session_init_ms):.1f})"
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
