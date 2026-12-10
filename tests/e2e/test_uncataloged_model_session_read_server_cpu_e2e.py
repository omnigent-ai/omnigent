"""E2E server-CPU budget: reading a session whose model id the model catalog doesn't list.

Until a session's first turn reports its context window, every
``GET /v1/sessions/{id}`` resolves the window from the shared model catalog. For a
model id the catalog doesn't list, such as a local or OpenAI-compatible model name,
that lookup reads the whole OpenRouter catalog (its fallback for unrecognised ids).
Session starts and turns make the same lookups for their context-window and pricing
checks.

This boots a real ``omnigent server`` on SQLite with catalog lookups enabled. Its
catalog cache holds a fresh ``openrouter.json`` the size of the published one
(513 models, the MLflow catalog schema), so the server reads it from disk once and
never downloads. One agent runs ``mock-model``, which the catalog doesn't list; a
second runs a model the catalog does list. The test creates a session for each and,
before any turn, sends interleaved batches of ``GET /v1/sessions/{id}`` for the
unlisted model, bare ``GET /health``, and ``GET /v1/sessions/{id}`` for the listed
model. Per batch it counts the instructions every server thread retires, enabled
exactly around the batch (:mod:`tests._helpers.instruction_count`), and the server's
``/proc`` CPU time (:mod:`tests._helpers.cpu_budget`).

The budget is the median over batches of instructions per unlisted-model session read
divided by instructions per bare ``/health``, in the same server. Bare ``/health``
runs the shared middleware and handler but makes no store call or catalog lookup, so
it cancels what every request shares and per-machine instruction differences. A
server start fixes the process's memory layout, which moves a small request's
instruction count by up to about 1%, so with budgets on the test measures 4 separately
started servers and takes the median over all their batches. The listed-model read is
reported relative to bare ``/health`` too. CPU time per request (total and on the
event-loop thread), latency, throughput and loadavg are printed alongside.

Correctness always runs: every request returns 200 with the same body every time; the
listed model's session reports the catalog's context window and the unlisted one the
128K default; and the server neither rewrote its catalog cache nor downloaded another
provider's catalog. The budget is a constant, identical on every branch, and runs only
with ``OMNIGENT_CPU_BUDGETS=1`` where ``perf_event_open`` may count the server's
threads; without it the test starts one server and sends fewer batches:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \
        tests/e2e/test_uncataloged_model_session_read_server_cpu_e2e.py -q -s
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.onboarding.providers import _catalog_source_url
from tests._helpers.cpu_budget import (
    cpu_budgets_enabled,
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

WARMUP_REQUESTS = 30
SERVER_STARTS = 4 if cpu_budgets_enabled() else 1
BATCHES = 8 if cpu_budgets_enabled() else 2
REQUESTS_PER_BATCH = 40
IDLE_WINDOW_S = 2.0
# The asserted request, its control, then the reported-only request.
ENDPOINTS = ("unlisted", "health", "listed")

UNLISTED_MODEL = "mock-model"
LISTED_MODEL = "acme/coder-pro-7"
LISTED_CONTEXT_WINDOW = 654_321
DEFAULT_CONTEXT_WINDOW = 128_000
# The published OpenRouter catalog's size when this test was written.
CATALOG_MODELS = 513

# Median unlisted-model session read / bare /health instruction ratio over the batches
# of every server start, calibrated across independent server starts. It sits between a
# server that rebuilds the catalog's model list on every lookup (about 24.6) and one
# that reuses it while the catalog is unchanged (about 19.1).
INSTRUCTION_RATIO_BUDGET = 21.69


def _openrouter_catalog() -> dict[str, object]:
    """A deterministic catalog with the published OpenRouter catalog's size and schema."""
    vendors = ("aion-labs", "nimbus", "orchard", "quarry", "lumen", "vertexa", "halcyon")
    models: dict[str, object] = {}
    for index in range(CATALOG_MODELS - 1):
        name = f"{vendors[index % len(vendors)]}/model-{index // len(vendors)}.{index % 3}"
        models[name] = {
            "capabilities": {
                "function_calling": index % 2 == 0,
                "prompt_caching": index % 3 == 0,
                "reasoning": index % 4 == 0,
                "response_schema": True,
                "vision": index % 5 == 0,
            },
            "context_window": {
                "max_input": 32_768 * (1 + index % 8),
                "max_output": 8_192,
                "max_tokens": 8_192,
            },
            "last_updated_at": "2026-09-24",
            "mode": "chat",
            "pricing": {
                "cache_read_per_million_tokens": 0.1 + index % 7 / 10,
                "input_per_million_tokens": 0.5 + index % 11 / 10,
                "output_per_million_tokens": 1.5 + index % 13 / 10,
            },
        }
    models[LISTED_MODEL] = {
        "capabilities": {"function_calling": True, "reasoning": True},
        "context_window": {"max_input": LISTED_CONTEXT_WINDOW, "max_output": 32_768},
        "mode": "chat",
        "pricing": {"input_per_million_tokens": 3.0, "output_per_million_tokens": 15.0},
    }
    return {"schema_version": "1.0", "models": models}


