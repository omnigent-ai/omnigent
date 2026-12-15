"""E2E: ``GET /v1/hosts?status=online`` pages a heavy user's live hosts in bounded calls.

``GET /v1/hosts`` returns every host row a user has ever connected, offline ones included.
Users who launch many short-lived hosts accumulate thousands to tens of thousands of rows, and
every list call reads, converts and serializes all of them. Pickers that only need live hosts
pass ``?status=online``, which pages through the live hosts newest first, at most ``limit``
per call, with ``next_cursor`` continuing the walk.

This boots a real ``omnigent server`` (``isolated_local_server``) and seeds its database with
one user's stored rows: offline hosts (some sandbox-backed), stale ``online`` rows left behind
by hosts that crashed without disconnecting, and 150 hosts connected through the real store's
connect path, more than one page holds. It checks that walking the pages returns exactly the
live hosts, entry for entry as the default list reports them, and that the default list still
returns every row in its unchanged shape.

The latency budget is a constant, identical on every branch. Wall-clock asserts are
noise-prone on shared CI runners, so the module runs only with ``OMNIGENT_LATENCY_BUDGETS=1``,
set by hand on a quiet machine (no CI lane sets it). The store and route tests cover the same
results in CI::

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \
        tests/benchmarks/test_host_list_online_page_latency.py -q -s
"""

from __future__ import annotations

import json
import os
import statistics
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine, insert

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, SqlHost
from omnigent.db.enum_codecs import encode_host_status
from omnigent.harness_availability import HarnessAvailability
from omnigent.stores.host_store import HostStore
from tests._helpers.live_server import isolated_local_server

pytestmark = [
    pytest.mark.timeout(600),
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
        reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
    ),
]

USER = "heavy.hosts@example.test"
HEADERS = {"X-Forwarded-Email": USER}
LIVE_HOSTS = 150
PAGE_LIMIT = 100
# Rows a crashed host leaves behind: still ``online`` in the table but long unseen.
STALE_ONLINE_HOSTS = 50
HARNESSES: dict[str, HarnessAvailability] = {"claude-sdk": True, "codex": False}
WARMUP = 3
REPEATS = 21
# Guards the walk against a cursor that never ends.
MAX_PAGES = 10
# Median wall time to walk every ``?status=online`` page (150 live hosts, two pages). Set from
# matched runs on a shared 32-core host: the indexed, paged walk took a median 7.5 ms at both
# 3,000 and 45,000 stored offline rows; a server that ignores the filter and returns every row
# took a median 55 ms (min 50 ms) at 3,000 rows and about 1 s at 45,000. 25 ms sits between.
ONLINE_WALK_BUDGET_MS = 25.0

Seeded = tuple[httpx.Client, int, set[str], Callable[[], None]]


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
                conn.execute(insert(SqlHost), rows[start : start + 5000])
    finally:
        engine.dispose()


@pytest.fixture(scope="module", params=[3000, 45000], ids=lambda n: f"{n}-offline")
def seeded_server(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Seeded]:
    """
    Boot a real server whose database holds one heavy user's stored hosts.

    :returns: A client authenticated as USER, the offline row count, the live host ids, and a
        callable that heartbeats every live host the way its tunnel's ping loop does.
    """
    offline: int = request.param
    run = tmp_path_factory.mktemp(f"hosts-{offline}")
    with isolated_local_server(run, env={"OMNIGENT_LOCAL_SINGLE_USER": None}) as base_url:
        db = run / "chat.db"
        _seed_stored_rows(db, offline)
        store = HostStore(f"sqlite:///{db}")
        live_ids = {
            store.upsert_on_connect(
                uuid.uuid4().hex, f"live-{i:03d}", USER, configured_harnesses=HARNESSES
            ).host_id
            for i in range(LIVE_HOSTS)
        }

        def heartbeat_live_hosts() -> None:
            for host_id in live_ids:
                store.heartbeat(host_id)

        with httpx.Client(
            base_url=base_url, headers=HEADERS, timeout=120.0, trust_env=False
        ) as client:
            yield client, offline, live_ids, heartbeat_live_hosts


