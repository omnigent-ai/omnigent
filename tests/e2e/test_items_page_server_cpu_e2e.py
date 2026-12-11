"""E2E server-CPU budget: serving a 1000-item ``GET /v1/sessions/{id}/items`` page.

Native-harness resumes and API clients page a session's history up to 1000 items at a
time. Every item on such a page is read from the database and turned into the flat API
shape, so the server's CPU per page grows with what it builds per item along the way.

This boots a real ``omnigent server`` on SQLite, seeds one session through the public
events API with items shaped like a tool-heavy native transcript (a user turn, a
reasoning summary, one to six tool calls with their outputs and an assistant reply per
turn, plus the occasional slash command, terminal command, routing decision, error and
compaction), then fetches the oldest 1000 items repeatedly.

The measurement interleaves batches of those pages with batches of ``GET /v1/info``, a
request that never touches the store. Per batch it counts the instructions every server
thread retires, enabled exactly around the batch (:mod:`tests._helpers.instruction_count`),
and the server's ``/proc`` CPU time (:mod:`tests._helpers.cpu_budget`). The budget is the
median over batches of instructions per page divided by instructions per ``/v1/info``:
the control cancels what every request shares and per-machine differences, and
instructions barely move with load on a shared host, unlike CPU time. CPU time per page,
latency and throughput are printed alongside.

Correctness always runs: every page must be the page computed in the test process from
the server's own database rows through the entity path (``parse_item_data`` ->
``ConversationItem`` -> ``to_api_dict``), byte for byte as the route encodes JSON today, or
else value for value once parsed, so the check holds for any JSON encoder. The budget run
checks every page it measures the same way.

The budget is a constant, identical on every branch, and runs only with
``OMNIGENT_CPU_BUDGETS=1`` where ``perf_event_open`` may count the server's threads:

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
from tests._helpers.instruction_count import count_process, instruction_counting_unavailable
from tests._helpers.live_server import isolated_local_server

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="reads /proc/<pid>/stat for server CPU accounting",
)

SEEDED_ITEMS = 1200
PAGE_ITEMS = 1000
PAGE_QUERY = {"limit": PAGE_ITEMS, "order": "asc"}
CONTROL_PATH = "/v1/info"
WARMUP_PAGES = 5
WARMUP_CONTROLS = 30
BATCHES = 8
PAGES_PER_BATCH = 20
CONTROLS_PER_BATCH = 40
IDLE_WINDOW_S = 2.0

# Median across batches of server instructions per page over instructions per
# ``GET /v1/info``, both measured in the same interleaved batches. Set at the
# geometric midpoint of calibration runs on main with gc.freeze (ratio 136.2-136.7)
# and on this change (104.6-108.1): sqrt(136.21 * 108.05) = 121.3 -> 121.
INSTRUCTION_RATIO_BUDGET = 121.0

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


def _entity_path_page(db_path: Path, session_id: str) -> dict[str, Any]:
    """The page as the entity path builds it from the server's own rows, as JSON values."""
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
    return page.model_dump(mode="json")


def _typed(value: Any) -> Any:
    """*value* with every key's position and each number's type and value made explicit."""
    if isinstance(value, dict):
        return ("object", tuple((key, _typed(item)) for key, item in value.items()))
    if isinstance(value, list):
        return ("array", tuple(_typed(item) for item in value))
    if isinstance(value, float):
        return ("float", repr(value))
    return (type(value).__name__, value)


