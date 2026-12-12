"""E2E latency budget: a native cost report must commit once, not twice.

Native forwarders post ``external_session_usage`` reports to ``POST /v1/sessions/{id}/events``.
Examples are claude-native's statusLine cost and codex-native's cumulative tokens. A report
whose cost grows writes two things:

- the session's usage;
- the growth, added to the owner's daily cost rollup.

On a durable MySQL or PostgreSQL server database, each write transaction waits for its commit
to reach disk. That wait is the largest part of the report's server time.

The test boots a real ``omnigent server`` (``BenchEnvironment``) on a fresh database, on the
server named by ``OMNIGENT_TEST_DB_URI``, and creates sessions owned by one account. It then
times two claude-native report shapes on the same route, interleaved, with one request in flight:

- a context report (``context_tokens`` and the turn's token counts): one label write, one
  commit, and no cost;
- a cost report (a growing ``cumulative_cost_usd`` with its model): the usage write plus the
  daily-cost write.

The budget is the ratio of the two medians. Host load moves both sides alike, and the context
report runs none of the code under test. After the timed phase, the account's daily spend must
equal the sessions' total. Last, every session posts a cost report at once, for several rounds,
under the one account: every request must succeed, and the rollup must still equal the total.

Budgets are constants, identical on every branch. Wall-clock asserts are noise-prone on shared CI
runners, and the commit cost only shows on a durable server database. So the module runs only
with ``OMNIGENT_LATENCY_BUDGETS=1`` and a MySQL or PostgreSQL ``OMNIGENT_TEST_DB_URI``, both set
by hand on a quiet machine:

    export OMNIGENT_TEST_DB_URI=mysql+pymysql://root:pw@127.0.0.1:3306/omnigent
    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/benchmarks/test_native_usage_cost_report_latency.py -q -s
"""

from __future__ import annotations

import asyncio
import os
import random
import re
import statistics
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from dev.benchmarks.omnigent.environment import BenchEnvironment

_SERVER_DB = os.environ.get("OMNIGENT_TEST_DB_URI", "")

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
        reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
    ),
    pytest.mark.skipif(
        not _SERVER_DB.startswith(("mysql", "postgresql")),
        reason="commit cost needs a durable server database (a MySQL or PostgreSQL"
        " OMNIGENT_TEST_DB_URI)",
    ),
]

SESSIONS = 8
WARMUP_ROUNDS = 3
# Each round, every session posts one context report and one cost report, in shuffled order.
ROUNDS = 30
CONCURRENT_ROUNDS = 10
MODEL = "claude-opus-4-8"

# Maximum median cost/context report latency ratio on a durable database: two commits per cost
# report measured above it, one below (calibration in the PR that added this test).
COST_TO_CONTEXT_BUDGET = 1.50
# Every cost report grows a session's cost by at least 0.01 USD, so a lost one moves the rollup by
# that much. Within it, the rollup's float column rounds each addition.
ROLLUP_TOLERANCE_USD = 0.001


@dataclass
class Measurement:
    context_ms: list[float] = field(default_factory=list)
    cost_ms: list[float] = field(default_factory=list)
    server_cpu_ms_per_report: float = 0.0
    concurrent_statuses: list[int] = field(default_factory=list)
    # After the sequential (one in flight) phase: the sessions' reported total vs the account's
    # daily rollup; then the same after the concurrent phase.
    reported_total_usd: float = 0.0
    rolled_up_total_usd: float = 0.0
    concurrent_reported_total_usd: float = 0.0
    concurrent_rolled_up_total_usd: float = 0.0


