"""Does warm-turn latency grow with session history?

Three phases against one SQLite DB (a 2,000-session account from seed.py):

1. Boot server + runner + mock LLM, register the bench agent, create one
   session per size (unbound), shut down.
2. With the server down, append realistic history (``items.py``) to each
   session through the production store API.
3. Boot again, bind each session to the fresh runner, drive one untimed turn
   (cold history load on the runner), then N timed warm turns.

Per turn it records wall ms (post message -> ``idle`` on SSE, same as the
``warm_turn`` journey), server CPU ms and SQL statements (bench debug router),
runner process-tree CPU ms, and the size of the request the runner sent to the
mock LLM (``/mock/requests``), to tell O(history) work from fixed overhead.

    flock /tmp/perfbench.lock uv run --no-sync python -m dev.benchmarks.e2e.huge.bench_turn \
        --database-uri sqlite:////tmp/huge/turn.db --sizes small:0,small:50,small:2000 --turns 15
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import psutil

import dev.benchmarks.omnigent.environment as bench_env
from dev.benchmarks.e2e.huge.bench_huge import pct
from dev.benchmarks.e2e.huge.seed_huge import append_items
from dev.benchmarks.omnigent import seed as base_seed
from dev.benchmarks.omnigent.environment import BenchEnvironment
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

bench_env._DEBUG_ROUTER_MODULE = "dev.benchmarks.e2e.huge.debug_router"
_REPLY = "Benchmark reply."


def mock_port_for(db_uri: str) -> int:
    """One mock port per DB, persisted, since agent bundles bake the mock URL."""
    path = Path(db_uri.removeprefix("sqlite:///") + ".mockport")
    if not path.exists():
        path.write_text(str(bench_env._find_free_port()))
    return int(path.read_text())


class PersistentArtifactsEnv(BenchEnvironment):
    """BenchEnvironment whose artifact store survives restarts (agent bundles)."""

    def __init__(self, *, artifact_dir: Path, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._persistent_artifacts = artifact_dir

    def _start(self) -> None:
        # Agent bundles bake the mock LLM URL, so both boots must reuse one mock port:
        # _start's first free-port pick is the mock's.
        original = bench_env._find_free_port
        picks = iter([mock_port_for(self.database_uri or "")])
        bench_env._find_free_port = lambda: next(picks, None) or original()
        try:
            super()._start()
        finally:
            bench_env._find_free_port = original

    def _spawn_server(self, port, base_env, binding_token, artifact_dir):  # type: ignore[override]
        self._persistent_artifacts.mkdir(parents=True, exist_ok=True)
        return super()._spawn_server(port, base_env, binding_token, self._persistent_artifacts)


def _artifact_dir(db_uri: str) -> Path:
    return Path(db_uri.removeprefix("sqlite:///") + ".artifacts")


def _tree_cpu(pid: int) -> float:
    try:
        proc = psutil.Process(pid)
        procs = [proc, *proc.children(recursive=True)]
    except psutil.NoSuchProcess:
        return 0.0
    total = 0.0
    for p in procs:
        try:
            t = p.cpu_times()
            total += t.user + t.system
        except psutil.NoSuchProcess:
            pass
    return total


async def _stats(client: httpx.AsyncClient) -> dict[str, Any]:
    resp = await client.get("/debug/huge/stats")
    resp.raise_for_status()
    return resp.json()


async def _llm_request_bytes(env: BenchEnvironment) -> int | None:
    async with httpx.AsyncClient(base_url=env.mock_url, timeout=120) as mock:
        resp = await mock.get("/mock/requests")
        reqs = resp.json().get("requests") or []
        await mock.post("/mock/reset")
    if not reqs:
        return None
    return len(json.dumps(reqs[-1]))


async def phase_create(db_uri: str, sizes: list[str]) -> dict[str, str]:
    async with PersistentArtifactsEnv(
        with_runner=True, database_uri=db_uri, artifact_dir=_artifact_dir(db_uri)
    ) as env:
        name = await env.ensure_agent()
        agent_id = await env.agent_id(name)
        return {label: await env.create_session(agent_id) for label in sizes}


async def phase_measure(db_uri: str, sessions: dict[str, str], turns: int) -> dict[str, Any]:
    results: dict[str, Any] = {}
    async with PersistentArtifactsEnv(
        with_runner=True, database_uri=db_uri, artifact_dir=_artifact_dir(db_uri)
    ) as env:
        await env.set_mock_fallback(_REPLY)
        assert env.client is not None
        runner_pid = env._runner_proc.pid if env._runner_proc else None
        stats_client = httpx.AsyncClient(base_url=env.base_url, timeout=60)
        try:
            for label, sid in sessions.items():
                bound = await env.client.patch(f"/v1/sessions/{sid}", json={"runner_id": env.runner_id})
                bound.raise_for_status()
                started = time.perf_counter()
                await env.drive_turn(sid, "first turn on this runner")
                first_ms = (time.perf_counter() - started) * 1000
                first_llm = await _llm_request_bytes(env)
                rows = []
                for i in range(turns):
                    s0 = await _stats(stats_client)
                    r0 = _tree_cpu(runner_pid) if runner_pid else 0.0
                    t0 = time.perf_counter()
                    await env.drive_turn(sid, f"warm turn {i}")
                    wall = (time.perf_counter() - t0) * 1000
                    r1 = _tree_cpu(runner_pid) if runner_pid else 0.0
                    s1 = await _stats(stats_client)
                    rows.append(
                        {
                            "wall_ms": wall,
                            "server_cpu_ms": (s1["cpu_seconds"] - s0["cpu_seconds"]) * 1000,
                            "sql_statements": s1["statements"] - s0["statements"],
                            "runner_cpu_ms": (r1 - r0) * 1000,
                            "llm_request_bytes": await _llm_request_bytes(env),
                        }
                    )
                walls = [r["wall_ms"] for r in rows]
                results[label] = {
                    "session_id": sid,
                    "first_turn_ms": round(first_ms, 1),
                    "first_turn_llm_request_bytes": first_llm,
                    "n": len(rows),
                    "p50_ms": round(pct(walls, 0.5), 1),
                    "p95_ms": round(pct(walls, 0.95), 1),
                    "server_cpu_p50_ms": round(pct([r["server_cpu_ms"] for r in rows], 0.5), 1),
                    "runner_cpu_p50_ms": round(pct([r["runner_cpu_ms"] for r in rows], 0.5), 1),
                    "sql_statements_p50": statistics.median(r["sql_statements"] for r in rows),
                    "llm_request_bytes_p50": statistics.median(
                        r["llm_request_bytes"] or 0 for r in rows
                    ),
                    "rows": rows,
                }
                summary = {k: v for k, v in results[label].items() if k != "rows"}
                print(f"  {label}: {json.dumps(summary)}", flush=True)
        finally:
            await stats_client.aclose()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-uri", required=True)
    parser.add_argument("--account-sessions", type=int, default=2000)
    parser.add_argument("--sizes", default="small:0,small:50,small:2000,small:20000,large:2000")
    parser.add_argument("--turns", type=int, default=15)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    sizes = args.sizes.split(",")
    base_seed.seed(args.database_uri, sessions=args.account_sessions, items_per_session=20)
    sessions = asyncio.run(phase_create(args.database_uri, sizes))
    conv = SqlAlchemyConversationStore(args.database_uri)
    seeded: dict[str, int] = {}
    for index, label in enumerate(sizes):
        profile, count = label.split(":")
        seeded[label] = (
            append_items(conv, sessions[label], int(count), profile, rng_seed=7000 + index)
            if int(count)
            else 0
        )
        print(f"turn: {label} seeded {seeded[label]} items")
    random.seed(0)
    results = asyncio.run(phase_measure(args.database_uri, sessions, args.turns))
    for label in results:
        results[label]["seeded_items"] = seeded[label]
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"database_uri": args.database_uri, "results": results}, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
