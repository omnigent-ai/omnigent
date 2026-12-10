"""E2E server-CPU budget: serving a 1000-item ``GET /v1/sessions/{id}/items`` page.

Native-harness resumes and API clients page a session's history up to 1000 items at a
time. Every item on such a page is read from the database and turned into the flat API
shape, so the server's CPU per page grows with what it builds per item along the way.

This boots a real ``omnigent server`` on SQLite, seeds one session through the public
events API with items shaped like a tool-heavy native transcript (a user turn, a
reasoning summary, one to six tool calls with their outputs and an assistant reply per
turn, plus the occasional slash command, terminal command, routing decision, error and
compaction), then fetches the oldest 1000 items repeatedly. Server CPU per page is the
``utime + stime`` of every server thread (and any child process) from ``/proc``, net of
the server's idle CPU over the same wall time.

Correctness always runs: pages must be byte-identical to the page computed in the test
process from the server's own database rows through the entity path (``parse_item_data``
-> ``ConversationItem`` -> ``to_api_dict``), rendered as the route's JSON response. The
CPU run checks every page it measures the same way.

The CPU budget is a constant, identical on every branch. CPU time depends on the
machine, so the budget assertion runs only with ``OMNIGENT_CPU_BUDGETS=1``:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \
        tests/e2e/test_items_page_server_cpu_e2e.py -q -s
"""

from __future__ import annotations

import json
import math
import os
import random
import statistics
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.encoders import jsonable_encoder
from sqlalchemy import asc, create_engine, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationItem
from omnigent.server.schemas import PaginatedList
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import _to_item
from tests._helpers.cpu_budget import (
    idle_cpu_rate,
    measure_cpu,
    requires_cpu_budgets,
    server_pid,
)
from tests._helpers.live_server import isolated_local_server

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="reads /proc/<pid>/stat for server CPU accounting",
)

SEEDED_ITEMS = 1200
PAGE_ITEMS = 1000
PAGE_QUERY = {"limit": PAGE_ITEMS, "order": "asc"}
WARMUP_PAGES = 5
BATCHES = 7
PAGES_PER_BATCH = 10
IDLE_WINDOW_S = 2.0

# Median across batches of the server CPU one page costs, in milliseconds.
CPU_BUDGET_MS_PER_PAGE = 60.0

_WORDS = [
    "alpha",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "zeta",
    "theta",
    "kappa",
    "lambda",
    "sigma",
    "omega",
    "build",
    "test",
    "deploy",
    "refactor",
    "latency",
    "query",
    "index",
    "cache",
    "shard",
    "replica",
    "tunnel",
    "runner",
    "host",
    "session",
    "stream",
]


def _text(rng: random.Random, size: int, tag: str) -> str:
    """Return about *size* bytes of unique ASCII text starting with *tag*."""
    words = [tag]
    length = len(tag)
    while length < size:
        word = rng.choice(_WORDS)
        words.append(word)
        length += len(word) + 1
    return " ".join(words)[: max(size, len(tag))]


def _transcript_items(count: int, agent: str) -> list[tuple[str, dict[str, Any]]]:
    """Deterministic ``(item_type, item_data)`` pairs shaped like a native transcript."""
    rng = random.Random(1853)
    items: list[tuple[str, dict[str, Any]]] = []
    turn = 0
    while len(items) < count:
        tag = f"[t{turn}"
        if turn % 25 == 3:
            items.append(
                (
                    "slash_command",
                    {"agent": agent, "kind": "skill", "name": "review", "arguments": tag},
                )
            )
        if turn % 40 == 7:
            items.append(("terminal_command", {"kind": "input", "input": f"git status {tag}"}))
            items.append(
                (
                    "terminal_command",
                    {"kind": "output", "stdout": _text(rng, 300, tag), "stderr": ""},
                )
            )
        if turn % 70 == 10:
            items.append(
                (
                    "routing_decision",
                    {"model": "model-large", "applied": True, "rationale": _text(rng, 80, tag)},
                )
            )
        items.append(
            (
                "message",
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": _text(rng, rng.randrange(80, 2000), tag + ".u]"),
                        }
                    ],
                },
            )
        )
        items.append(
            (
                "reasoning",
                {
                    "agent": agent,
                    "summary": [
                        {
                            "type": "summary_text",
                            "text": _text(rng, rng.randrange(200, 1500), tag + ".r]"),
                        }
                    ],
                },
            )
        )
        for call in range(rng.choice((1, 1, 2, 3, 4, 6))):
            call_id = f"call_{turn}_{call}"
            command = _text(rng, rng.randrange(40, 1500), f"{tag}.a{call}]")
            items.append(
                (
                    "function_call",
                    {
                        "agent": agent,
                        "name": rng.choice(("Bash", "Read", "Edit", "Grep", "Write")),
                        "arguments": json.dumps({"command": command}),
                        "call_id": call_id,
                    },
                )
            )
            size = min(60_000, int(rng.lognormvariate(math.log(1200), 1.3)))
            items.append(
                (
                    "function_call_output",
                    {"call_id": call_id, "output": _text(rng, max(40, size), f"{tag}.o{call}]")},
                )
            )
        items.append(
            (
                "message",
                {
                    "role": "assistant",
                    "agent": agent,
                    "content": [
                        {
                            "type": "output_text",
                            "text": _text(rng, rng.randrange(200, 4000), tag + ".m]"),
                        }
                    ],
                },
            )
        )
        if turn % 60 == 30:
            items.append(
                (
                    "error",
                    {
                        "source": "harness",
                        "code": "turn_interrupted",
                        "message": _text(rng, 120, tag),
                        "level": "info",
                    },
                )
            )
        if turn == 90:
            snapshot = [
                {
                    "role": "user" if index % 2 == 0 else "assistant",
                    "content": [{"type": "text", "text": _text(rng, 300, f"{tag}.h{index}]")}],
                }
                for index in range(40)
            ]
            items.append(
                (
                    "compaction",
                    {
                        "summary": _text(rng, 1500, tag + ".c]"),
                        "last_item_id": f"before_{turn}",
                        "model": "model-large",
                        "token_count": 400,
                        "compacted_messages": snapshot,
                    },
                )
            )
        turn += 1
    return items[:count]


