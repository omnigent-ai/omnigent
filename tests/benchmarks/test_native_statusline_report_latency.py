"""E2E latency budget: a statusLine usage report must not wait for two commits in a row.

claude-native's forwarder posts each statusLine snapshot to ``POST /v1/sessions/{id}/events`` as
one ``external_session_usage`` report (``_usage_from_statusline``): the context fields
(``context_tokens`` and the turn's token counts) together with the session's growing
``cumulative_cost_usd`` and its model. The server writes two things for it:

- the session's usage, with the cost growth added to the owner's daily rollup, in one
  transaction;
- the context labels (``last_context_tokens``), in another, because labels live with the
  conversation tables (in their own database when one is configured).

On a durable MySQL or PostgreSQL server database each transaction waits for its commit to reach
disk, and that wait is most of the report's server time. The two writes don't depend on each
other, so the report should wait for one commit, not two in a row.

The test boots a real ``omnigent server`` (``BenchEnvironment``) on a fresh database on the
server named by ``OMNIGENT_TEST_DB_URI``, and times two claude-native report shapes on the same
route, interleaved, with one request in flight:

- a context report (the context fields only): one label write, one commit;
- a statusLine report (the context fields plus a growing cost and its model): the usage and
  daily-cost write plus the label write.

The budget is the ratio of the two medians, so host load moves both sides alike. After the timed
phase, each session's context tokens and cost must be the last ones it reported, and the account's
daily spend must equal the sessions' total. Last, every session posts both shapes at once, for
several rounds: every request must succeed, and the rollup must still equal the total.

Budgets are constants, identical on every branch. Wall-clock asserts are noise-prone on shared CI
runners, and the commit cost only shows on a durable server database. So the module runs only
with ``OMNIGENT_LATENCY_BUDGETS=1`` and a MySQL or PostgreSQL ``OMNIGENT_TEST_DB_URI``, both set
by hand on a quiet machine:

    export OMNIGENT_TEST_DB_URI=mysql+pymysql://root:pw@127.0.0.1:3306/omnigent
    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/benchmarks/test_native_statusline_report_latency.py -q -s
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
# Each round, every session posts one context report and one statusLine report, shuffled.
ROUNDS = 30
CONCURRENT_ROUNDS = 10
MODEL = "claude-opus-4-8"
# Where the server keeps a session's last reported context tokens.
CONTEXT_TOKENS_LABEL = "omnigent.last_context_tokens"
# The feature that writes a usage report's usage and labels at the same time. A checkout that
# doesn't know it rejects the name at boot, so there it is left unset (see _overlap_flag_served).
OVERLAP_FLAG = "native_usage_report_overlap"

# Maximum median statusLine/context report latency ratio on a durable database. Calibration
# (Docker MySQL 8.0, durable defaults): the two writes one after the other measured 1.93 and
# 1.93, overlapped 1.40 and 1.39; the budget is the midpoint.
STATUSLINE_TO_CONTEXT_BUDGET = 1.65
# Every statusLine report grows a session's cost by at least 0.01 USD, so a lost one moves the
# rollup by that much. Within it, the rollup's float column rounds each addition.
ROLLUP_TOLERANCE_USD = 0.001


@dataclass
class Measurement:
    context_ms: list[float] = field(default_factory=list)
    statusline_ms: list[float] = field(default_factory=list)
    server_cpu_ms_per_report: float = 0.0
    concurrent_statuses: list[int] = field(default_factory=list)
    # Per session after the sequential phase: (context tokens, cost) last reported vs read back.
    last_reported: dict[str, tuple[int, float]] = field(default_factory=dict)
    read_back: dict[str, tuple[int | None, float | None]] = field(default_factory=dict)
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


def _server_cpu_s(env: BenchEnvironment) -> float:
    import psutil

    proc = env._server_proc
    assert proc is not None
    times = psutil.Process(proc.pid).cpu_times()
    return float(times.user + times.system)


def _overlap_flag_known() -> bool:
    from omnigent.server.feature_flags import Feature

    return any(feature.value == OVERLAP_FLAG for feature in Feature)


@contextmanager
def _overlap_flag_served() -> Iterator[None]:
    """Serve the overlap flag on for the server this bench boots.

    The server reads ``OMNIGENT_FEATURES`` from this process's environment. A checkout without the
    flag rejects an unknown name at boot, so there the variable stays unset and the report's writes
    run one after the other, as they always did. A value the caller set is kept, so the same module
    can also serve the flag off.
    """
    if "OMNIGENT_FEATURES" in os.environ or not _overlap_flag_known():
        yield
        return
    os.environ["OMNIGENT_FEATURES"] = OVERLAP_FLAG
    try:
        yield
    finally:
        del os.environ["OMNIGENT_FEATURES"]


async def _measure() -> Measurement:
    rng = random.Random(2673)
    result = Measurement()
    with _overlap_flag_served(), _scratch_database(_SERVER_DB) as db_uri:
        async with BenchEnvironment(database_uri=db_uri) as env:
            client = env.client
            assert client is not None
            agents = (await client.get("/v1/agents")).json()
            agent_id = (agents if isinstance(agents, list) else agents["data"])[0]["id"]
            sessions = [await env.create_session(agent_id) for _ in range(SESSIONS)]
            cost = dict.fromkeys(sessions, 0.0)
            tokens = dict.fromkeys(sessions, 0)

            def context_fields(session_id: str) -> dict[str, Any]:
                """The context part of claude-native's statusLine post (_usage_from_statusline)."""
                input_tokens = rng.randint(5_000, 60_000)
                tokens[session_id] = input_tokens + 300
                return {
                    "context_tokens": tokens[session_id],
                    "input_tokens": input_tokens,
                    "output_tokens": rng.randint(100, 4_000),
                }

            def statusline_report(session_id: str) -> dict[str, Any]:
                """The full statusLine post: context fields plus the growing total and model."""
                cost[session_id] = round(cost[session_id] + rng.uniform(0.01, 0.05), 6)
                return {
                    **context_fields(session_id),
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
                order = [(sid, kind) for sid in sessions for kind in ("context", "statusline")]
                rng.shuffle(order)
                for session_id, kind in order:
                    body = (
                        context_fields(session_id)
                        if kind == "context"
                        else statusline_report(session_id)
                    )
                    status, elapsed_ms = await post(session_id, body)
                    assert status == 202, f"{kind} report returned {status}"
                    if index >= WARMUP_ROUNDS:
                        (result.context_ms if kind == "context" else result.statusline_ms).append(
                            elapsed_ms
                        )
            measured = len(result.context_ms) + len(result.statusline_ms)
            result.server_cpu_ms_per_report = (_server_cpu_s(env) - cpu_start) * 1000 / measured
            for session_id in sessions:
                snapshot = await client.get(f"/v1/sessions/{session_id}")
                snapshot.raise_for_status()
                labels = await client.get(
                    f"/v1/sessions/{session_id}/labels", params={"key": CONTEXT_TOKENS_LABEL}
                )
                labels.raise_for_status()
                raw_tokens = labels.json()["labels"].get(CONTEXT_TOKENS_LABEL)
                result.last_reported[session_id] = (tokens[session_id], cost[session_id])
                result.read_back[session_id] = (
                    int(raw_tokens) if raw_tokens is not None else None,
                    snapshot.json().get("total_cost_usd"),
                )
            usage = await client.get("/v1/usage")
            usage.raise_for_status()
            result.rolled_up_total_usd = float(usage.json()["total_cost_usd"])
            result.reported_total_usd = sum(cost.values())

            for _ in range(CONCURRENT_ROUNDS):
                posted = await asyncio.gather(
                    *(post(sid, statusline_report(sid)) for sid in sessions),
                    *(post(sid, context_fields(sid)) for sid in sessions),
                )
                result.concurrent_statuses.extend(status for status, _ in posted)
            usage = await client.get("/v1/usage")
            usage.raise_for_status()
            result.concurrent_rolled_up_total_usd = float(usage.json()["total_cost_usd"])
            result.concurrent_reported_total_usd = sum(cost.values())
    context_p50 = statistics.median(result.context_ms)
    statusline_p50 = statistics.median(result.statusline_ms)
    print(
        f"[native-statusline-latency] context p50={context_p50:.1f} ms"
        f" statusline p50={statusline_p50:.1f} ms ratio={statusline_p50 / context_p50:.3f}"
        f" n={len(result.statusline_ms)}+{len(result.context_ms)}"
        f" server_cpu={result.server_cpu_ms_per_report:.2f} ms/report"
        f" loadavg={os.getloadavg()[0]:.1f}"
    )
    return result


@pytest.fixture(scope="module")
def measured() -> Measurement:
    return asyncio.run(_measure())


def test_statusline_report_waits_for_one_commit(measured: Measurement) -> None:
    context_p50 = statistics.median(measured.context_ms)
    statusline_p50 = statistics.median(measured.statusline_ms)
    ratio = statusline_p50 / context_p50
    assert ratio <= STATUSLINE_TO_CONTEXT_BUDGET, (
        f"statusLine report p50 {statusline_p50:.1f} ms is {ratio:.3f}x the context report's"
        f" {context_p50:.1f} ms > budget {STATUSLINE_TO_CONTEXT_BUDGET}x"
    )


def test_every_report_lands(measured: Measurement) -> None:
    for session_id, (reported_tokens, reported_cost) in measured.last_reported.items():
        read_tokens, read_cost = measured.read_back[session_id]
        assert read_tokens == reported_tokens, session_id
        assert read_cost == pytest.approx(reported_cost, abs=1e-6), session_id
    assert measured.rolled_up_total_usd == pytest.approx(
        measured.reported_total_usd, abs=ROLLUP_TOLERANCE_USD
    )


def test_concurrent_reports_from_one_account_all_land(measured: Measurement) -> None:
    assert measured.concurrent_statuses == [202] * len(measured.concurrent_statuses)
    assert measured.concurrent_rolled_up_total_usd == pytest.approx(
        measured.concurrent_reported_total_usd, abs=ROLLUP_TOLERANCE_USD
    )