def _seed_catalog_cache(cache_home: Path) -> Path:
    """Write a fresh on-disk ``openrouter.json`` where the server's catalog loader reads it."""
    catalog = _openrouter_catalog()
    path = cache_home / "omnigent" / "model-catalog" / "openrouter.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "cache_schema_version": 1,
                "catalog_schema_version": catalog["schema_version"],
                "source_url": _catalog_source_url("openrouter"),
                "fetched_at": time.time(),
                "catalog": catalog,
            },
            sort_keys=True,
        )
    )
    return path


def _write_agent(path: Path, name: str, model: str) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "name": name,
                "prompt": "You are a terse test assistant.",
                "executor": {
                    "harness": "openai-agents",
                    "model": model,
                    "auth": {"type": "api_key", "api_key": "mock-key"},
                },
            }
        )
    )
    return path


@dataclass(frozen=True)
class Batch:
    """One batch of identical requests.

    :param start: Which server start measured it, from 1.
    :param instructions_per_request: Server instructions per request, or ``None``
        when instruction counting is unavailable.
    :param cycles_per_request: Server cycles per request (load-sensitive), or ``None``.
    :param cpu_ms_per_request: Server ``/proc`` CPU ms per request over the batch,
        net of idle.
    :param loop_cpu_ms_per_request: CPU ms per request on the server's event-loop thread.
    :param wall_s: Wall seconds the batch took.
    :param latencies_ms: Each request's latency.
    """

    start: int
    instructions_per_request: float | None
    cycles_per_request: float | None
    cpu_ms_per_request: float
    loop_cpu_ms_per_request: float
    wall_s: float
    latencies_ms: list[float]


@dataclass(frozen=True)
class Measured:
    bodies: dict[str, list[bytes]]
    batches: dict[str, list[Batch]]
    catalog_files: dict[int, list[str]]
    catalog_unchanged: dict[int, bool]
    unavailable: str | None


def _measure_batch(
    client: httpx.Client, path: str, pid: int, idle_rate: float, count: bool, start: int
) -> tuple[Batch, list[bytes]]:
    bodies: list[bytes] = []
    latencies: list[float] = []

    def send() -> None:
        for _ in range(REQUESTS_PER_BATCH):
            started = time.monotonic()
            response = client.get(path)
            latencies.append((time.monotonic() - started) * 1000)
            assert response.status_code == 200, response.text
            bodies.append(response.content)

    if count:
        window, (counts, _) = measure_cpu(
            pid, lambda: count_process(pid, send), idle_rate=idle_rate
        )
        instructions: float | None = counts.instructions / REQUESTS_PER_BATCH
        cycles: float | None = counts.cycles / REQUESTS_PER_BATCH
    else:
        window, _ = measure_cpu(pid, send, idle_rate=idle_rate)
        instructions = cycles = None
    return (
        Batch(
            start=start,
            instructions_per_request=instructions,
            cycles_per_request=cycles,
            cpu_ms_per_request=window.cpu_s * 1000 / REQUESTS_PER_BATCH,
            loop_cpu_ms_per_request=window.main_thread_cpu_s * 1000 / REQUESTS_PER_BATCH,
            wall_s=window.wall_s,
            latencies_ms=latencies,
        ),
        bodies,
    )