def _keys(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


@dataclass
class SeededServer:
    """A running server with one seeded session, and the page the entity path builds for it.

    :param expected_body: The expected page as Starlette's ``JSONResponse`` encodes it.
    :param expected_typed: The expected page through :func:`_typed`.
    """

    client: httpx.Client
    pid: int
    path: str
    seeded: list[tuple[str, dict[str, Any]]]
    expected_page: dict[str, Any]
    expected_body: bytes
    expected_typed: Any

    def same_page(self, body: bytes) -> bool:
        """Whether *body* is the expected page, whichever JSON encoder the route uses."""
        return body == self.expected_body or _typed(json.loads(body)) == self.expected_typed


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
        expected = _entity_path_page(db_path, session_id)
        yield SeededServer(
            client=client,
            pid=server_pid(db_path),
            path=f"/v1/sessions/{session_id}/items",
            seeded=seeded,
            expected_page=expected,
            expected_body=json.dumps(
                expected, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode(),
            expected_typed=_typed(expected),
        )


def test_items_page_matches_entity_path(seeded_server: SeededServer) -> None:
    """The page is the entity path's page over the seeded transcript."""
    page = seeded_server.expected_page
    # jsonable_encoder drops ``_sa``-prefixed keys and pydantic's encoder keeps them, so
    # the page means the same under both only without them.
    assert not [key for key in _keys(page) if key.startswith("_sa")]
    for _ in range(3):
        response = seeded_server.client.get(seeded_server.path, params=PAGE_QUERY)
        response.raise_for_status()
        assert seeded_server.same_page(response.content)
    assert page["has_more"] is True
    assert len(page["data"]) == PAGE_ITEMS
    assert page["first_id"] == page["data"][0]["id"]
    assert page["last_id"] == page["data"][-1]["id"]
    for (item_type, _), item in zip(seeded_server.seeded, page["data"], strict=False):
        assert item["type"] == item_type


@dataclass
class Batch:
    """One batch of identical requests, measured on the server.

    :param instructions: Instructions every server thread retired, or ``None`` when
        counting is unavailable.
    :param cpu_s: Server ``/proc`` CPU seconds, not net of idle.
    :param wall_s: Wall seconds the batch took.
    :param latencies_ms: Each request's latency.
    :param requests: How many requests the batch sent.
    """

    instructions: int | None
    cpu_s: float
    wall_s: float
    latencies_ms: list[float]
    requests: int


@dataclass
class Measured:
    """The opted-in measurement: interleaved page and control batches."""

    pages: list[Batch]
    controls: list[Batch]
    idle_rates: list[float]
    mismatched_pages: int
    control_bodies: set[bytes]
    unavailable: str | None

    def cpu_ms(self, batch: Batch) -> float:
        """Batch CPU per request net of the smaller idle estimate."""
        return (batch.cpu_s - min(self.idle_rates) * batch.wall_s) * 1000 / batch.requests

    def ratios(self) -> list[float]:
        """Per batch pair: instructions per page over instructions per control request."""
        return [
            (page.instructions / page.requests) / (control.instructions / control.requests)
            for page, control in zip(self.pages, self.controls, strict=True)
            if page.instructions and control.instructions
        ]


def _measure_batch(
    server: SeededServer, path: str, params: dict[str, Any], requests: int, count: bool
) -> tuple[Batch, list[bytes]]:
    bodies: list[bytes] = []
    latencies: list[float] = []

    def send() -> None:
        for _ in range(requests):
            started = time.monotonic()
            response = server.client.get(path, params=params)
            latencies.append((time.monotonic() - started) * 1000)
            response.raise_for_status()
            bodies.append(response.content)

    instructions: int | None = None
    if count:
        window, (counts, _) = measure_cpu(server.pid, lambda: count_process(server.pid, send))
        instructions = counts.instructions
    else:
        window, _ = measure_cpu(server.pid, send)
    return Batch(instructions, window.cpu_s, window.wall_s, latencies, requests), bodies


def _summary(name: str, measured: Measured, batches: list[Batch]) -> str:
    latencies = sorted(latency for batch in batches for latency in batch.latencies_ms)
    counted = ""
    if batches[0].instructions is not None:
        per = [batch.instructions / batch.requests / 1e6 for batch in batches]  # type: ignore[operator]
        counted = f" Minstr/req={statistics.median(per):.3f} [{min(per):.3f}..{max(per):.3f}]"
    return (
        f"[items-page-cpu] {name}:{counted}"
        f" cpu={statistics.median(measured.cpu_ms(batch) for batch in batches):.2f} ms/req"
        f" p50={statistics.median(latencies):.1f} ms"
        f" p95={latencies[int(0.95 * (len(latencies) - 1))]:.1f} ms"
        f" req/s={statistics.median(batch.requests / batch.wall_s for batch in batches):.1f}"
    )


@pytest.fixture(scope="module")
def measured(seeded_server: SeededServer) -> Measured:
    for _ in range(WARMUP_PAGES):
        seeded_server.client.get(seeded_server.path, params=PAGE_QUERY).raise_for_status()
    for _ in range(WARMUP_CONTROLS):
        seeded_server.client.get(CONTROL_PATH).raise_for_status()
    unavailable = instruction_counting_unavailable(seeded_server.pid)
    idle_rates = [idle_cpu_rate(seeded_server.pid, IDLE_WINDOW_S)]
    pages: list[Batch] = []
    controls: list[Batch] = []
    mismatched = 0
    control_bodies: set[bytes] = set()
    for index in range(BATCHES):
        # Alternate the order so neither request always follows the other.
        for kind in ("page", "control") if index % 2 == 0 else ("control", "page"):
            if kind == "page":
                batch, bodies = _measure_batch(
                    seeded_server,
                    seeded_server.path,
                    PAGE_QUERY,
                    PAGES_PER_BATCH,
                    unavailable is None,
                )
                pages.append(batch)
                mismatched += sum(not seeded_server.same_page(body) for body in bodies)
            else:
                batch, bodies = _measure_batch(
                    seeded_server, CONTROL_PATH, {}, CONTROLS_PER_BATCH, unavailable is None
                )
                controls.append(batch)
                control_bodies.update(bodies)
    idle_rates.append(idle_cpu_rate(seeded_server.pid, IDLE_WINDOW_S))
    result = Measured(pages, controls, idle_rates, mismatched, control_bodies, unavailable)
    ratios = result.ratios()
    for index, (page, control) in enumerate(zip(pages, controls, strict=True)):
        ratio = f" ratio={ratios[index]:.2f}" if ratios else ""
        print(
            f"[items-page-cpu] batch {index + 1}:{ratio}"
            f" page Minstr={(page.instructions or 0) / page.requests / 1e6:.2f}"
            f" cpu={result.cpu_ms(page):.1f} ms (raw {page.cpu_s * 1000 / page.requests:.1f});"
            f" info Minstr={(control.instructions or 0) / control.requests / 1e6:.3f}"
            f" cpu={result.cpu_ms(control):.2f} ms"
        )
    print(_summary("GET items limit=1000", result, pages))
    print(_summary(f"GET {CONTROL_PATH}", result, controls))
    loadavg = os.getloadavg()
    spread = (
        f" ratio median={statistics.median(ratios):.2f} mean={statistics.mean(ratios):.2f}"
        f" sd={statistics.stdev(ratios):.2f} [{min(ratios):.2f}..{max(ratios):.2f}]"
        if len(ratios) > 1
        else ""
    )
    print(
        f"[items-page-cpu] budget={INSTRUCTION_RATIO_BUDGET}{spread}"
        f" idle={min(idle_rates):.4f} cores (before/after {idle_rates[0]:.4f}/{idle_rates[1]:.4f})"
        f" counting={unavailable or 'perf_event_open'} bytes={len(seeded_server.expected_body)}"
        f" loadavg={loadavg[0]:.1f}/{loadavg[1]:.1f}/{loadavg[2]:.1f}"
    )
    return result


@requires_cpu_budgets
def test_items_page_server_instructions_within_budget(measured: Measured) -> None:
    """A page stays under its instruction budget relative to /v1/info, over identical pages."""
    if measured.unavailable is not None:
        pytest.skip(f"cannot count server instructions: {measured.unavailable}")
    assert measured.mismatched_pages == 0, "measured pages differ from the entity path's page"
    assert len(measured.control_bodies) == 1, "GET /v1/info answered differently across batches"
    ratios = measured.ratios()
    ratio = statistics.median(ratios)
    assert ratio <= INSTRUCTION_RATIO_BUDGET, (
        f"median server instructions per {PAGE_ITEMS}-item page / per {CONTROL_PATH}"
        f" = {ratio:.2f} > budget {INSTRUCTION_RATIO_BUDGET}; per batch:"
        f" {[round(r, 2) for r in ratios]}"
    )
