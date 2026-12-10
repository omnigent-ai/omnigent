"""E2E server-CPU budget: ``GET /v1/sessions/{id}`` on a SQLite-backed server.

Reading one session is the server's most common request: the web UI fetches it on
every open, tab focus and refetch. On SQLite each store call the read makes opens a
managed session, so whatever a managed session costs on top of its queries is paid
several times per read.

This boots a real ``omnigent server`` on SQLite, creates one session, and then sends
interleaved batches of four requests: ``GET /v1/sessions/{id}``, bare ``GET /health``,
the web UI's session liveness poll ``GET /health?session_ids=<id>`` and
``GET /v1/info``. Per batch it counts the instructions every server thread retires,
enabled exactly around the batch (:mod:`tests._helpers.instruction_count`), and the
server's ``/proc`` CPU time (:mod:`tests._helpers.cpu_budget`).

The budget is the median over batches of instructions per session read divided by
instructions per bare ``/health``, in the same server. Bare ``/health`` runs the same
middleware and handler as the liveness poll but makes no store call, so it cancels what
every request shares (HTTP, middleware, routing, the interpreter build) and per-machine
instruction differences. A server start fixes the process's memory layout, which moves
a small request's instruction count by up to about 1%, so with budgets on the test
measures 4 separately started servers and takes the median over all their batches.
The liveness poll is reported relative to bare ``/health`` too. ``/v1/info``, which
also makes no store call, is a diagnostic only: its per-request cost shifts by about
2.5% between otherwise identical source trees, while bare ``/health`` stays within
about 1.7%. Instructions, not CPU time, carry the assertion: CPU time has 10 ms tick
resolution and swings with load on a shared host, while these requests cost a few
milliseconds. CPU time per request (total and on the event-loop thread), latency,
throughput and loadavg are printed alongside.

Correctness always runs: every request returns 200, and each endpoint returns the same
body every time. The budget is a constant, identical on every branch, and runs only with
``OMNIGENT_CPU_BUDGETS=1`` where ``perf_event_open`` may count the server's threads;
without it the test starts one server and sends fewer batches:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \
        tests/e2e/test_sqlite_session_read_server_cpu_e2e.py -q -s
"""

from __future__ import annotations

import os
import statistics
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import pytest

from tests._helpers.cpu_budget import (
    cpu_budgets_enabled,
    idle_cpu_rate,
    measure_cpu,
    requires_cpu_budgets,
    server_pid,
)
from tests._helpers.instruction_count import count_process, instruction_counting_unavailable
from tests._helpers.live_server import isolated_local_server

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="reads /proc/<pid>/stat for server CPU accounting",
)

WARMUP_REQUESTS = 30
SERVER_STARTS = 4 if cpu_budgets_enabled() else 1
BATCHES = 8 if cpu_budgets_enabled() else 2
REQUESTS_PER_BATCH = 40
IDLE_WINDOW_S = 2.0
# The asserted request, its control, then the reported-only requests.
ENDPOINTS = ("session", "health", "poll", "info")

# Median across the batches of every server start of server instructions per session
# read over instructions per bare ``GET /health``, measured in the same batches. Set
# before any proof run, from calibration runs on separate server starts: the geometric
# midpoint of the lowest base run and the highest fixed run.
INSTRUCTION_RATIO_BUDGET = 13.70


@dataclass(frozen=True)
class Batch:
    """One batch of identical requests.

    :param start: Which server start measured it, from 1.
    :param instructions_per_request: Server instructions per request, or ``None``
        when instruction counting is unavailable.
    :param cycles_per_request: Server cycles per request (load-sensitive), or ``None``.
    :param cpu_ms_per_request: Server ``/proc`` CPU ms per request over the batch,
        net of idle.
    :param loop_cpu_ms_per_request: CPU ms per request on the server's event-loop thread.
    :param wall_s: Wall seconds the batch took.
    :param latencies_ms: Each request's latency.
    """

    start: int
    instructions_per_request: float | None
    cycles_per_request: float | None
    cpu_ms_per_request: float
    loop_cpu_ms_per_request: float
    wall_s: float
    latencies_ms: list[float]


