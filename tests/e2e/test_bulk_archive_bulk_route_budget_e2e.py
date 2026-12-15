"""E2E budget: archiving many sessions costs the server no more than the bulk route allows.

This measures the server's cost per archived session for a batch archive through the
public API. When the server has ``POST /v1/sessions/bulk-update``, the batch goes in chunks
of up to 100 items, one request per chunk. When the server answers 404 or 405 to that route
(an older server), each session gets its own ``PATCH /v1/sessions/{id}``.

This test starts a real server, creates ``N_SESSIONS`` Claude Code sessions as the owner,
and archives them all through whichever path the server offers. Every request is traced
in its own trace, so the SQL statements and connection checkouts of each archive are
counted from the server's own OpenTelemetry spans. Then it asserts one fixed per-session
budget and checks that every session ends archived, that a fresh GET agrees, and (on the
bulk route) that each item's ``updated_at`` equals the GET's.

The budget is the same for both paths and is not per-branch: on a server without the bulk
route the fallback's per-session cost must exceed it, and on a server with the route the
bulk path's cost must fit under it.

Measured (single server per run, traced requests, ``N_SESSIONS`` sessions, OSS SQLite):

* fallback, one PATCH per session: 55.0 SQL statements and 13.0 connection checkouts per session;
* bulk route, chunks of 100: 41.0 SQL statements and 9.0 connection checkouts per session,
  including each item's closing access check.

The counts are deterministic: repeated runs per path gave identical numbers.

Budget: 44 statements and 10 checkouts per session. The bulk route fits with about a tenth
of headroom on each count, and the fallback exceeds each budget by about a quarter.

Server CPU per session is recorded but not asserted. The traced requests add export work,
and the bulk path's single large trace is not comparable with the fallback's many small ones.

No turn runs, so no LLM credentials are needed::

    .venv/bin/python -m pytest tests/e2e/test_bulk_archive_bulk_route_budget_e2e.py -v
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx
import psutil

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.otlp import OtlpTraceCollector

OWNER = {"X-Forwarded-Email": "alice@example.test"}
N_SESSIONS = 120
CHUNK = 100  # the web's bulk-archive chunk, and the route's per-request limit
BULK_PATH = "/v1/sessions/bulk-update"
BULK_ROUTE_SPAN = "POST /v1/sessions/bulk-update"
PATCH_ROUTE_SPAN = "PATCH /v1/sessions/{session_id}"
ARCHIVE_QUERY = {"include_usage": "false"}
SERVER_ENV = {
    "OMNIGENT_LOCAL_SINGLE_USER": "0",
    # Read grants on every request, as for sessions nobody touched in the last few seconds.
    "OMNIGENT_ACL_RESOLVE_CACHE_TTL_S": "0",
}

# One budget for both paths, between their measured per-session counts (see the docstring).
SQL_STATEMENTS_PER_SESSION_BUDGET = 44
SQL_CHECKOUTS_PER_SESSION_BUDGET = 10


def _server_process(base_url: str) -> psutil.Process:
    port = base_url.rsplit(":", 1)[1]
    for process in psutil.process_iter(["cmdline"]):
        cmdline = process.info["cmdline"] or []
        if "server" in cmdline and "--port" in cmdline and port in cmdline:
            return process
    raise AssertionError(f"no server process listens on port {port}")


def _chunks(items: list[str], size: int) -> Iterable[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _db_spans(spans: list[dict[str, Any]]) -> tuple[int, int]:
    """Return ``(statements, checkouts)`` among a trace's database spans."""
    database = [span for span in spans if "db.system" in span["attributes"]]
    checkouts = sum(1 for span in database if span["name"] == "connect")
    return len(database) - checkouts, checkouts


def _probe_bulk_route(client: httpx.Client) -> int:
    """Send the bulk route zero items (no writes on any server); return the status."""
    return client.post(BULK_PATH, json={"items": []}, headers=OWNER).status_code


