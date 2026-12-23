"""E2E: a bulk archive costs the server little more than opening the same number of sessions.

The web client archives many sessions at once: ``PATCH /v1/sessions/{id}`` with
``{"archived": true}`` and ``?include_usage=false``, 8 in flight. One server process does all of
that on one Python thread, so while a burst runs, its per-archive cost is the latency every
other request on that server pays. In production, one browser's bulk archive kept a server
busy for minutes and made opening a session 15-45x slower for everyone else on it.

A real server runs in multi-user header-auth mode with the access cache off, so every request
reads its grants. The owner seeds Claude Code sessions, a third of them with two sub-agents.
Each batch times, in the same run and all at 8 in flight: a burst of archives, a burst of
``GET /v1/sessions/{id}`` with the web chat's query as the control, and a burst of
``GET /health``, then unarchives the sessions untimed (which also cancels their deferred stop).
The control is a route the archive path doesn't share, so its cost tracks the host's speed and
load and its ratio cancels them. ``/health`` is reported but not asserted: at about 1 ms it
mostly measures the client.

Asserted:

* the latency budget, the median over batches of wall time per archive / wall time per
  control GET;
* SQL statements and connection checkouts per archive, from the server's own OpenTelemetry
  traces of single archives (a second server exports its traces to the test).

Server CPU per archive / per control GET (``/proc`` of the server process) is recorded
alongside, not asserted. The budgets were set from calibration runs before the proof runs
and are not retuned per run.

The timed bursts and the latency budget run only in the latency lane
(``OMNIGENT_LATENCY_BUDGETS=1``), since wall time on a shared runner isn't a stable measure.
The SQL budgets don't depend on the machine, so they always run.

No turn runs, so no LLM credentials are needed::

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/e2e/test_bulk_archive_burst_cost_e2e.py -v
"""

from __future__ import annotations

import os
import statistics
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import psutil
import pytest

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.otlp import OtlpTraceCollector
from tests._helpers.session import create_sub_agent_sessions

OWNER = {"X-Forwarded-Email": "alice@example.test"}
IN_FLIGHT = 8  # the web client's bulk-archive concurrency
ARCHIVES_PER_BURST = 48
CONTROL_GETS_PER_BURST = 144
HEALTH_PER_BURST = 400
WARMUP_BATCHES = 2
BATCHES = 10
SETTLE_S = 0.3
_LATENCY_LANE = os.environ.get("OMNIGENT_LATENCY_BUDGETS") == "1"
ARCHIVE_QUERY = {"include_usage": "false"}
OPEN_QUERY = {"include_items": "false", "include_usage": "false"}
SERVER_ENV = {
    "OMNIGENT_LOCAL_SINGLE_USER": "0",
    # Read grants on every request, as for sessions nobody touched in the last few seconds.
    "OMNIGENT_ACL_RESOLVE_CACHE_TTL_S": "0",
}

# Budgets set before the proof runs: calibration on main ran 3.59-3.83 and with this change
# 2.78-2.92; SQL per archive was 70 statements / 16 checkouts and 55 / 13.
ARCHIVE_TO_OPEN_LATENCY_BUDGET = 3.25
SQL_STATEMENTS_PER_ARCHIVE_BUDGET = 62
SQL_CONNECTIONS_PER_ARCHIVE_BUDGET = 14


def _server_process(base_url: str) -> psutil.Process:
    port = base_url.rsplit(":", 1)[1]
    for process in psutil.process_iter(["cmdline"]):
        cmdline = process.info["cmdline"] or []
        if "server" in cmdline and "--port" in cmdline and port in cmdline:
            return process
    raise AssertionError(f"no server process listens on port {port}")


def _seed(client: httpx.Client, count: int, title: str, *, sub_agents_every: int = 3) -> list[str]:
    """Create *count* Claude Code sessions as the owner; every *sub_agents_every*-th gets two
    sub-agents (0 for none)."""
    session_ids = []
    for index in range(count):
        root = create_native_session(
            client, str(client.base_url), harness="claude", metadata={"title": f"{title} {index}"}
        )
        session_ids.append(str(root["session_id"]))
        if sub_agents_every and index % sub_agents_every == 0:
            create_sub_agent_sessions(
                client, agent_id=root["agent_id"], parent_id=root["session_id"], count=2
            )
    return session_ids