def _entity_path_page(db_path: Path, session_id: str) -> bytes:
    """The page body as the entity path renders it from the server's own rows."""
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with Session(engine) as session:
            rows = list(
                session.execute(
                    select(SqlConversationItem)
                    .where(
                        SqlConversationItem.conversation_id == session_id,
                        SqlConversationItem.response_id != PENDING_INPUT_RESPONSE_ID,
                    )
                    .order_by(asc(SqlConversationItem.position))
                    .limit(PAGE_ITEMS + 1)
                ).scalars()
            )
    finally:
        engine.dispose()
    items = [_to_item(row, row.data).to_api_dict() for row in rows[:PAGE_ITEMS]]
    page = PaginatedList(
        data=items,
        first_id=items[0]["id"] if items else None,
        last_id=items[-1]["id"] if items else None,
        has_more=len(rows) > PAGE_ITEMS,
    )
    # Starlette's JSONResponse rendering of the route's model.
    return json.dumps(
        jsonable_encoder(page),
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode()


@dataclass
class SeededServer:
    """A running server with one seeded session, and the page the entity path renders for it."""

    client: httpx.Client
    pid: int
    path: str
    seeded: list[tuple[str, dict[str, Any]]]
    expected_body: bytes


@pytest.fixture(scope="module")
def seeded_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[SeededServer]:
    tmp_path = tmp_path_factory.mktemp("items-page-cpu")
    with (
        isolated_local_server(tmp_path) as base_url,
        httpx.Client(base_url=base_url, timeout=120, trust_env=False) as client,
    ):
        db_path = tmp_path / "chat.db"
        agents = client.get("/v1/agents").json()
        agents = agents if isinstance(agents, list) else agents.get("data", [])
        agent = next((a for a in agents if a.get("name") == "claude-native-ui"), agents[0])
        created = client.post(
            "/v1/sessions", json={"agent_id": agent["id"], "title": "items page"}
        )
        created.raise_for_status()
        session_id = created.json()["id"]
        seeded = _transcript_items(SEEDED_ITEMS, agent["name"])
        for start in range(0, len(seeded), 50):
            events = [
                {
                    "type": "external_conversation_item",
                    "data": {
                        "item_type": item_type,
                        "item_data": item_data,
                        "source_id": f"items-page-{start + offset}",
                    },
                }
                for offset, (item_type, item_data) in enumerate(seeded[start : start + 50])
            ]
            client.post(f"/v1/sessions/{session_id}/events", json=events).raise_for_status()
        yield SeededServer(
            client=client,
            pid=server_pid(db_path),
            path=f"/v1/sessions/{session_id}/items",
            seeded=seeded,
            expected_body=_entity_path_page(db_path, session_id),
        )


def test_items_page_matches_entity_path_bytes(seeded_server: SeededServer) -> None:
    """The page is the entity path's page, byte for byte, over the seeded transcript."""
    for _ in range(3):
        response = seeded_server.client.get(seeded_server.path, params=PAGE_QUERY)
        response.raise_for_status()
        assert response.content == seeded_server.expected_body
    page = json.loads(seeded_server.expected_body)
    assert page["has_more"] is True
    assert len(page["data"]) == PAGE_ITEMS
    assert page["first_id"] == page["data"][0]["id"]
    assert page["last_id"] == page["data"][-1]["id"]
    for (item_type, _), item in zip(seeded_server.seeded, page["data"], strict=False):
        assert item["type"] == item_type


@dataclass
class Batch:
    """Raw server CPU and latency of ``PAGES_PER_BATCH`` sequential page requests."""

    cpu_s: float
    loop_cpu_s: float
    wall_s: float
    latencies_ms: list[float]


@dataclass
class Measured:
    """The opted-in measurement: batches, idle rates before and after, and page bytes."""

    batches: list[Batch]
    idle_rates: list[float]
    mismatched_pages: int

    def cpu_ms_per_page(self, batch: Batch) -> float:
        """Batch CPU net of the smaller idle estimate, which never understates the work."""
        return (batch.cpu_s - min(self.idle_rates) * batch.wall_s) * 1000 / PAGES_PER_BATCH


def _measure_batch(server: SeededServer) -> tuple[Batch, list[bytes]]:
    bodies: list[bytes] = []
    latencies: list[float] = []

    def fetch_pages() -> None:
        for _ in range(PAGES_PER_BATCH):
            started = time.monotonic()
            response = server.client.get(server.path, params=PAGE_QUERY)
            latencies.append((time.monotonic() - started) * 1000)
            response.raise_for_status()
            bodies.append(response.content)

    window, _ = measure_cpu(server.pid, fetch_pages)
    return Batch(window.cpu_s, window.main_thread_cpu_s, window.wall_s, latencies), bodies


@pytest.fixture(scope="module")
def measured(seeded_server: SeededServer) -> Measured:
    for _ in range(WARMUP_PAGES):
        seeded_server.client.get(seeded_server.path, params=PAGE_QUERY).raise_for_status()
    idle_rates = [idle_cpu_rate(seeded_server.pid, IDLE_WINDOW_S)]
    batches: list[Batch] = []
    mismatched = 0
    for _ in range(BATCHES):
        batch, bodies = _measure_batch(seeded_server)
        batches.append(batch)
        mismatched += sum(body != seeded_server.expected_body for body in bodies)
    idle_rates.append(idle_cpu_rate(seeded_server.pid, IDLE_WINDOW_S))
    result = Measured(batches=batches, idle_rates=idle_rates, mismatched_pages=mismatched)
    loadavg = os.getloadavg()
    for index, batch in enumerate(batches, 1):
        print(
            f"[items-page-cpu] batch {index}: cpu={result.cpu_ms_per_page(batch):.1f} ms/page"
            f" (raw {batch.cpu_s * 1000 / PAGES_PER_BATCH:.1f},"
            f" loop {batch.loop_cpu_s * 1000 / PAGES_PER_BATCH:.1f})"
            f" p50={statistics.median(batch.latencies_ms):.1f} ms"
            f" pages/s={PAGES_PER_BATCH / batch.wall_s:.1f}"
        )
    all_latencies = sorted(latency for batch in batches for latency in batch.latencies_ms)
    print(
        f"[items-page-cpu] median"
        f" cpu={statistics.median(result.cpu_ms_per_page(b) for b in batches):.1f}"
        f" ms/page budget={CPU_BUDGET_MS_PER_PAGE} p50={statistics.median(all_latencies):.1f} ms"
        f" p95={all_latencies[int(0.95 * (len(all_latencies) - 1))]:.1f} ms"
        f" idle={min(idle_rates):.4f} cores (before/after"
        f" {idle_rates[0]:.4f}/{idle_rates[1]:.4f}) bytes={len(seeded_server.expected_body)}"
        f" loadavg={loadavg[0]:.1f}/{loadavg[1]:.1f}/{loadavg[2]:.1f}"
    )
    return result


@requires_cpu_budgets
def test_items_page_server_cpu_within_budget(measured: Measured) -> None:
    """Serving the page stays under the server-CPU budget, over byte-identical pages."""
    assert measured.mismatched_pages == 0, "measured pages differ from the entity path's page"
    idle = min(measured.idle_rates)
    # A batch the idle correction dominates measured background noise, not the page.
    unstable = [b for b in measured.batches if b.cpu_s <= 0 or idle * b.wall_s > 0.05 * b.cpu_s]
    assert not unstable, f"{len(unstable)} batches are dominated by idle CPU ({idle:.4f} cores)"
    per_batch = [round(measured.cpu_ms_per_page(batch), 1) for batch in measured.batches]
    cpu = statistics.median(per_batch)
    assert cpu <= CPU_BUDGET_MS_PER_PAGE, (
        f"median server CPU {cpu:.1f} ms per {PAGE_ITEMS}-item page > budget "
        f"{CPU_BUDGET_MS_PER_PAGE} ms; per batch: {per_batch}; idle {idle:.4f} cores"
    )
