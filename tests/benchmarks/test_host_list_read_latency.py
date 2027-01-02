"""E2E: ``GET /v1/hosts`` stays within budget for a user with tens of thousands of stored hosts.

``GET /v1/hosts`` returns every host row a user has ever connected, offline ones included.
Users who launch many short-lived hosts accumulate tens of thousands of rows, and every list
call reads, converts and serializes all of them, so the per-row cost of the store read sets
the latency of every host picker load for those users.

This boots a real ``omnigent server`` (``isolated_local_server``) and seeds its database with
one user's stored rows: 45,000 offline hosts (a third sandbox-backed, timestamps spread over
90 days), 50 stale ``online`` rows left behind by hosts that crashed without disconnecting,
and 150 hosts connected through the real store's connect path. It checks that the list
returns every row with the right liveness, then holds the median list call to a budget.

The latency budget is a constant, identical on every branch. Wall-clock asserts are
noise-prone on shared CI runners, so the budget test runs only with
``OMNIGENT_LATENCY_BUDGETS=1``, set by hand on a quiet machine (no CI lane sets it)::

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \
        tests/benchmarks/test_host_list_read_latency.py -q -s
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
OFFLINE_HOSTS = 45_000
# Rows a crashed host leaves behind: still ``online`` in the table but long unseen.
STALE_ONLINE_HOSTS = 50
LIVE_HOSTS = 150
HARNESSES = {"claude-sdk": True, "codex": False}
WARMUP = 3
REPEATS = 15
# Median of ``GET /v1/hosts`` over REPEATS calls with 45,200 stored rows. Set from matched runs
# on a shared 32-core host (load 29-64): a server whose store hydrates ORM instances took a
# median of at least 916 ms; one that reads the columns with a Core select took at most 530 ms.
# 700 ms sits between the two.
LIST_BUDGET_MS = 700.0


def _seed_stored_rows(db: Path) -> None:
    """
    Insert USER's offline and stale-online rows straight into the server's ``hosts`` table.

    :param db: The server's SQLite database file.
    """
    now = int(time.time())
    harnesses = json.dumps(HARNESSES)
    rows = []
    for i in range(OFFLINE_HOSTS + STALE_ONLINE_HOSTS):
        stale = i >= OFFLINE_HOSTS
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
    return {
        store.upsert_on_connect(
            uuid.uuid4().hex, f"live-{i:03d}", USER, configured_harnesses=HARNESSES
        ).host_id
        for i in range(LIVE_HOSTS)
    }


@pytest.fixture(scope="module")
def seeded_server(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[httpx.Client, set[str]]]:
    """
    Boot a real server whose database holds one heavy user's stored hosts.

    :returns: A client authenticated as USER, and the live host ids.
    """
    run = tmp_path_factory.mktemp("hosts")
    with isolated_local_server(run, env={"OMNIGENT_LOCAL_SINGLE_USER": None}) as base_url:
        _seed_stored_rows(run / "chat.db")
        with httpx.Client(
            base_url=base_url, headers=HEADERS, timeout=120.0, trust_env=False
        ) as client:
            # Connect last, so the live rows stay inside the liveness window for the module.
            yield client, _connect_live_hosts(run / "chat.db")


def test_list_returns_every_stored_host(seeded_server: tuple[httpx.Client, set[str]]) -> None:
    """The list holds every stored row; exactly the connected hosts read online."""
    client, live_ids = seeded_server

    resp = client.get("/v1/hosts")

    assert resp.status_code == 200, resp.text
    hosts = resp.json()["hosts"]
    assert len(hosts) == OFFLINE_HOSTS + STALE_ONLINE_HOSTS + LIVE_HOSTS
    assert len({h["host_id"] for h in hosts}) == len(hosts)
    assert {h["host_id"] for h in hosts if h["status"] == "online"} == live_ids
    assert all(h["owner"] == USER and h["configured_harnesses"] == HARNESSES for h in hosts)
    assert sum(h["sandbox_provider"] == "modal" for h in hosts) == len(
        range(0, OFFLINE_HOSTS + STALE_ONLINE_HOSTS, 3)
    )


@pytest.mark.skipif(
    os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
    reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
)
def test_list_meets_latency_budget(seeded_server: tuple[httpx.Client, set[str]]) -> None:
    """The median list call stays under LIST_BUDGET_MS."""
    client, _live_ids = seeded_server
    for _ in range(WARMUP):
        client.get("/v1/hosts").raise_for_status()
    samples_ms = []
    for _ in range(REPEATS):
        started = time.perf_counter()
        resp = client.get("/v1/hosts")
        samples_ms.append((time.perf_counter() - started) * 1000)
        resp.raise_for_status()
    returned = len(resp.json()["hosts"])
    median = statistics.median(samples_ms)
    print(
        json.dumps(
            {
                "stored_rows": OFFLINE_HOSTS + STALE_ONLINE_HOSTS + LIVE_HOSTS,
                "returned": returned,
                "bytes": len(resp.content),
                "median_ms": round(median, 2),
                "min_ms": round(min(samples_ms), 2),
                "max_ms": round(max(samples_ms), 2),
                "stdev_ms": round(statistics.pstdev(samples_ms), 2),
            }
        )
    )
    assert median <= LIST_BUDGET_MS, (
        f"GET /v1/hosts took a median {median:.1f} ms for {returned} stored hosts "
        f"(budget {LIST_BUDGET_MS} ms)"
    )
