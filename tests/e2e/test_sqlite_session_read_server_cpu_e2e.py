"""E2E server-CPU budget: ``GET /v1/sessions/{id}`` on a SQLite-backed server.

Reading one session is the server's most common request: the web UI fetches it on
every open, tab focus and refetch. On SQLite each store call the read makes opens a
managed session, so whatever a managed session costs on top of its queries is paid
several times per read.

This boots a real ``omnigent server`` on SQLite, creates one session, and then sends
interleaved batches of ``GET /v1/sessions/{id}`` and of ``GET /v1/info``, a request
that never touches the database. Per batch it counts the instructions every server
thread retires, enabled exactly around the batch (:mod:`tests._helpers.instruction_count`),
and the server's ``/proc`` CPU time (:mod:`tests._helpers.cpu_budget`).

The budget is the median over batches of instructions per session read divided by
instructions per ``/v1/info``, in the same run. The control cancels what both requests
share (HTTP, routing, auth, the interpreter build) and any per-machine instruction
differences. Instructions, not CPU time, carry the assertion: CPU time has 10 ms tick
resolution and swings with load on a shared host, while ``/v1/info`` costs about 1 ms.
CPU time per request is printed alongside, with latency, throughput and loadavg.

Correctness always runs: every read returns 200 with the same body, and so does every
``/v1/info``. The budget is a constant, identical on every branch, and runs only with
``OMNIGENT_CPU_BUDGETS=1`` where ``perf_event_open`` may count the server's threads:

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
BATCHES = 8
REQUESTS_PER_BATCH = 40
IDLE_WINDOW_S = 2.0

# Median across batches of server instructions per session read over instructions per
# ``GET /v1/info``, both measured in the same interleaved batches.
INSTRUCTION_RATIO_BUDGET = 7.45


@dataclass(frozen=True)
class Batch:
    """One batch of identical requests.

    :param instructions_per_request: Server instructions per request, or ``None``
        when instruction counting is unavailable.
    :param cycles_per_request: Server cycles per request (load-sensitive), or ``None``.
    :param cpu_ms_per_request: Server ``/proc`` CPU ms per request over the batch,
        net of idle.
    :param wall_s: Wall seconds the batch took.
    :param latencies_ms: Each request's latency.
    """

    instructions_per_request: float | None
    cycles_per_request: float | None
    cpu_ms_per_request: float
    wall_s: float
    latencies_ms: list[float]


@dataclass(frozen=True)
class Measured:
    session_bodies: list[bytes]
    info_bodies: list[bytes]
    session_batches: list[Batch]
    info_batches: list[Batch]
    unavailable: str | None


def _measure_batch(
    client: httpx.Client, path: str, pid: int, idle_rate: float, count: bool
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
            instructions_per_request=instructions,
            cycles_per_request=cycles,
            cpu_ms_per_request=window.cpu_s * 1000 / REQUESTS_PER_BATCH,
            wall_s=window.wall_s,
            latencies_ms=latencies,
        ),
        bodies,
    )


def _summary(name: str, batches: list[Batch]) -> str:
    latencies = sorted(latency for batch in batches for latency in batch.latencies_ms)
    cpu = statistics.median(batch.cpu_ms_per_request for batch in batches)
    requests_per_s = statistics.median(REQUESTS_PER_BATCH / batch.wall_s for batch in batches)
    counted = ""
    if batches[0].instructions_per_request is not None:
        instructions = [batch.instructions_per_request / 1e6 for batch in batches]
        cycles = [batch.cycles_per_request / 1e6 for batch in batches]
        counted = (
            f" Minstr={statistics.median(instructions):.3f}"
            f" [{min(instructions):.3f}..{max(instructions):.3f}]"
            f" Mcycles={statistics.median(cycles):.3f}"
        )
    return (
        f"[session-read-cpu] {name}:{counted} cpu={cpu:.2f} ms/req"
        f" p50={statistics.median(latencies):.2f} ms"
        f" p95={latencies[int(0.95 * (len(latencies) - 1))]:.2f} ms req/s={requests_per_s:.0f}"
    )


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Measured]:
    tmp_path = tmp_path_factory.mktemp("session-read-cpu")
    with (
        isolated_local_server(tmp_path) as base_url,
        httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
    ):
        pid = server_pid(tmp_path / "chat.db")
        agents = client.get("/v1/agents").json()
        agents = agents if isinstance(agents, list) else agents.get("data", [])
        created = client.post("/v1/sessions", json={"agent_id": agents[0]["id"], "title": "read"})
        created.raise_for_status()
        paths = {"session": f"/v1/sessions/{created.json()['id']}", "info": "/v1/info"}
        for path in paths.values():
            for _ in range(WARMUP_REQUESTS):
                client.get(path).raise_for_status()
        unavailable = instruction_counting_unavailable(pid)
        idle_rate = idle_cpu_rate(pid, IDLE_WINDOW_S)
        batches: dict[str, list[Batch]] = {name: [] for name in paths}
        bodies: dict[str, list[bytes]] = {name: [] for name in paths}
        for index in range(BATCHES):
            # Alternate the order so neither request always follows the other.
            for name in paths if index % 2 == 0 else reversed(paths):
                batch, batch_bodies = _measure_batch(
                    client, paths[name], pid, idle_rate, count=unavailable is None
                )
                batches[name].append(batch)
                bodies[name].extend(batch_bodies)
    loadavg = os.getloadavg()
    for index, (session, info) in enumerate(zip(batches["session"], batches["info"], strict=True)):
        ratio = (
            f" ratio={session.instructions_per_request / info.instructions_per_request:.3f}"
            if session.instructions_per_request and info.instructions_per_request
            else ""
        )
        print(
            f"[session-read-cpu] batch {index + 1}:{ratio}"
            f" session Minstr={(session.instructions_per_request or 0) / 1e6:.3f}"
            f" cpu={session.cpu_ms_per_request:.2f} ms;"
            f" info Minstr={(info.instructions_per_request or 0) / 1e6:.3f}"
            f" cpu={info.cpu_ms_per_request:.2f} ms"
        )
    print(_summary("GET session", batches["session"]))
    print(_summary("GET /v1/info", batches["info"]))
    print(
        f"[session-read-cpu] idle={idle_rate:.4f} cores"
        f" counting={unavailable or 'perf_event_open'}"
        f" loadavg={loadavg[0]:.1f}/{loadavg[1]:.1f}/{loadavg[2]:.1f}"
    )
    yield Measured(
        session_bodies=bodies["session"],
        info_bodies=bodies["info"],
        session_batches=batches["session"],
        info_batches=batches["info"],
        unavailable=unavailable,
    )


def test_session_reads_return_the_same_session(measured: Measured) -> None:
    """Every read returns the created session, byte-identical; so does every /v1/info."""
    assert len(measured.session_bodies) == BATCHES * REQUESTS_PER_BATCH
    assert len(set(measured.session_bodies)) == 1
    assert b'"title":"read"' in measured.session_bodies[0]
    assert len(measured.info_bodies) == BATCHES * REQUESTS_PER_BATCH
    assert len(set(measured.info_bodies)) == 1


@requires_cpu_budgets
def test_session_read_server_instructions_within_budget(measured: Measured) -> None:
    """A session read stays under its instruction budget relative to /v1/info."""
    if measured.unavailable is not None:
        pytest.skip(f"cannot count server instructions: {measured.unavailable}")
    ratios = [
        session.instructions_per_request / info.instructions_per_request
        for session, info in zip(measured.session_batches, measured.info_batches, strict=True)
    ]
    ratio = statistics.median(ratios)
    assert ratio <= INSTRUCTION_RATIO_BUDGET, (
        f"median server instructions per session read / per /v1/info = {ratio:.3f}"
        f" > budget {INSTRUCTION_RATIO_BUDGET}; per batch: {[round(r, 3) for r in ratios]}"
    )