def _archive_bulk(
    collector: OtlpTraceCollector, client: httpx.Client, session_ids: list[str]
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Archive through the bulk route; return the spans and each session's result."""
    spans: list[dict[str, Any]] = []
    results_by_id: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(session_ids, CHUNK):
        body = {"items": [{"session_id": sid, "archived": True} for sid in chunk]}
        response, chunk_spans = collector.traced_request(
            client, "POST", BULK_PATH, route_span=BULK_ROUTE_SPAN, json=body, headers=OWNER
        )
        assert response.status_code == 200, response.text
        results = response.json()["results"]
        assert [r["session_id"] for r in results] == chunk, "results must follow request order"
        assert all(r["status"] == 200 for r in results), results
        results_by_id.update((r["session_id"], r) for r in results)
        spans += chunk_spans
    return spans, results_by_id


def _archive_one_by_one(
    collector: OtlpTraceCollector, client: httpx.Client, session_ids: list[str]
) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    for session_id in session_ids:
        response, one_spans = collector.traced_request(
            client,
            "PATCH",
            f"/v1/sessions/{session_id}",
            route_span=PATCH_ROUTE_SPAN,
            json={"archived": True},
            params=ARCHIVE_QUERY,
            headers=OWNER,
        )
        assert response.status_code == 200, response.text
        assert response.json()["archived"] is True
        spans += one_spans
    return spans


def test_archiving_many_sessions_fits_the_per_session_sql_budget(
    tmp_path: Path, record_property: Callable[[str, object], None]
) -> None:
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            tmp_path / "server", env={**SERVER_ENV, **collector.exporter_env()}
        ) as base_url,
        httpx.Client(base_url=base_url, headers=OWNER, trust_env=False, timeout=120) as client,
    ):
        session_ids = [
            str(
                create_native_session(
                    client,
                    base_url,
                    harness="claude",
                    metadata={"title": f"bulk budget {index}"},
                )["session_id"]
            )
            for index in range(N_SESSIONS)
        ]
        server = _server_process(base_url)
        probe_status = _probe_bulk_route(client)
        absent = probe_status in (404, 405)
        cpu_before = server.cpu_times()
        bulk_results: dict[str, dict[str, Any]] = {}
        if absent:
            spans = _archive_one_by_one(collector, client, session_ids)
            route = "per-session PATCH"
        else:
            spans, bulk_results = _archive_bulk(collector, client, session_ids)
            route = "bulk-update"
        cpu_after = server.cpu_times()

        # Every session ends archived, and a fresh GET agrees, including each bulk
        # result's updated_at.
        for session_id in session_ids:
            snap = client.get(f"/v1/sessions/{session_id}", headers=OWNER)
            assert snap.status_code == 200, snap.text
            assert snap.json()["archived"] is True, f"{session_id} did not end archived"
            if bulk_results:
                assert bulk_results[session_id]["updated_at"] == snap.json()["updated_at"], (
                    f"{session_id}: bulk result {bulk_results[session_id]} vs GET {snap.json()}"
                )

        statements, checkouts = _db_spans(spans)
        per_statements = statements / N_SESSIONS
        per_checkouts = checkouts / N_SESSIONS
        cpu_ms = (
            ((cpu_after.user - cpu_before.user) + (cpu_after.system - cpu_before.system))
            * 1000
            / N_SESSIONS
        )

    measured = {
        "route": route,
        "bulk_probe_status": probe_status,
        "sessions": N_SESSIONS,
        "sql_statements_per_session": round(per_statements, 2),
        "sql_checkouts_per_session": round(per_checkouts, 2),
        "server_cpu_ms_per_session_traced": round(cpu_ms, 2),
    }
    for name, value in measured.items():
        record_property(name, value)
    print(f"bulk archive budget: {measured}")
    # Missing telemetry must fail the test, not satisfy the upper bounds.
    assert statements > 0 and checkouts > 0, f"no SQL spans were recorded; {measured}"
    assert per_statements <= SQL_STATEMENTS_PER_SESSION_BUDGET, (
        f"{per_statements:.1f} SQL statements per archived session (budget "
        f"{SQL_STATEMENTS_PER_SESSION_BUDGET}); {measured}"
    )
    assert per_checkouts <= SQL_CHECKOUTS_PER_SESSION_BUDGET, (
        f"{per_checkouts:.1f} connection checkouts per archived session (budget "
        f"{SQL_CHECKOUTS_PER_SESSION_BUDGET}); {measured}"
    )