def _ratio(numerator: Batch, denominator: Batch) -> float | None:
    if numerator.instructions_per_request and denominator.instructions_per_request:
        return numerator.instructions_per_request / denominator.instructions_per_request
    return None


def _summary(name: str, batches: list[Batch]) -> str:
    latencies = sorted(latency for batch in batches for latency in batch.latencies_ms)
    cpu = statistics.median(batch.cpu_ms_per_request for batch in batches)
    loop = statistics.median(batch.loop_cpu_ms_per_request for batch in batches)
    requests_per_s = statistics.median(REQUESTS_PER_BATCH / batch.wall_s for batch in batches)
    counted = ""
    if batches[0].instructions_per_request is not None:
        instructions = [(batch.instructions_per_request or 0) / 1e6 for batch in batches]
        cycles = [(batch.cycles_per_request or 0) / 1e6 for batch in batches]
        counted = (
            f" Minstr={statistics.median(instructions):.3f}"
            f" [{min(instructions):.3f}..{max(instructions):.3f}]"
            f" Mcycles={statistics.median(cycles):.3f}"
        )
    return (
        f"[uncataloged-read-cpu] {name}:{counted} cpu={cpu:.2f} ms/req (loop {loop:.2f})"
        f" p50={statistics.median(latencies):.2f} ms"
        f" p95={latencies[int(0.95 * (len(latencies) - 1))]:.2f} ms req/s={requests_per_s:.0f}"
    )


def _create_session(client: httpx.Client, agent_name: str, title: str) -> str:
    agents = client.get("/v1/agents").json()
    agents = agents if isinstance(agents, list) else agents.get("data", [])
    agent_id = next(agent["id"] for agent in agents if agent["name"] == agent_name)
    created = client.post("/v1/sessions", json={"agent_id": agent_id, "title": title})
    created.raise_for_status()
    return created.json()["id"]


def _measure_server_start(
    tmp_path_factory: pytest.TempPathFactory,
    start: int,
    measured: Measured,
) -> tuple[str | None, float]:
    tmp_path = tmp_path_factory.mktemp(f"uncataloged-read-cpu-{start}")
    cache_home = tmp_path / "cache"
    catalog_path = _seed_catalog_cache(cache_home)
    seeded = catalog_path.read_bytes()
    agents = tmp_path / "agents"
    agents.mkdir()
    unlisted_agent = _write_agent(agents / "unlisted.yaml", "unlisted-model", UNLISTED_MODEL)
    listed_agent = _write_agent(agents / "listed.yaml", "listed-model", LISTED_MODEL)
    with (
        isolated_local_server(
            tmp_path,
            env={"OMNIGENT_DISABLE_CATALOG_LOOKUP": None, "XDG_CACHE_HOME": str(cache_home)},
            extra_args=["--agent", str(unlisted_agent), "--agent", str(listed_agent)],
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
    ):
        pid = server_pid(tmp_path / "chat.db")
        paths = {
            "unlisted": f"/v1/sessions/{_create_session(client, 'unlisted-model', 'unlisted')}",
            "health": "/health",
            "listed": f"/v1/sessions/{_create_session(client, 'listed-model', 'listed')}",
        }
        for name in ENDPOINTS:
            for _ in range(WARMUP_REQUESTS):
                client.get(paths[name]).raise_for_status()
        unavailable = instruction_counting_unavailable(pid)
        idle_rate = idle_cpu_rate(pid, IDLE_WINDOW_S)
        for index in range(BATCHES):
            # Alternate the order so no request always follows the same one.
            for name in ENDPOINTS if index % 2 == 0 else reversed(ENDPOINTS):
                batch, batch_bodies = _measure_batch(
                    client, paths[name], pid, idle_rate, count=unavailable is None, start=start
                )
                measured.batches[name].append(batch)
                # Bodies carry the start's own session ids; compare within one start.
                key = f"{name}#{start}"
                measured.bodies[key] = measured.bodies.get(key, []) + batch_bodies
    measured.catalog_files[start] = sorted(path.name for path in catalog_path.parent.iterdir())
    measured.catalog_unchanged[start] = catalog_path.read_bytes() == seeded
    return unavailable, idle_rate


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Measured]:
    measured = Measured(
        bodies={},
        batches={name: [] for name in ENDPOINTS},
        catalog_files={},
        catalog_unchanged={},
        unavailable=None,
    )
    unavailable: str | None = None
    for start in range(1, SERVER_STARTS + 1):
        start_unavailable, idle_rate = _measure_server_start(tmp_path_factory, start, measured)
        unavailable = unavailable or start_unavailable
        first = (start - 1) * BATCHES
        for index in range(first, first + BATCHES):
            batch = {name: measured.batches[name][index] for name in ENDPOINTS}
            ratio = _ratio(batch["unlisted"], batch["health"])
            listed_ratio = _ratio(batch["listed"], batch["health"])
            print(
                f"[uncataloged-read-cpu] start {start} batch {index - first + 1}:"
                + (
                    f" ratio={ratio:.3f} (reported listed/health={listed_ratio:.3f})"
                    if ratio and listed_ratio
                    else ""
                )
                + "".join(
                    f" {name} Minstr={(batch[name].instructions_per_request or 0) / 1e6:.3f}"
                    f" cpu={batch[name].cpu_ms_per_request:.2f} ms;"
                    for name in ENDPOINTS
                )
            )
        print(f"[uncataloged-read-cpu] start {start}: idle={idle_rate:.4f} cores")
    loadavg = os.getloadavg()
    print(_summary("GET session (unlisted model)", measured.batches["unlisted"]))
    print(_summary("GET /health", measured.batches["health"]))
    print(_summary("GET session (listed model)", measured.batches["listed"]))
    print(
        f"[uncataloged-read-cpu] starts={SERVER_STARTS}"
        f" counting={unavailable or 'perf_event_open'}"
        f" loadavg={loadavg[0]:.1f}/{loadavg[1]:.1f}/{loadavg[2]:.1f}"
    )
    yield Measured(
        bodies=measured.bodies,
        batches=measured.batches,
        catalog_files=measured.catalog_files,
        catalog_unchanged=measured.catalog_unchanged,
        unavailable=unavailable,
    )


