"""E2E: many people opening a board's KPI Summary don't stall everyone else's requests.

The Factory Summary tab, every role row in the Team dialog and the agents'
``kpi_values_get`` tool read ``GET /v1/projects/{id}/kpis/values``. Its ticket
metrics replay the lifetime history of every ticket on the board. Reading that
history with its own database session and query for each ticket costs seconds of
GIL-held CPU on a board with 1,500 tickets, and sixteen people opening Summary
together hold every other request on the server behind them.

The server is real, on SQLite, with the factory on, and nothing is slowed. Through
the API the test seeds a 1,500-ticket board, moves a third of the tickets through
review to done (some sent back once first) and sets ticket KPIs. A first KPI read
checks every ticket's history was readable. A comment then moves the board on, so
the timed reads start cold: four rounds of sixteen KPI reads go out together, each
round after a new comment, while an
out-of-process probe, another person browsing the board, GETs the board's first
50-card ticket page every 25 ms. Every probe call that overlaps the reads must
answer within the limit, every read must finish within its own limit, and every
read must return the values the first read did.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_factory_kpi_values_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import repeat
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ProbeWindow, assert_responsive, out_of_process_probe

pytestmark = [
    pytest.mark.min_server_version("0.26.0"),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX server process"),
]

TICKETS = 1_500
SHIPPED_EVERY = 3
REWORKED_EVERY = 5
READERS = 16
# Each round is one cold burst of READERS reads. The reads now finish in about half a second,
# so one burst alone leaves the probe too short a window to sample; rounds lengthen it.
TIMED_ROUNDS = 4
SEED_WORKERS = 8
KPIS = [
    {"name": name, "metric": metric, "direction": direction, "target": target, "why": "Pace"}
    for name, metric, direction, target in [
        ("Shipped", "tickets_shipped", "at_least", 5),
        ("Rework", "rework_tickets", "at_most", 2),
        ("Time to merged", "time_to_merged_median_hours", "at_most", 24),
    ]
]
# A 50-card ticket page answers in tens of milliseconds while the reads run. Replaying the
# board's history one ticket at a time holds it for over a second.
_MAX_PROBE_LATENCY_S = 0.5
# Overlapping Summary reads finish in about half a second now. One history read per ticket,
# repeated for every reader, takes far longer.
_MAX_READ_S = 8.0
_MIN_PROBE_CALLS = 5


def _ok(response: httpx.Response) -> Any:
    assert response.status_code in (200, 201), (response.request.url, response.text[:500])
    return response.json()


def _seed_board(base_url: str, host: Host, workspace: Path) -> tuple[str, list[str]]:
    """Create the project, its tickets, their stage moves and its KPIs; return the ids."""
    with httpx.Client(base_url=base_url, timeout=120, trust_env=False) as client:
        project_id = _ok(
            client.post(
                "/v1/projects",
                json={
                    "name": "KPI board",
                    "factory_enabled": True,
                    "config": {"host_id": host.host_id, "workspace": str(workspace)},
                },
            )
        )["id"]
        _ok(client.put(f"/v1/projects/{project_id}/factory", json={"enabled": True}))
    tickets = f"/v1/projects/{project_id}/tickets"
    local = threading.local()

    def client() -> httpx.Client:
        if not hasattr(local, "client"):
            local.client = httpx.Client(base_url=base_url, timeout=120, trust_env=False)
        return local.client

    def create(index: int) -> str:
        ticket_id = _ok(client().post(tickets, json={"title": f"Ticket {index}"}))["id"]
        if index % SHIPPED_EVERY == 0:
            moves = ["in_progress", "review"]
            if index % REWORKED_EVERY == 0:
                moves += ["in_progress", "review"]
            for stage in [*moves, "done"]:
                _ok(client().patch(f"{tickets}/{ticket_id}", json={"stage_id": stage}))
        return ticket_id

    with ThreadPoolExecutor(SEED_WORKERS) as pool:
        ids = list(pool.map(create, range(TICKETS)))
    with httpx.Client(base_url=base_url, timeout=120, trust_env=False) as setup:
        _ok(setup.put(f"/v1/projects/{project_id}/kpis", json={"kpis": KPIS}))
    return project_id, ids


def _values(body: dict[str, Any]) -> list[tuple[str, Any, str]]:
    return [(row["metric"], row["value"], row["status"]) for row in body["kpis"]]


def test_concurrent_kpi_reads_on_a_large_board_keep_other_requests_fast(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with (
        isolated_local_server(tmp_path / "server", env={"OMNIGENT_FEATURES": "factory"}) as base,
        isolated_host(tmp_path / "host", base) as host,
    ):
        with httpx.Client(base_url=base, timeout=60, trust_env=False) as client:
            host.wait_online(client, timeout=180)
        started_seed = time.monotonic()
        project_id, ids = _seed_board(base, host, workspace)
        seeded_s = time.monotonic() - started_seed
        values = f"/v1/projects/{project_id}/kpis/values"
        with httpx.Client(base_url=base, timeout=300, trust_env=False) as client:
            first = _ok(client.get(values, params={"days": 30}))
            assert first["partial"] is False, first
            assert {row["metric"] for row in first["kpis"]} == {kpi["metric"] for kpi in KPIS}
            assert all(row["status"] != "unavailable" for row in first["kpis"]), first
            # A new event moves the board on, so the timed reads replay its history again.
            _ok(
                client.post(
                    f"/v1/projects/{project_id}/tickets/{ids[1]}/comments",
                    json={"text": "One more note before the Summary opens."},
                )
            )

        def read_values(start_together: threading.Barrier, _: int) -> tuple[httpx.Response, float]:
            with httpx.Client(base_url=base, timeout=300, trust_env=False) as own:
                start_together.wait()
                began = time.monotonic()
                response = own.get(values, params={"days": 30})
                return response, time.monotonic() - began

        # The probe sends only the path; the default ticket page holds 50 cards.
        board = f"{base}/v1/projects/{project_id}/tickets"
        reads: list[tuple[httpx.Response, float]] = []
        with (
            out_of_process_probe(board, tmp_path / "board-probe.jsonl") as samples,
            httpx.Client(base_url=base, timeout=120, trust_env=False) as poster,
        ):
            started = time.monotonic()
            for round_index in range(TIMED_ROUNDS):
                if round_index:
                    # Each round starts cold, as the first did: a new event moves the history on.
                    _ok(
                        poster.post(
                            f"/v1/projects/{project_id}/tickets/{ids[round_index + 1]}/comments",
                            json={"text": f"Note {round_index} before the Summary opens."},
                        )
                    )
                start_together = threading.Barrier(READERS)
                with ThreadPoolExecutor(READERS) as pool:
                    reads.extend(
                        pool.map(read_values, repeat(start_together, READERS), range(READERS))
                    )
            ended = time.monotonic()
        window = ProbeWindow(
            "another person's board page while KPI Summary reads run",
            started,
            ended,
            tuple(s for s in samples if s.started <= ended and s.finished >= started),
        )

    print(
        json.dumps(
            {
                "tickets": TICKETS,
                "seed_s": round(seeded_s, 1),
                "readers": READERS,
                "reads_s": round(ended - started, 3),
                "slowest_read_s": round(max(took for _, took in reads), 3),
            }
            | window.as_dict()
        )
    )
    problems = [
        f"KPI read {index}: HTTP {response.status_code} {response.text[:300]}"
        for index, (response, _) in enumerate(reads, start=1)
        if response.status_code != 200 or _values(response.json()) != _values(first)
    ]
    slowest = max(took for _, took in reads)
    if slowest > _MAX_READ_S:
        problems.append(
            f"the slowest of {READERS * TIMED_ROUNDS} KPI reads took {slowest:.1f}s "
            f"(limit {_MAX_READ_S}s)"
        )
    try:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    except AssertionError as stalled:
        problems.append(str(stalled))
    assert not problems, "\n\n".join(problems)