@contextmanager
def _scratch_database(base_uri: str) -> Iterator[str]:
    """Create a uniquely named database on *base_uri*'s server, yield its URI, then drop it."""
    import sqlalchemy as sa

    name = f"omnigent_latency_{uuid.uuid4().hex[:10]}"
    uri = re.sub(r"/[^/?]*(\?.*)?$", lambda match: f"/{name}{match.group(1) or ''}", base_uri)
    quote = "`" if base_uri.startswith("mysql") else '"'
    engine = sa.create_engine(base_uri, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(sa.text(f"CREATE DATABASE {quote}{name}{quote}"))
        yield uri
    finally:
        with engine.connect() as conn:
            conn.execute(sa.text(f"DROP DATABASE IF EXISTS {quote}{name}{quote}"))
        engine.dispose()


def _context_report(rng: random.Random) -> dict[str, Any]:
    """claude-native's token/context post: no cumulative fields, so no cost."""
    input_tokens = rng.randint(5_000, 60_000)
    return {
        "context_tokens": input_tokens + 300,
        "input_tokens": input_tokens,
        "output_tokens": rng.randint(100, 4_000),
        "cache_read_input_tokens": 200,
        "cache_creation_input_tokens": 100,
        "context_window": 200_000,
    }


def _server_cpu_s(env: BenchEnvironment) -> float:
    import psutil

    proc = env._server_proc
    assert proc is not None
    times = psutil.Process(proc.pid).cpu_times()
    return float(times.user + times.system)


async def _measure() -> Measurement:
    rng = random.Random(2053)
    result = Measurement()
    with _scratch_database(_SERVER_DB) as db_uri:
        async with BenchEnvironment(database_uri=db_uri) as env:
            client = env.client
            assert client is not None
            agents = (await client.get("/v1/agents")).json()
            agent_id = (agents if isinstance(agents, list) else agents["data"])[0]["id"]
            sessions = [await env.create_session(agent_id) for _ in range(SESSIONS)]
            cost = dict.fromkeys(sessions, 0.0)

            def cost_report(session_id: str) -> dict[str, Any]:
                """claude-native's cost post: the statusLine total grows with each post."""
                cost[session_id] = round(cost[session_id] + rng.uniform(0.01, 0.05), 6)
                return {
                    "cumulative_cost_usd": cost[session_id],
                    "policy_cost_usd": cost[session_id],
                    "model": MODEL,
                }

            async def post(session_id: str, data: dict[str, Any]) -> tuple[int, float]:
                start = time.perf_counter()
                response = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "external_session_usage", "data": data},
                )
                return response.status_code, (time.perf_counter() - start) * 1000

            cpu_start = 0.0
            for index in range(WARMUP_ROUNDS + ROUNDS):
                if index == WARMUP_ROUNDS:
                    cpu_start = _server_cpu_s(env)
                order = [(sid, kind) for sid in sessions for kind in ("context", "cost")]
                rng.shuffle(order)
                for session_id, kind in order:
                    body = _context_report(rng) if kind == "context" else cost_report(session_id)
                    status, elapsed_ms = await post(session_id, body)
                    assert status == 202, f"{kind} report returned {status}"
                    if index >= WARMUP_ROUNDS:
                        (result.context_ms if kind == "context" else result.cost_ms).append(
                            elapsed_ms
                        )
            measured = len(result.context_ms) + len(result.cost_ms)
            result.server_cpu_ms_per_report = (_server_cpu_s(env) - cpu_start) * 1000 / measured
            usage = await client.get("/v1/usage")
            usage.raise_for_status()
            result.rolled_up_total_usd = float(usage.json()["total_cost_usd"])
            result.reported_total_usd = sum(cost.values())

            for _ in range(CONCURRENT_ROUNDS):
                posted = await asyncio.gather(
                    *(post(sid, cost_report(sid)) for sid in sessions),
                    *(post(sid, _context_report(rng)) for sid in sessions),
                )
                result.concurrent_statuses.extend(status for status, _ in posted)
            usage = await client.get("/v1/usage")
            usage.raise_for_status()
            result.concurrent_rolled_up_total_usd = float(usage.json()["total_cost_usd"])
            result.concurrent_reported_total_usd = sum(cost.values())
    context_p50 = statistics.median(result.context_ms)
    cost_p50 = statistics.median(result.cost_ms)
    print(
        f"[native-usage-latency] context p50={context_p50:.1f} ms cost p50={cost_p50:.1f} ms"
        f" ratio={cost_p50 / context_p50:.3f} n={len(result.cost_ms)}+{len(result.context_ms)}"
        f" server_cpu={result.server_cpu_ms_per_report:.2f} ms/report"
        f" loadavg={os.getloadavg()[0]:.1f}"
    )
    return result


@pytest.fixture(scope="module")
def measured() -> Measurement:
    return asyncio.run(_measure())


def test_cost_report_commits_once(measured: Measurement) -> None:
    context_p50 = statistics.median(measured.context_ms)
    cost_p50 = statistics.median(measured.cost_ms)
    ratio = cost_p50 / context_p50
    assert ratio <= COST_TO_CONTEXT_BUDGET, (
        f"cost report p50 {cost_p50:.1f} ms is {ratio:.3f}x the context report's"
        f" {context_p50:.1f} ms > budget {COST_TO_CONTEXT_BUDGET}x"
    )


def test_every_cost_report_reaches_the_daily_rollup(measured: Measurement) -> None:
    assert measured.rolled_up_total_usd == pytest.approx(
        measured.reported_total_usd, abs=ROLLUP_TOLERANCE_USD
    )


def test_concurrent_reports_from_one_account_all_land(measured: Measurement) -> None:
    assert measured.concurrent_statuses == [202] * len(measured.concurrent_statuses)
    assert measured.concurrent_rolled_up_total_usd == pytest.approx(
        measured.concurrent_reported_total_usd, abs=ROLLUP_TOLERANCE_USD
    )