@dataclass(frozen=True)
class Measured:
    bodies: dict[str, list[bytes]]
    batches: dict[str, list[Batch]]
    unavailable: str | None


def _measure_batch(
    client: httpx.Client, path: str, pid: int, idle_rate: float, count: bool, start: int
) -> tuple[Batch, list[bytes]]:
    bodies: list[bytes] = []
    latencies: list[float] = []

    def send() -> None:
        for _ in range(REQUESTS_PER_BATCH):
            started = time.monotonic()
            response = client.get(path)
            latencies.append((time.monotonic() - started) * 1000)
            assert response.status_code == 200, response.text
            bodies.append(response.content)

    if count:
        window, (counts, _) = measure_cpu(
            pid, lambda: count_process(pid, send), idle_rate=idle_rate
        )
        instructions: float | None = counts.instructions / REQUESTS_PER_BATCH
        cycles: float | None = counts.cycles / REQUESTS_PER_BATCH
    else:
        window, _ = measure_cpu(pid, send, idle_rate=idle_rate)
        instructions = cycles = None
    return (
        Batch(
            start=start,
            instructions_per_request=instructions,
            cycles_per_request=cycles,
            cpu_ms_per_request=window.cpu_s * 1000 / REQUESTS_PER_BATCH,
            loop_cpu_ms_per_request=window.main_thread_cpu_s * 1000 / REQUESTS_PER_BATCH,
            wall_s=window.wall_s,
            latencies_ms=latencies,
        ),
        bodies,
    )


def _ratio(numerator: Batch, denominator: Batch) -> float | None:
    if numerator.instructions_per_request and denominator.instructions_per_request:
        return numerator.instructions_per_request / denominator.instructions_per_request
    return None


def _summary(name: str, batches: list[Batch]) -> str:
    latencies = sorted(latency for batch in batches for latency in batch.latencies_ms)
    cpu = statistics.median(batch.cpu_ms_per_request for batch in batches)
    loop = statistics.median(batch.loop_cpu_ms_per_request for batch in batches)
    requests_per_s = statistics.median(REQUESTS_PER_BATCH / batch.wall_s for batch in batches)
    counted = ""
    if batches[0].instructions_per_request is not None:
        instructions = [(batch.instructions_per_request or 0) / 1e6 for batch in batches]
        cycles = [(batch.cycles_per_request or 0) / 1e6 for batch in batches]
        counted = (
            f" Minstr={statistics.median(instructions):.3f}"
            f" [{min(instructions):.3f}..{max(instructions):.3f}]"
            f" Mcycles={statistics.median(cycles):.3f}"
        )
    return (
        f"[session-read-cpu] {name}:{counted} cpu={cpu:.2f} ms/req (loop {loop:.2f})"
        f" p50={statistics.median(latencies):.2f} ms"
        f" p95={latencies[int(0.95 * (len(latencies) - 1))]:.2f} ms req/s={requests_per_s:.0f}"
    )


