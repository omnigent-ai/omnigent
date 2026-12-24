"""Scaling benchmark: how common reads grow with account and session size.

Boots a real ``omnigent server`` (via ``BenchEnvironment``) against a corpus
seeded by ``seed_huge.py`` and times, per op, the exact requests the web UI
makes (query params copied from ``web/src``):

- sidebar list  ``GET /v1/sessions?order=desc&sort_by=updated_at&limit=30&visibility=mine&expand_families=true``
  (``web/src/hooks/useConversations.ts`` fetchConversationsPage, page size from appConfig)
- pinned list   same + ``pinned=true`` (fetchPinnedScope)
- projects      ``GET /v1/sessions/projects``
- search        ``GET /v1/sessions?...&visibility=all&search_query=Q`` (no expand_families)
- open session  ``GET /v1/sessions/{id}?include_items=false&include_liveness=false&include_usage=false&refresh_state=true``
  (getSessionSlim) in parallel with ``GET /v1/sessions/{id}/items?limit=100&order=desc``
  (fetchSessionItemsPage, INITIAL_WINDOW_ITEMS)
- default snapshot ``GET /v1/sessions/{id}`` (include_items defaults true; CLI/SDK shape)
- stream        ``GET /v1/sessions/{id}/stream`` -> time to headers / first SSE line

Per sample it records wall ms, wire bytes, decoded bytes, Content-Encoding,
locally-computed gzip size, and (from the bench-only debug router) server CPU
seconds and SQL statements for that request.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import httpx

import dev.benchmarks.omnigent.environment as bench_env
from dev.benchmarks.e2e.huge.seed_huge import sidecar_path
from dev.benchmarks.omnigent.environment import BenchEnvironment

RESULTS_DIR = Path("/mnt/project-files/perf-bench/huge/")
bench_env._DEBUG_ROUTER_MODULE = "dev.benchmarks.e2e.huge.debug_router"

SIDEBAR_PARAMS = {
    "order": "desc",
    "sort_by": "updated_at",
    "limit": "30",
    "visibility": "mine",
    "expand_families": "true",
}
SLIM_PARAMS = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
    "refresh_state": "true",
}
# Browser-like: browsers always advertise gzip/br.
BROWSER_HEADERS = {"Accept-Encoding": "gzip, deflate, br"}


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return float("nan")
    k = (len(ordered) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


class Prober:
    """Sequential HTTP prober that attributes server CPU/SQL to each request."""

    def __init__(self, env: BenchEnvironment) -> None:
        self.env = env
        self.client = httpx.AsyncClient(
            base_url=env.base_url, timeout=600.0, headers=BROWSER_HEADERS
        )
        self.stats_overhead = {"cpu_seconds": 0.0, "statements": 0.0}

    async def close(self) -> None:
        await self.client.aclose()

    async def stats(self) -> dict[str, Any]:
        resp = await self.client.get("/debug/huge/stats")
        resp.raise_for_status()
        return resp.json()

    async def calibrate(self) -> None:
        """Measure what one stats poll itself costs, to subtract it."""
        cpu: list[float] = []
        for _ in range(10):
            a = await self.stats()
            b = await self.stats()
            cpu.append(b["cpu_seconds"] - a["cpu_seconds"])
        self.stats_overhead["cpu_seconds"] = statistics.median(cpu)

    async def sample(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        before = await self.stats()
        started = time.perf_counter()
        resp = await self.client.request(method, url, **kwargs)
        body = resp.content
        wall_ms = (time.perf_counter() - started) * 1000
        after = await self.stats()
        resp.raise_for_status()
        return {
            "wall_ms": wall_ms,
            "status": resp.status_code,
            "wire_bytes": resp.num_bytes_downloaded,
            "raw_bytes": len(body),
            "content_encoding": resp.headers.get("content-encoding"),
            "server_cpu_ms": max(
                0.0,
                (after["cpu_seconds"] - before["cpu_seconds"] - self.stats_overhead["cpu_seconds"])
                * 1000,
            ),
            "sql_statements": after["statements"] - before["statements"],
            "sql_ms": (after["sql_seconds"] - before["sql_seconds"]) * 1000,
            "_body": body,
        }

    async def stream_first_event(self, session_id: str) -> dict[str, Any]:
        """Open the SSE stream; time headers, first line and first ``data:`` line."""
        started = time.perf_counter()
        out: dict[str, Any] = {}
        async with self.client.stream(
            "GET",
            f"/v1/sessions/{session_id}/stream",
            headers={"Accept": "text/event-stream"},
        ) as resp:
            out["headers_ms"] = (time.perf_counter() - started) * 1000
            out["content_encoding"] = resp.headers.get("content-encoding")
            got_bytes = 0
            async def _read() -> None:
                nonlocal got_bytes
                async for line in resp.aiter_lines():
                    got_bytes += len(line) + 1
                    if "first_line_ms" not in out:
                        out["first_line_ms"] = (time.perf_counter() - started) * 1000
                    if line.startswith("data:"):
                        out["first_data_ms"] = (time.perf_counter() - started) * 1000
                        out["first_data_preview"] = line[:120]
                        return

            try:
                await asyncio.wait_for(_read(), timeout=3.0)
            except TimeoutError:
                out["timed_out_waiting_data"] = True
            out["bytes_until_first_data"] = got_bytes
        out["wall_ms"] = out.get("first_data_ms", out.get("first_line_ms", out["headers_ms"]))
        return out


def summarize(samples: list[dict[str, Any]]) -> dict[str, Any]:
    first = samples[0]
    body = first.pop("_body", b"")
    for s in samples[1:]:
        s.pop("_body", None)
    walls = [s["wall_ms"] for s in samples]
    summary: dict[str, Any] = {
        "n": len(samples),
        "p50_ms": round(pct(walls, 0.5), 2),
        "p95_ms": round(pct(walls, 0.95), 2),
        "max_ms": round(max(walls), 2),
    }
    if "server_cpu_ms" in first:
        cpus = [s["server_cpu_ms"] for s in samples]
        summary.update(
            {
                "server_cpu_p50_ms": round(pct(cpus, 0.5), 2),
                "sql_statements": statistics.median(s["sql_statements"] for s in samples),
                "sql_ms_p50": round(pct([s["sql_ms"] for s in samples], 0.5), 2),
                "raw_bytes": first["raw_bytes"],
                "wire_bytes": first["wire_bytes"],
                "content_encoding": first["content_encoding"],
            }
        )
        if body:
            t0 = time.perf_counter()
            gz6 = len(gzip.compress(body, 6))
            gz_ms = (time.perf_counter() - t0) * 1000
            summary.update(
                {
                    "gzip6_bytes": gz6,
                    "gzip6_ratio": round(len(body) / gz6, 1) if gz6 else None,
                    "gzip6_cpu_ms": round(gz_ms, 2),
                }
            )
            t0 = time.perf_counter()
            gz1 = len(gzip.compress(body, 1))
            summary.update(
                {
                    "gzip1_bytes": gz1,
                    "gzip1_cpu_ms": round((time.perf_counter() - t0) * 1000, 2),
                }
            )
            try:
                summary["rows_returned"] = len(json.loads(body).get("data") or [])
            except (ValueError, AttributeError):
                pass
    else:
        for key in ("headers_ms", "first_line_ms", "first_data_ms"):
            vals = [s[key] for s in samples if key in s]
            if vals:
                summary[f"{key}_p50"] = round(pct(vals, 0.5), 2)
                summary[f"{key}_p95"] = round(pct(vals, 0.95), 2)
        summary["first_data_preview"] = first.get("first_data_preview")
        summary["content_encoding"] = first.get("content_encoding")
        summary["timed_out_waiting_data"] = sum(1 for s in samples if s.get("timed_out_waiting_data"))
    return summary


async def run_op(
    name: str, factory: Any, samples: int, warmup: int, slow_cap_ms: float
) -> dict[str, Any]:
    for _ in range(warmup):
        result = await factory()
        result.pop("_body", None)
        if result["wall_ms"] > slow_cap_ms:
            break
    collected: list[dict[str, Any]] = []
    for i in range(samples):
        collected.append(await factory())
        # Very slow ops (multi-second) get a reduced sample count; reported in n.
        if i >= 4 and collected[0]["wall_ms"] > slow_cap_ms:
            break
    summary = summarize(collected)
    print(f"  {name}: {json.dumps(summary)}", flush=True)
    return summary


async def account_ops(
    prober: Prober, samples: int, warmup: int, slow_cap_ms: float
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    first = await prober.client.get("/v1/sessions", params=SIDEBAR_PARAMS)
    first.raise_for_status()
    page = first.json()
    after = page.get("last_id")
    # A typical seeded session (not one of the big sidecar sessions).
    sid = next(
        (row["id"] for row in page["data"] if str(row.get("title", "")).startswith("bench session")),
        page["data"][0]["id"],
    )

    async def op(params: dict[str, str], path: str = "/v1/sessions") -> dict[str, Any]:
        return await prober.sample("GET", path, params=params)

    ops: dict[str, Any] = {
        "list_sidebar_mine": lambda: op(SIDEBAR_PARAMS),
        "list_sidebar_page2": lambda: op({**SIDEBAR_PARAMS, "after": after}),
        "list_sidebar_shared": lambda: op({**SIDEBAR_PARAMS, "visibility": "shared"}),
        "list_pinned": lambda: op({**SIDEBAR_PARAMS, "pinned": "true"}),
        "list_projects": lambda: op({}, "/v1/sessions/projects"),
    }
    base = {k: v for k, v in SIDEBAR_PARAMS.items() if k != "expand_families"}
    base["visibility"] = "all"
    for label, term in (("common", "runner"), ("rare", "elicitation race"), ("miss", "zzqxjv")):
        ops[f"search_{label}"] = (lambda t: lambda: op({**base, "search_query": t}))(term)
    ops["palette_search_common"] = lambda: op(
        {**base, "limit": "10", "include_archived": "true", "search_query": "runner"}
    )
    ops["get_session_slim"] = lambda: op(SLIM_PARAMS, f"/v1/sessions/{sid}")
    ops["items_first_window"] = lambda: op(
        {"limit": "100", "order": "desc"}, f"/v1/sessions/{sid}/items"
    )
    for name, factory in ops.items():
        try:
            out[name] = await run_op(name, factory, samples, warmup, slow_cap_ms)
        except Exception as exc:  # noqa: BLE001 - record and continue
            out[name] = {"error": repr(exc)[:400]}
            print(f"  {name}: ERROR {exc!r}", flush=True)
    out["stream_first_event"] = await run_op(
        "stream_first_event", lambda: prober.stream_first_event(sid), samples, 1, slow_cap_ms
    )
    return out


async def session_ops(
    prober: Prober,
    session_id: str,
    samples: int,
    warmup: int,
    slow_cap_ms: float,
    include_default_snapshot: bool,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    first = await prober.client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": "100", "order": "desc"}
    )
    first.raise_for_status()
    cursor = first.json().get("last_id")

    async def op(params: dict[str, str], suffix: str = "") -> dict[str, Any]:
        return await prober.sample("GET", f"/v1/sessions/{session_id}{suffix}", params=params)

    async def open_parallel() -> dict[str, Any]:
        """The web open: slim snapshot + first items window, concurrently."""
        started = time.perf_counter()
        a, b = await asyncio.gather(
            prober.client.get(f"/v1/sessions/{session_id}", params=SLIM_PARAMS),
            prober.client.get(
                f"/v1/sessions/{session_id}/items", params={"limit": "100", "order": "desc"}
            ),
        )
        _ = a.content, b.content
        a.raise_for_status()
        b.raise_for_status()
        return {"wall_ms": (time.perf_counter() - started) * 1000}

    ops: dict[str, Any] = {
        "get_session_slim": lambda: op(SLIM_PARAMS),
        "items_first_window": lambda: op({"limit": "100", "order": "desc"}, "/items"),
        "items_older_page": lambda: op(
            {"limit": "100", "order": "desc", "after": cursor}, "/items"
        ),
        "items_rewind_prompts": lambda: op(
            {"limit": "50", "order": "desc", "type": "message"}, "/items"
        ),
        "get_session_usage": lambda: op(
            {
                "include_items": "false",
                "include_liveness": "false",
                "include_usage": "true",
                "refresh_state": "false",
            }
        ),
    }
    if include_default_snapshot:
        ops["get_session_default"] = lambda: op({})
    for name, factory in ops.items():
        try:
            out[name] = await run_op(name, factory, samples, warmup, slow_cap_ms)
        except Exception as exc:  # noqa: BLE001 - record and continue
            out[name] = {"error": repr(exc)[:400]}
            print(f"  {name}: ERROR {exc!r}", flush=True)
    walls = []
    for _ in range(samples):
        walls.append((await open_parallel())["wall_ms"])
    out["web_open_parallel"] = {
        "n": len(walls),
        "p50_ms": round(pct(walls, 0.5), 2),
        "p95_ms": round(pct(walls, 0.95), 2),
    }
    print(f"  web_open_parallel: {out['web_open_parallel']}", flush=True)
    out["stream_first_event"] = await run_op(
        "stream_first_event",
        lambda: prober.stream_first_event(session_id),
        samples,
        1,
        slow_cap_ms,
    )
    return out


async def main_http(args: argparse.Namespace) -> dict[str, Any]:
    report: dict[str, Any] = {"database_uri": args.database_uri, "samples": args.samples}
    async with BenchEnvironment(database_uri=args.database_uri) as env:
        prober = Prober(env)
        try:
            await prober.calibrate()
            report["stats_poll_cpu_ms"] = prober.stats_overhead["cpu_seconds"] * 1000
            if not args.skip_account:
                print("account ops", flush=True)
                report["account"] = await account_ops(
                    prober, args.samples, args.warmup, args.slow_cap_ms
                )
            sidecar = sidecar_path(args.database_uri)
            if args.sessions and sidecar.exists():
                big = json.loads(sidecar.read_text())
                report["sessions"] = {}
                for label in args.sessions.split(","):
                    info = big[label]
                    print(f"session {label} ({info['items']} items)", flush=True)
                    report["sessions"][label] = {
                        "items": info["items"],
                        **await session_ops(
                            prober,
                            str(info["id"]),
                            args.samples,
                            args.warmup,
                            args.slow_cap_ms,
                            include_default_snapshot=label not in args.no_default.split(","),
                        ),
                    }
            report["server_resources"] = env.resource_usage
        finally:
            await prober.close()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-uri", required=True)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--slow-cap-ms", type=float, default=5000.0)
    parser.add_argument("--skip-account", action="store_true")
    parser.add_argument("--sessions", default="", help="comma list of sidecar labels")
    parser.add_argument("--no-default", default="", help="labels to skip default snapshot for")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    report = asyncio.run(main_http(args))
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