class _Bursts:
    """Send requests IN_FLIGHT at a time from keep-alive clients, one per worker thread."""

    def __init__(self, base_url: str, server: psutil.Process) -> None:
        self._base_url = base_url
        self._server = server
        self._local = threading.local()
        self._clients: list[httpx.Client] = []
        self._pool = ThreadPoolExecutor(max_workers=IN_FLIGHT, thread_name_prefix="burst")

    def _client(self) -> httpx.Client:
        client = getattr(self._local, "client", None)
        if client is None:
            client = httpx.Client(
                base_url=self._base_url, headers=OWNER, trust_env=False, timeout=120
            )
            self._local.client = client
            self._clients.append(client)
        return client

    def _server_cpu_s(self) -> float:
        times = self._server.cpu_times()
        return times.user + times.system

    def run(self, requests: list[tuple[str, str, dict[str, Any]]]) -> dict[str, float]:
        """Send *requests*; return wall and server CPU per request, in ms."""

        def send(request: tuple[str, str, dict[str, Any]]) -> int:
            method, url, options = request
            return self._client().request(method, url, **options).status_code

        cpu_before, started = self._server_cpu_s(), time.monotonic()
        statuses = list(self._pool.map(send, requests))
        wall_s, cpu_s = time.monotonic() - started, self._server_cpu_s() - cpu_before
        failed = [status for status in statuses if status >= 300]
        assert not failed, f"{len(failed)} of {len(requests)} requests failed: {failed[:5]}"
        return {"wall_ms": wall_s * 1000 / len(requests), "cpu_ms": cpu_s * 1000 / len(requests)}

    def close(self) -> None:
        self._pool.shutdown(wait=True)
        for client in self._clients:
            client.close()


def _archive_requests(session_ids: list[str], archived: bool) -> list[tuple[str, str, dict]]:
    return [
        ("PATCH", f"/v1/sessions/{sid}", {"json": {"archived": archived}, "params": ARCHIVE_QUERY})
        for sid in session_ids
    ]


def _measure_batches(base_url: str, client: httpx.Client) -> list[dict[str, Any]]:
    archived = _seed(client, ARCHIVES_PER_BURST, "bulk")
    opened = _seed(client, 16, "opened")
    warm = _seed(client, 8, "warm", sub_agents_every=0)
    bursts = _Bursts(base_url, _server_process(base_url))
    archive = _archive_requests(archived, True)
    unarchive = _archive_requests(archived, False)
    control = [
        ("GET", f"/v1/sessions/{opened[index % len(opened)]}", {"params": OPEN_QUERY})
        for index in range(CONTROL_GETS_PER_BURST)
    ]
    health: list[tuple[str, str, dict]] = [("GET", "/health", {})] * HEALTH_PER_BURST
    runs: dict[str, list[tuple[str, str, dict]]] = {
        "archive": archive,
        "control": control,
        "health": health,
    }
    batches = []
    try:
        for session_id in warm:  # warm the process on sessions the batches don't use
            bursts.run(_archive_requests([session_id], True))
            bursts.run(_archive_requests([session_id], False))
        for batch in range(-WARMUP_BATCHES, BATCHES):
            # Alternate the order so drift and leftover work land on each burst alike.
            order = (
                ("archive", "control", "health")
                if batch % 2 == 0
                else ("control", "health", "archive")
            )
            row: dict[str, Any] = {"batch": batch, "load1": os.getloadavg()[0]}
            for kind in order:
                row[kind] = bursts.run(runs[kind])
                time.sleep(SETTLE_S)
            bursts.run(unarchive)
            time.sleep(SETTLE_S)
            if batch >= 0:
                batches.append(row)
    finally:
        bursts.close()
    return batches


def _median(batches: list[dict[str, Any]], value: Callable[[dict[str, Any]], float]) -> float:
    return statistics.median(value(row) for row in batches)


