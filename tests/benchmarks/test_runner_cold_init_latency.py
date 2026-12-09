"""E2E latency budget: a message to a session whose runner is gone waits for the runner's relaunch.

Sending to an idle session whose runner has exited makes its host relaunch a runner, and the
message waits for the new runner's session init. That init must not import the database layer
(SQLAlchemy and every ORM model), which a runner never uses, before it answers. This boots a real
``omnigent server``, ``omnigent host`` and runner (``BenchEnvironment(with_host=True)``,
``openai-agents`` harness, zero-latency mock model) and times the repo's ``session_cold_restart``
journey: stop the session's runner, then POST a message and await its first token through the
automatic relaunch.

Budgets are constants, identical on every branch. Wall-clock asserts are noise-prone on shared
CI runners, so the module runs only with ``OMNIGENT_LATENCY_BUDGETS=1``:

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/benchmarks/test_runner_cold_init_latency.py -q -s
"""

from __future__ import annotations

import asyncio
import os
import statistics

import pytest

from dev.benchmarks.omnigent.environment import BenchEnvironment
from dev.benchmarks.omnigent.journeys import ALL_JOURNEYS, run_latency
from dev.benchmarks.omnigent.measure import RunResult

pytestmark = pytest.mark.skipif(
    os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
    reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
)

RUNS = 5
ITERATIONS = 10
WARMUP = 1

# Median across runs of each run's p50 relaunch → first token. Placeholder until calibrated
# at load <= 32 from base-vs-base and PR-vs-PR reruns.
COLD_RESTART_P50_BUDGET_MS = 1500.0


async def _measure() -> list[RunResult]:
    journey = ALL_JOURNEYS["session_cold_restart"]
    async with BenchEnvironment(with_host=True) as env:
        return [
            await run_latency(journey, env, iterations=ITERATIONS, warmup=WARMUP)
            for _ in range(RUNS)
        ]


@pytest.fixture(scope="module")
def runs() -> list[RunResult]:
    results = asyncio.run(_measure())
    for index, result in enumerate(results, 1):
        print(
            f"[runner-cold-init-latency] r{index}: p50={result.percentile(50):.1f} ms"
            f" p95={result.percentile(95):.1f} ms n={result.n_success}"
            f" failures={dict(result.failures)} loadavg={os.getloadavg()[0]:.1f}"
        )
    return results


def test_cold_restarts_succeed(runs: list[RunResult]) -> None:
    for result in runs:
        assert not result.failures, f"cold restarts failed: {dict(result.failures)}"
        assert result.n_success == ITERATIONS


def test_cold_restart_within_budget(runs: list[RunResult]) -> None:
    p50 = statistics.median(result.percentile(50) for result in runs)
    assert p50 <= COLD_RESTART_P50_BUDGET_MS, (
        f"median p50 relaunch → first token {p50:.1f} ms > budget "
        f"{COLD_RESTART_P50_BUDGET_MS} ms; per run: "
        f"{[round(result.percentile(50), 1) for result in runs]}"
    )
