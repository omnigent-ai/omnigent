"""E2E: ``GET /v1/hosts?status=online`` stays fast for a user with many stored hosts.

``GET /v1/hosts`` returns every host row a user has ever connected, offline ones included.
Users who launch many short-lived hosts accumulate thousands to tens of thousands of rows,
and every list call reads, converts and serializes all of them. Pickers that only need live
hosts can pass ``?status=online``, which filters in the database.

This boots a real ``omnigent server`` (``isolated_local_server``) and seeds its database with
one user's stored rows: offline hosts (some sandbox-backed), stale ``online`` rows left behind
by hosts that crashed without disconnecting, and 150 hosts connected through the real store's
connect path. It checks that the filtered list returns exactly the live hosts, entry for entry
as the default list reports them, and that the default list still returns every row.

The latency budget is a constant, identical on every branch. Wall-clock asserts are
noise-prone on shared CI runners, so the budget test runs only with
``OMNIGENT_LATENCY_BUDGETS=1``, set by hand on a quiet machine (no CI lane sets it)::

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \
        tests/benchmarks/test_host_list_online_filter_latency.py -q -s
"""

from __future__ import annotations

import json
import os
import statistics
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, insert

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, SqlHost
from omnigent.db.enum_codecs import encode_host_status
from omnigent.stores.host_store import HostStore
from tests._helpers.live_server import isolated_local_server

pytestmark = pytest.mark.timeout(600)

USER = "heavy.hosts@example.test"
HEADERS = {"X-Forwarded-Email": USER}
LIVE_HOSTS = 150
# Rows a crashed host leaves behind: still ``online`` in the table but long unseen.
STALE_ONLINE_HOSTS = 50
HARNESSES = {"claude-sdk": True, "codex": False}
WARMUP = 3
REPEATS = 15
# Median of ``GET /v1/hosts?status=online`` over REPEATS calls. Set from matched runs on a
# shared 32-core host: with the filter applied in the database the call took at most 11 ms at
# 3,000 and 45,000 stored offline rows; a server that ignores the filter and returns every row
# took at least 46 ms at 3,000 rows and about 1 s at 45,000. 30 ms sits between the two.
FILTERED_LIST_BUDGET_MS = 30.0


def _seed_stored_rows(db: Path, offline: int) -> None:
    """
    Insert *offline* offline rows and the stale-online rows for USER.

    Rows go straight into the server's ``hosts`` table, the way they sit after months of use:
    timestamps spread over the past 90 days, a share of them sandbox-backed.

    :param db: The server's SQLite database file.
    :param offline: Number of offline rows, e.g. ``45000``.
    """
    now = int(time.time())
    harnesses = json.dumps(HARNESSES)
    rows = []
    for i in range(offline + STALE_ONLINE_HOSTS):
        stale = i >= offline
        seen = now - 3600 - (i * 7919) % (90 * 86400)
        rows.append(
            {
                "workspace_id": DEFAULT_WORKSPACE_ID,
                "host_id": uuid.uuid4().hex,
                "user_id": USER,
                "name": f"{'crashed' if stale else 'old'}-{i:06d}",
                "status": encode_host_status("online" if stale else "offline"),
                "created_at": seen - 600,
                "updated_at": seen,
                "sandbox_provider": "modal" if i % 3 == 0 else None,
                "configured_harnesses": harnesses,
            }
        )
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            for start in range(0, len(rows), 5000):
                conn.execute(insert(SqlHost.__table__), rows[start : start + 5000])
    finally:
        engine.dispose()


def _connect_live_hosts(db: Path) -> set[str]:
    """
    Register LIVE_HOSTS hosts for USER through the store's connect path.

    :param db: The server's SQLite database file.
    :returns: The live hosts' ids.
    """
    store = HostStore(f"sqlite:///{db}")
    ids = set()
    for i in range(LIVE_HOSTS):
        host = store.upsert_on_connect(
            uuid.uuid4().hex, f"live-{i:03d}", USER, configured_harnesses=HARNESSES
        )
        ids.add(host.host_id)
    return ids


@pytest.fixture(scope="module", params=[3000, 45000], ids=lambda n: f"{n}-offline")
def seeded_server(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[httpx.Client, int, set[str]]]:
    """
    Boot a real server whose database holds one heavy user's stored hosts.

    :returns: A client authenticated as USER, the offline row count, and the live host ids.
    """
    offline: int = request.param
    run = tmp_path_factory.mktemp(f"hosts-{offline}")
    with isolated_local_server(run, env={"OMNIGENT_LOCAL_SINGLE_USER": None}) as base_url:
        _seed_stored_rows(run / "chat.db", offline)
        with httpx.Client(
            base_url=base_url, headers=HEADERS, timeout=120.0, trust_env=False
        ) as client:
            # Connect last, so the live rows stay inside the liveness window for the module.
            yield client, offline, _connect_live_hosts(run / "chat.db")


def test_status_online_returns_exactly_the_live_hosts(
    seeded_server: tuple[httpx.Client, int, set[str]],
) -> None:
    """The filtered list holds only live hosts; the default list still holds every row."""
    client, offline, live_ids = seeded_server

    filtered = client.get("/v1/hosts", params={"status": "online"})
    every = client.get("/v1/hosts")

    assert filtered.status_code == 200, filtered.text
    assert every.status_code == 200, every.text
    filtered_hosts = filtered.json()["hosts"]
    every_hosts = every.json()["hosts"]
    assert len(every_hosts) == offline + STALE_ONLINE_HOSTS + LIVE_HOSTS
    assert sum(h["status"] == "online" for h in every_hosts) == LIVE_HOSTS
    assert {h["host_id"] for h in filtered_hosts} == live_ids, (
        f"?status=online returned {len(filtered_hosts)} hosts, expected the {LIVE_HOSTS} live ones"
    )
    # Same entries as the default list reports for the live hosts. Compared by id: hosts
    # that connected in the same second tie on updated_at, and SQL leaves tie order open.
    by_id = sorted(filtered_hosts, key=lambda h: h["host_id"])
    assert by_id == sorted(
        (h for h in every_hosts if h["host_id"] in live_ids), key=lambda h: h["host_id"]
    )


@pytest.mark.skipif(
    os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
    reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
)
def test_status_online_list_meets_latency_budget(
    seeded_server: tuple[httpx.Client, int, set[str]],
) -> None:
    """The median filtered list call stays under FILTERED_LIST_BUDGET_MS."""
    client, offline, live_ids = seeded_server
    for _ in range(WARMUP):
        client.get("/v1/hosts", params={"status": "online"}).raise_for_status()
    samples_ms = []
    for _ in range(REPEATS):
        started = time.perf_counter()
        resp = client.get("/v1/hosts", params={"status": "online"})
        samples_ms.append((time.perf_counter() - started) * 1000)
        resp.raise_for_status()
    returned = len(resp.json()["hosts"])
    median = statistics.median(samples_ms)
    print(
        json.dumps(
            {
                "offline_rows": offline,
                "returned": returned,
                "bytes": len(resp.content),
                "median_ms": round(median, 2),
                "min_ms": round(min(samples_ms), 2),
                "max_ms": round(max(samples_ms), 2),
                "stdev_ms": round(statistics.pstdev(samples_ms), 2),
            }
        )
    )
    assert median <= FILTERED_LIST_BUDGET_MS, (
        f"GET /v1/hosts?status=online took a median {median:.1f} ms with {offline} stored "
        f"offline hosts (budget {FILTERED_LIST_BUDGET_MS} ms); it returned {returned} hosts "
        f"for {len(live_ids)} live ones"
    )