def _archive_sql(tmp_path: Path) -> tuple[float, float]:
    """Mean SQL statements and connection checkouts per archive, from the server's own traces."""
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            tmp_path / "traced-server", env={**SERVER_ENV, **collector.exporter_env()}
        ) as base_url,
        httpx.Client(base_url=base_url, headers=OWNER, trust_env=False, timeout=60) as client,
    ):
        sessions = _seed(client, 6, "traced")
        statements, connections = [], []
        for session_id in sessions:
            response, spans = collector.traced_request(
                client,
                "PATCH",
                f"/v1/sessions/{session_id}",
                route_span="PATCH /v1/sessions/{session_id}",
                json={"archived": True},
                params=ARCHIVE_QUERY,
            )
            assert response.status_code == 200, response.text
            assert response.json()["archived"] is True
            database = [span for span in spans if "db.system" in span["attributes"]]
            connections.append(sum(1 for span in database if span["name"] == "connect"))
            statements.append(len(database) - connections[-1])
            # A trace without database spans would pass the budgets with nothing measured.
            assert statements[-1] > 0 and connections[-1] > 0, (
                f"archive trace has no database spans ({len(spans)} spans)"
            )
            restored = client.patch(
                f"/v1/sessions/{session_id}", json={"archived": False}, params=ARCHIVE_QUERY
            )
            assert restored.status_code == 200, restored.text
        return statistics.fmean(statements[1:]), statistics.fmean(connections[1:])


@pytest.mark.timeout(900)
def test_bulk_archive_costs_about_what_opening_as_many_sessions_costs(
    tmp_path: Path, record_property: Callable[[str, object], None]
) -> None:
    measured: dict[str, Any] = {}
    latency_ratio: float | None = None  # measured only in the latency lane
    if _LATENCY_LANE:
        with (
            isolated_local_server(tmp_path / "server", env=SERVER_ENV) as base_url,
            httpx.Client(base_url=base_url, headers=OWNER, trust_env=False, timeout=120) as client,
        ):
            batches = _measure_batches(base_url, client)
        latency_ratio = _median(
            batches, lambda r: r["archive"]["wall_ms"] / r["control"]["wall_ms"]
        )
        cpu_ratio = _median(batches, lambda r: r["archive"]["cpu_ms"] / r["control"]["cpu_ms"])
        measured |= {
            "latency_ratio": round(latency_ratio, 4),
            "cpu_ratio": round(cpu_ratio, 4),
            "archive_wall_ms": round(_median(batches, lambda r: r["archive"]["wall_ms"]), 2),
            "archive_cpu_ms": round(_median(batches, lambda r: r["archive"]["cpu_ms"]), 2),
            "control_wall_ms": round(_median(batches, lambda r: r["control"]["wall_ms"]), 2),
            "control_cpu_ms": round(_median(batches, lambda r: r["control"]["cpu_ms"]), 2),
            "health_wall_ms": round(_median(batches, lambda r: r["health"]["wall_ms"]), 3),
            "latency_ratio_vs_health": round(
                _median(batches, lambda r: r["archive"]["wall_ms"] / r["health"]["wall_ms"]), 2
            ),
            "load1": [round(row["load1"], 1) for row in batches],
        }
    statements, connections = _archive_sql(tmp_path)
    measured["sql_statements_per_archive"] = round(statements, 2)
    measured["sql_connections_per_archive"] = round(connections, 2)
    for name, value in measured.items():
        record_property(name, value)
    print(f"bulk archive burst cost: {measured}")
    if latency_ratio is not None:
        assert latency_ratio <= ARCHIVE_TO_OPEN_LATENCY_BUDGET, (
            f"an archive took {latency_ratio:.2f}x the wall time of opening a session in the same "
            f"bursts (budget {ARCHIVE_TO_OPEN_LATENCY_BUDGET}); {measured}"
        )
    assert statements <= SQL_STATEMENTS_PER_ARCHIVE_BUDGET, measured
    assert connections <= SQL_CONNECTIONS_PER_ARCHIVE_BUDGET, measured
