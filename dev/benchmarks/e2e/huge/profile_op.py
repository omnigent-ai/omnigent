"""Profile one request shape against a seeded corpus: SQL shapes + py-spy.

Boots the server on ``--database-uri``, issues the request once to collect the
SQL statement shapes it runs (bench debug router), then records a py-spy
flamegraph/speedscope of the server while repeating it ``--repeat`` times.

    flock /tmp/perfbench.lock uv run --no-sync python -m dev.benchmarks.e2e.huge.profile_op \
        --database-uri sqlite:////tmp/huge/acct2000.db --path /v1/sessions \
        --query 'order=desc&sort_by=updated_at&limit=30&visibility=all&search_query=zzqxjv' \
        --py-spy /tmp/huge/spyvenv/bin/py-spy --out /mnt/project-files/perf-bench/huge/profiles/search_miss
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import time
from collections import Counter
from pathlib import Path

import httpx

import dev.benchmarks.omnigent.environment as bench_env
from dev.benchmarks.omnigent.environment import BenchEnvironment

bench_env._DEBUG_ROUTER_MODULE = "dev.benchmarks.e2e.huge.debug_router"


async def run(args: argparse.Namespace) -> None:
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    async with BenchEnvironment(database_uri=args.database_uri) as env:
        url = f"{args.path}?{args.query}" if args.query else args.path
        async with httpx.AsyncClient(base_url=env.base_url, timeout=600) as client:
            await client.get(url)  # warm caches
            before = (await client.get("/debug/huge/stats", params={"shapes": "true"})).json()
            t0 = time.perf_counter()
            resp = await client.get(url)
            wall = (time.perf_counter() - t0) * 1000
            after = (await client.get("/debug/huge/stats", params={"shapes": "true"})).json()
            shapes = Counter(after["shapes"]) - Counter(before["shapes"])
            shapes.pop(" ".join("SELECT".split()), None)
            report = {
                "url": url,
                "status": resp.status_code,
                "wall_ms": wall,
                "bytes": len(resp.content),
                "statements": after["statements"] - before["statements"] - 0,
                "sql_ms": (after["sql_seconds"] - before["sql_seconds"]) * 1000,
                "cpu_ms": (after["cpu_seconds"] - before["cpu_seconds"]) * 1000,
                "shapes": dict(shapes.most_common()),
            }
            print(json.dumps(report, indent=2))
            out.with_suffix(".sql.json").write_text(json.dumps(report, indent=2))
            if args.py_spy and env._server_proc is not None:
                spy = subprocess.Popen(
                    [
                        args.py_spy,
                        "record",
                        "-p",
                        str(env._server_proc.pid),
                        "-r",
                        "200",
                        "-f",
                        "speedscope",
                        "-o",
                        str(out.with_suffix(".speedscope.json")),
                        "--idle",
                        "--threads",
                    ]
                )
                await asyncio.sleep(1.5)
                for _ in range(args.repeat):
                    await client.get(url)
                spy.send_signal(2)
                spy.wait(timeout=60)
                raw = subprocess.run(
                    [args.py_spy, "dump", "-p", str(env._server_proc.pid)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                del raw


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-uri", required=True)
    parser.add_argument("--path", required=True)
    parser.add_argument("--query", default="")
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--py-spy", default="")
    parser.add_argument("--out", required=True)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