def _measure_server_start(
    tmp_path_factory: pytest.TempPathFactory,
    start: int,
    batches: dict[str, list[Batch]],
    bodies: dict[str, list[bytes]],
) -> tuple[str | None, float]:
    tmp_path = tmp_path_factory.mktemp(f"session-read-cpu-{start}")
    with (
        isolated_local_server(tmp_path) as base_url,
        httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
    ):
        pid = server_pid(tmp_path / "chat.db")
        agents = client.get("/v1/agents").json()
        agents = agents if isinstance(agents, list) else agents.get("data", [])
        created = client.post("/v1/sessions", json={"agent_id": agents[0]["id"], "title": "read"})
        created.raise_for_status()
        session_id = created.json()["id"]
        paths = {
            "session": f"/v1/sessions/{session_id}",
            "health": "/health",
            "poll": f"/health?session_ids={session_id}",
            "info": "/v1/info",
        }
        for name in ENDPOINTS:
            for _ in range(WARMUP_REQUESTS):
                client.get(paths[name]).raise_for_status()
        unavailable = instruction_counting_unavailable(pid)
        idle_rate = idle_cpu_rate(pid, IDLE_WINDOW_S)
        for index in range(BATCHES):
            # Alternate the order so no request always follows the same one.
            for name in ENDPOINTS if index % 2 == 0 else reversed(ENDPOINTS):
                batch, batch_bodies = _measure_batch(
                    client, paths[name], pid, idle_rate, count=unavailable is None, start=start
                )
                batches[name].append(batch)
                # Bodies carry the start's own session id; compare within one start.
                bodies[f"{name}#{start}"] = bodies.get(f"{name}#{start}", []) + batch_bodies
    return unavailable, idle_rate


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Measured]:
    batches: dict[str, list[Batch]] = {name: [] for name in ENDPOINTS}
    bodies: dict[str, list[bytes]] = {}
    unavailable: str | None = None
    for start in range(1, SERVER_STARTS + 1):
        start_unavailable, idle_rate = _measure_server_start(
            tmp_path_factory, start, batches, bodies
        )
        unavailable = unavailable or start_unavailable
        first = (start - 1) * BATCHES
        for index in range(first, first + BATCHES):
            batch = {name: batches[name][index] for name in ENDPOINTS}
            ratio = _ratio(batch["session"], batch["health"])
            poll_ratio = _ratio(batch["poll"], batch["health"])
            info_ratio = _ratio(batch["session"], batch["info"])
            print(
                f"[session-read-cpu] start {start} batch {index - first + 1}:"
                + (
                    f" ratio={ratio:.3f} (reported poll/health={poll_ratio:.4f},"
                    f" diagnostic session/info={info_ratio:.3f})"
                    if ratio and poll_ratio and info_ratio
                    else ""
                )
                + "".join(
                    f" {name} Minstr={(batch[name].instructions_per_request or 0) / 1e6:.3f}"
                    f" cpu={batch[name].cpu_ms_per_request:.2f} ms;"
                    for name in ENDPOINTS
                )
            )
        print(f"[session-read-cpu] start {start}: idle={idle_rate:.4f} cores")
    loadavg = os.getloadavg()
    print(_summary("GET session", batches["session"]))
    print(_summary("GET /health", batches["health"]))
    print(_summary("GET /health?session_ids", batches["poll"]))
    print(_summary("GET /v1/info (diagnostic)", batches["info"]))
    print(
        f"[session-read-cpu] starts={SERVER_STARTS} counting={unavailable or 'perf_event_open'}"
        f" loadavg={loadavg[0]:.1f}/{loadavg[1]:.1f}/{loadavg[2]:.1f}"
    )
    yield Measured(bodies=bodies, batches=batches, unavailable=unavailable)


def test_requests_return_the_same_body_every_time(measured: Measured) -> None:
    """Every request succeeds and, per server, each endpoint returns the same body."""
    assert len(measured.bodies) == SERVER_STARTS * len(ENDPOINTS)
    for key, bodies in measured.bodies.items():
        assert len(bodies) == BATCHES * REQUESTS_PER_BATCH, key
        assert len(set(bodies)) == 1, key
    for start in range(1, SERVER_STARTS + 1):
        assert measured.bodies[f"health#{start}"][0] == b'{"status":"ok"}'
        assert b'"title":"read"' in measured.bodies[f"session#{start}"][0]
        assert b'"runner_online"' in measured.bodies[f"poll#{start}"][0]


@requires_cpu_budgets
def test_session_read_server_instructions_within_budget(measured: Measured) -> None:
    """A session read stays under its instruction budget relative to bare /health."""
    if measured.unavailable is not None:
        pytest.skip(f"cannot count server instructions: {measured.unavailable}")
    ratios = [
        session.instructions_per_request / health.instructions_per_request
        for session, health in zip(
            measured.batches["session"], measured.batches["health"], strict=True
        )
        if session.instructions_per_request and health.instructions_per_request
    ]
    assert len(ratios) == SERVER_STARTS * BATCHES
    ratio = statistics.median(ratios)
    assert ratio <= INSTRUCTION_RATIO_BUDGET, (
        f"median server instructions per session read / per bare /health over"
        f" {SERVER_STARTS} server starts = {ratio:.3f} > budget {INSTRUCTION_RATIO_BUDGET};"
        f" per batch: {[round(r, 3) for r in ratios]}"
    )
