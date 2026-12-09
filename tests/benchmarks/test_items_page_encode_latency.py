"""E2E latency budget: a 1000-item ``GET /v1/sessions/{id}/items`` page must not stall the server.

Native-harness resumes page a session's history 1000 items at a time (``limit=1000&order=asc``).
Serializing such a page runs on the server's event loop, so every other request waits for it.
This boots a real ``omnigent server`` (``BenchEnvironment``), seeds one session through the
public events API with items shaped like native transcripts (chat turns, tool calls and outputs,
assistant blocks with nested tool input, and compaction snapshots), then fetches the page while a
second connection polls another session every ``PROBE_INTERVAL_S``. A probe request in flight
while the page serializes takes as long as the stall, so the probe's worst latency during the
page is the stall every other user of the server sees.

Budgets are constants, identical on every branch. Wall-clock asserts are noise-prone on shared
CI runners, so the module runs only with ``OMNIGENT_LATENCY_BUDGETS=1``:

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \
        tests/benchmarks/test_items_page_encode_latency.py -q -s
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import statistics
import time
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from dev.benchmarks.omnigent.environment import BenchEnvironment

pytestmark = pytest.mark.skipif(
    os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
    reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
)

PAGE_ITEMS = 1000
WARMUP = 3
REPEATS = 15
PROBE_INTERVAL_S = 0.02

# Median across repeats of the longest probe request that overlapped the page request.
PROBE_STALL_BUDGET_MS = 150.0
# Median across repeats of the page request itself.
PAGE_BUDGET_MS = 250.0

_WORDS = ["alpha", "beta", "gamma", "delta", "omega", "lambda", "kappa", "sigma", "theta", "zeta"]


def _text(rng: random.Random, size: int, tag: str) -> str:
    """Return about *size* bytes of unique ASCII text starting with *tag*."""
    words = [tag]
    length = len(tag)
    while length < size:
        word = rng.choice(_WORDS)
        words.append(word)
        length += len(word) + 1
    return " ".join(words)[: max(size, len(tag))]


def _transcript_items(count: int) -> list[dict[str, Any]]:
    """Deterministic ``external_conversation_item`` payloads shaped like a native transcript."""
    rng = random.Random(1817)
    items: list[dict[str, Any]] = []
    for index in range(count):
        tag = f"[{index}]"
        if index % 250 == 249:
            # A Claude-native compaction carries its snapshot of the native messages.
            snapshot = [
                {
                    "role": "user" if turn % 2 == 0 else "assistant",
                    "content": [
                        {"type": "text", "text": _text(rng, 300, f"{tag}h{turn}")},
                        {
                            "type": "tool_use",
                            "id": f"toolu_{index}_{turn}",
                            "name": "Read",
                            "input": {
                                "file_path": f"/w/{index}/{turn}.py",
                                "offset": turn,
                                "limit": 200,
                            },
                        },
                    ],
                    "usage": {"input_tokens": turn, "output_tokens": 2 * turn},
                }
                for turn in range(400)
            ]
            item_type, item_data = (
                "compaction",
                {
                    "summary": _text(rng, 2000, tag),
                    "last_item_id": f"before_{index}",
                    "model": "unknown",
                    "token_count": 0,
                    "compacted_messages": snapshot,
                },
            )
        elif index % 4 == 0:
            item_type, item_data = (
                "message",
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": _text(rng, 400, tag)}],
                },
            )
        elif index % 4 == 1:
            item_type, item_data = (
                "function_call",
                {
                    "agent": "claude-native",
                    "name": "Bash",
                    "call_id": f"call_{index}",
                    "arguments": json.dumps({"command": _text(rng, 160, tag)}),
                },
            )
        elif index % 4 == 2:
            item_type, item_data = (
                "function_call_output",
                {
                    "call_id": f"call_{index - 1}",
                    "output": _text(rng, 4000, tag),
                },
            )
        else:
            blocks: list[dict[str, Any]] = [{"type": "output_text", "text": _text(rng, 600, tag)}]
            for block in range(4):
                tool_input: dict[str, Any] = {
                    f"field_{key}": _text(rng, 24, f"{tag}{block}.{key}") for key in range(12)
                }
                tool_input["todos"] = [
                    {"content": _text(rng, 40, f"{tag}{block}t{todo}"), "status": "pending"}
                    for todo in range(5)
                ]
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": f"toolu_{index}_{block}",
                        "name": "TodoWrite",
                        "input": tool_input,
                    }
                )
            item_type, item_data = (
                "message",
                {"role": "assistant", "agent": "claude-native", "content": blocks},
            )
        items.append(
            {
                "type": "external_conversation_item",
                "data": {
                    "item_type": item_type,
                    "item_data": item_data,
                    "source_id": f"t1817-{index}",
                },
            }
        )
    return items


@dataclass
class PageRun:
    """One page fetch with the probe latencies that overlapped it."""

    page_ms: float
    probe_stall_ms: float
    probes_during: int
    body: bytes


async def _create_session(client: httpx.AsyncClient, agent_id: str, title: str) -> str:
    response = await client.post("/v1/sessions", json={"agent_id": agent_id, "title": title})
    response.raise_for_status()
    return response.json()["id"]


async def _fetch_page_while_probing(
    client: httpx.AsyncClient, page_session: str, probe_session: str
) -> PageRun:
    """Fetch the page on one connection while another polls *probe_session*."""
    one_connection = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    headers = dict(client.headers)
    async with (
        httpx.AsyncClient(
            base_url=client.base_url, headers=headers, timeout=120, limits=one_connection
        ) as page_client,
        httpx.AsyncClient(
            base_url=client.base_url, headers=headers, timeout=120, limits=one_connection
        ) as probe_client,
    ):
        probe_path = f"/v1/sessions/{probe_session}"
        (await page_client.get(probe_path)).raise_for_status()
        (await probe_client.get(probe_path)).raise_for_status()
        stop = asyncio.Event()
        probes: list[tuple[float, float]] = []

        async def probe() -> None:
            next_at = time.perf_counter()
            while not stop.is_set():
                started = time.perf_counter()
                (await probe_client.get(probe_path)).raise_for_status()
                probes.append((started, time.perf_counter()))
                next_at += PROBE_INTERVAL_S
                await asyncio.sleep(max(0.0, next_at - time.perf_counter()))

        prober = asyncio.create_task(probe())
        await asyncio.sleep(0.2)
        page_started = time.perf_counter()
        response = await page_client.get(
            f"/v1/sessions/{page_session}/items", params={"limit": PAGE_ITEMS, "order": "asc"}
        )
        page_ended = time.perf_counter()
        response.raise_for_status()
        await asyncio.sleep(0.2)
        stop.set()
        await prober
    overlapping = [
        (end - start) * 1000 for start, end in probes if start < page_ended and end > page_started
    ]
    assert overlapping, "no probe request overlapped the page request"
    return PageRun(
        page_ms=(page_ended - page_started) * 1000,
        probe_stall_ms=max(overlapping),
        probes_during=len(overlapping),
        body=response.content,
    )


async def _measure() -> tuple[list[dict[str, Any]], list[PageRun]]:
    seeded = _transcript_items(PAGE_ITEMS)
    async with BenchEnvironment() as env:
        client = env.client
        assert client is not None
        agents = (await client.get("/v1/agents")).json()
        agent_id = (agents if isinstance(agents, list) else agents["data"])[0]["id"]
        page_session = await _create_session(client, agent_id, "items page")
        probe_session = await _create_session(client, agent_id, "probe")
        for start in range(0, len(seeded), 25):
            response = await client.post(
                f"/v1/sessions/{page_session}/events", json=seeded[start : start + 25]
            )
            response.raise_for_status()
        for _ in range(WARMUP):
            await _fetch_page_while_probing(client, page_session, probe_session)
        runs = [
            await _fetch_page_while_probing(client, page_session, probe_session)
            for _ in range(REPEATS)
        ]
    for index, run in enumerate(runs, 1):
        print(
            f"[items-page-latency] r{index}: page={run.page_ms:.1f} ms"
            f" probe_stall={run.probe_stall_ms:.1f} ms probes_during={run.probes_during}"
            f" bytes={len(run.body)} loadavg={os.getloadavg()[0]:.1f}"
        )
    return seeded, runs


@pytest.fixture(scope="module")
def measured() -> tuple[list[dict[str, Any]], list[PageRun]]:
    return asyncio.run(_measure())


def test_page_is_complete_and_canonical_json(
    measured: tuple[list[dict[str, Any]], list[PageRun]],
) -> None:
    seeded, runs = measured
    for run in runs:
        # Byte-identical to Starlette's JSONResponse rendering of the same JSON.
        canonical = json.dumps(
            json.loads(run.body),
            ensure_ascii=False,
            allow_nan=False,
            indent=None,
            separators=(",", ":"),
        ).encode()
        assert run.body == canonical
    page = json.loads(runs[0].body)
    assert page["object"] == "list"
    assert page["has_more"] is False
    assert len(page["data"]) == PAGE_ITEMS
    assert page["first_id"] == page["data"][0]["id"]
    assert page["last_id"] == page["data"][-1]["id"]
    for sent, got in zip(seeded, page["data"], strict=True):
        assert got["type"] == sent["data"]["item_type"]
        for key, value in sent["data"]["item_data"].items():
            assert got["model" if key == "agent" else key] == value


def test_page_does_not_stall_other_requests(
    measured: tuple[list[dict[str, Any]], list[PageRun]],
) -> None:
    _, runs = measured
    stall = statistics.median(run.probe_stall_ms for run in runs)
    assert stall <= PROBE_STALL_BUDGET_MS, (
        f"median probe stall {stall:.1f} ms > budget {PROBE_STALL_BUDGET_MS} ms; "
        f"per run: {[round(run.probe_stall_ms, 1) for run in runs]}"
    )


def test_page_latency_within_budget(measured: tuple[list[dict[str, Any]], list[PageRun]]) -> None:
    _, runs = measured
    page_ms = statistics.median(run.page_ms for run in runs)
    assert page_ms <= PAGE_BUDGET_MS, (
        f"median page latency {page_ms:.1f} ms > budget {PAGE_BUDGET_MS} ms; "
        f"per run: {[round(run.page_ms, 1) for run in runs]}"
    )