def _walk_online_pages(client: httpx.Client) -> list[list[dict[str, Any]]]:
    """
    Follow ``next_cursor`` through every ``?status=online`` page.

    :returns: Each page's host entries, in walk order.
    """
    pages: list[list[dict[str, Any]]] = []
    params: dict[str, Any] = {"status": "online", "limit": PAGE_LIMIT}
    for _ in range(MAX_PAGES):
        resp = client.get("/v1/hosts", params=params)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        pages.append(body["hosts"])
        cursor = body.get("next_cursor")
        if cursor is None:
            return pages
        params = {**params, "cursor": cursor}
    raise AssertionError(f"?status=online did not finish within {MAX_PAGES} pages")


def test_status_online_walk_returns_live_hosts_within_budget(seeded_server: Seeded) -> None:
    """The walk returns exactly the live hosts, a page at a time, with a median wall time under
    ONLINE_WALK_BUDGET_MS; the default list is unchanged."""
    client, offline, live_ids, heartbeat_live_hosts = seeded_server
    heartbeat_live_hosts()

    pages = _walk_online_pages(client)
    every = client.get("/v1/hosts")

    page_sizes = [len(page) for page in pages]
    assert all(size <= PAGE_LIMIT for size in page_sizes), (
        f"?status=online&limit={PAGE_LIMIT} returned pages of {page_sizes} hosts"
    )
    walked_hosts = [host for page in pages for host in page]
    walked_ids = [h["host_id"] for h in walked_hosts]
    assert len(walked_ids) == len(set(walked_ids)), "a host appeared on two pages"
    assert set(walked_ids) == live_ids, (
        f"the walk returned {len(walked_ids)} hosts, expected the {LIVE_HOSTS} live ones"
    )
    assert every.status_code == 200, every.text
    assert set(every.json()) == {"hosts"}, "the default list's response shape changed"
    every_hosts = every.json()["hosts"]
    assert len(every_hosts) == offline + STALE_ONLINE_HOSTS + LIVE_HOSTS
    assert sum(h["status"] == "online" for h in every_hosts) == LIVE_HOSTS
    # Same entries as the default list reports for the live hosts.
    by_id = {h["host_id"]: h for h in every_hosts}
    assert walked_hosts == [by_id[host_id] for host_id in walked_ids]

    heartbeat_live_hosts()
    for _ in range(WARMUP):
        _walk_online_pages(client)
    samples_ms = []
    for _ in range(REPEATS):
        started = time.perf_counter()
        pages = _walk_online_pages(client)
        samples_ms.append((time.perf_counter() - started) * 1000)
    walked = {h["host_id"] for page in pages for h in page}
    samples_ms.sort()
    median = statistics.median(samples_ms)
    print(
        json.dumps(
            {
                "offline_rows": offline,
                "pages": len(pages),
                "returned": len(walked),
                "median_ms": round(median, 2),
                "p90_ms": round(samples_ms[int(0.9 * (len(samples_ms) - 1))], 2),
                "min_ms": round(samples_ms[0], 2),
                "max_ms": round(samples_ms[-1], 2),
                "stdev_ms": round(statistics.pstdev(samples_ms), 2),
                "samples_ms": [round(s, 2) for s in samples_ms],
            }
        )
    )
    assert walked == live_ids, "the timed walk returned a different set of hosts"
    assert median <= ONLINE_WALK_BUDGET_MS, (
        f"walking GET /v1/hosts?status=online took a median {median:.1f} ms with {offline} "
        f"stored offline hosts (budget {ONLINE_WALK_BUDGET_MS} ms) over {len(pages)} page(s) "
        f"returning {len(walked)} hosts for {len(live_ids)} live ones"
    )
