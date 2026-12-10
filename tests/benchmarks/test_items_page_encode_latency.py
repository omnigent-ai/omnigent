"""E2E latency budget: a 1000-item ``GET /v1/sessions/{id}/items`` page must not stall the server.

Native-harness resumes page a session's history 1000 items at a time (``limit=1000&order=asc``).
Serializing such a page runs on the server's event loop, so every other request waits for it.
This boots a real ``omnigent server`` (``BenchEnvironment``), seeds one session through the
public events API with items shaped like native transcripts (chat turns, tool calls and outputs,
assistant blocks with nested tool input, and compaction snapshots), then fetches the page while a
second connection polls another session every ``PROBE_INTERVAL_S``. A probe request in flight
while the page serializes takes as long as the stall, so the probe's worst latency during the
page is the stall every other user of the server sees (``tests/_helpers/loop_responsiveness``).

Budgets are constants, identical on every branch. Wall-clock asserts are noise-prone on shared
CI runners, so the module runs only with ``OMNIGENT_LATENCY_BUDGETS=1``, set by hand on a quiet
machine (no CI lane sets it):

    OMNIGENT_LATENCY_BUDGETS=1 .venv/bin/python -m pytest \
        tests/benchmarks/test_items_page_encode_latency.py -q -s
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import statistics
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from dev.benchmarks.omnigent.environment import BenchEnvironment
from tests._helpers.loop_responsiveness import ResponsivenessProbe, rest_probe

pytestmark = pytest.mark.skipif(
    os.environ.get("OMNIGENT_LATENCY_BUDGETS") != "1",
    reason="latency budgets run in the latency lane (OMNIGENT_LATENCY_BUDGETS=1)",
)

PAGE_ITEMS = 1000
WARMUP = 3
REPEATS = 15
PROBE_INTERVAL_S = 0.02

# Median across repeats of the longest probe request that overlapped the page request. Set from
# matched-load runs on a shared 32-core host (load 36-97): the fix's legs reach 92.6 ms; main
# measured 170-353 ms, and main with the leaner item read (#16912) 150-187 ms. 120 ms is the
# midpoint of 92.6 and 150, rounded down, so the budget holds whichever lands first.
PROBE_STALL_BUDGET_MS = 120.0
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


def _fetch_pages_while_probing(
    base_url: str, headers: dict[str, str], page_session: str, probe_session: str, count: int
) -> list[PageRun]:
    """Fetch the page *count* times while another connection polls *probe_session*."""
    page_path = f"/v1/sessions/{page_session}/items"
    runs: list[PageRun] = []
    with (
        rest_probe(base_url, f"/v1/sessions/{probe_session}", headers=headers) as call,
        ResponsivenessProbe(call, interval_s=PROBE_INTERVAL_S, name="items-page-probe") as probe,
        httpx.Client(base_url=base_url, headers=headers, timeout=120) as client,
    ):
        probe.wait_for_samples(5)
        for index in range(count):
            started = probe.mark()
            response = client.get(page_path, params={"limit": PAGE_ITEMS, "order": "asc"})
            ended = probe.mark()
            response.raise_for_status()
            window = probe.window(started, ended, label=f"items page {index}")
            assert not window.errors, window.describe()
            assert window.samples, f"no probe request overlapped the page request {index}"
            runs.append(
                PageRun(
                    page_ms=(ended - started) * 1000,
                    probe_stall_ms=window.max_s * 1000,
                    probes_during=len(window.samples),
                    body=response.content,
                )
            )
    return runs


async def _measure() -> tuple[list[dict[str, Any]], list[PageRun]]:
    seeded = _transcript_items(PAGE_ITEMS)
    async with BenchEnvironment() as env:
        client = env.client
        assert client is not None
        agents = (await client.get("/v1/agents")).json()
        agent_id = (agents if isinstance(agents, list) else agents["data"])[0]["id"]
        page_session = await env.create_session(agent_id)
        probe_session = await env.create_session(agent_id)
        for start in range(0, len(seeded), 25):
            response = await client.post(
                f"/v1/sessions/{page_session}/events", json=seeded[start : start + 25]
            )
            response.raise_for_status()
        fetched = await asyncio.to_thread(
            _fetch_pages_while_probing,
            env.base_url,
            dict(client.headers),
            page_session,
            probe_session,
            WARMUP + REPEATS,
        )
    runs = fetched[WARMUP:]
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
        # For this corpus (no exponent-form floats), byte-identical to Starlette's JSONResponse
        # rendering of the same JSON.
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