def test_session_reads_return_the_catalog_window_every_time(measured: Measured) -> None:
    """Every request succeeds with one body per endpoint, carrying the catalog's window."""
    assert len(measured.bodies) == SERVER_STARTS * len(ENDPOINTS)
    for key, bodies in measured.bodies.items():
        assert len(bodies) == BATCHES * REQUESTS_PER_BATCH, key
        assert len(set(bodies)) == 1, key
    for start in range(1, SERVER_STARTS + 1):
        assert measured.bodies[f"health#{start}"][0] == b'{"status":"ok"}'
        unlisted = json.loads(measured.bodies[f"unlisted#{start}"][0])
        listed = json.loads(measured.bodies[f"listed#{start}"][0])
        assert unlisted["title"] == "unlisted"
        assert unlisted["context_window"] == DEFAULT_CONTEXT_WINDOW
        assert listed["title"] == "listed"
        assert listed["context_window"] == LISTED_CONTEXT_WINDOW


def test_server_read_the_seeded_catalog_without_downloading(measured: Measured) -> None:
    """The server used the seeded catalog as is and fetched no other provider's catalog."""
    for start in range(1, SERVER_STARTS + 1):
        assert measured.catalog_files[start] == ["openrouter.json"], start
        assert measured.catalog_unchanged[start], start


@requires_cpu_budgets
def test_uncataloged_session_read_server_instructions_within_budget(
    measured: Measured,
) -> None:
    """A session read for an unlisted model stays under its budget relative to bare /health."""
    if measured.unavailable is not None:
        pytest.skip(f"cannot count server instructions: {measured.unavailable}")
    ratios = [
        unlisted.instructions_per_request / health.instructions_per_request
        for unlisted, health in zip(
            measured.batches["unlisted"], measured.batches["health"], strict=True
        )
        if unlisted.instructions_per_request and health.instructions_per_request
    ]
    assert len(ratios) == SERVER_STARTS * BATCHES
    ratio = statistics.median(ratios)
    assert ratio <= INSTRUCTION_RATIO_BUDGET, (
        f"median server instructions per unlisted-model session read / per bare /health"
        f" over {SERVER_STARTS} server starts = {ratio:.3f} > budget"
        f" {INSTRUCTION_RATIO_BUDGET}; per batch: {[round(r, 3) for r in ratios]}"
    )
