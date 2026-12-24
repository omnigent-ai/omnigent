"""Micro-benchmark: openai SDK request-body transform for one captured turn request.

    python -m dev.benchmarks.e2e.hops.transform_micro RUN_DIR/llm_request.json
"""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time

from openai._utils import async_maybe_transform
from openai.types.responses import response_create_params


async def main(path: str) -> None:
    body = json.load(open(path))
    body.pop("stream", None)
    raw = json.dumps(body)
    print(f"request bytes={len(raw)} tools={len(body.get('tools') or [])} input_items={len(body.get('input') or [])}")
    for label, data in (("full request", body), ("tools only", {"model": body.get("model"), "tools": body.get("tools")}),
                        ("no tools", {k: v for k, v in body.items() if k != "tools"})):
        times = []
        for _ in range(30):
            start = time.perf_counter()
            await async_maybe_transform(data, response_create_params.ResponseCreateParamsStreaming)
            times.append((time.perf_counter() - start) * 1000)
        times = times[5:]
        print(f"{label:13s} transform p50 {statistics.median(times):.2f} ms  min {min(times):.2f} ms")
    times = []
    for _ in range(30):
        start = time.perf_counter()
        json.dumps(body)
        times.append((time.perf_counter() - start) * 1000)
    print(f"json.dumps alone p50 {statistics.median(times[5:]):.2f} ms")
    # History growth: the same request with its input items repeated.
    for mult in (4, 16):
        grown = dict(body)
        grown["input"] = list(body.get("input") or []) * mult
        times = []
        for _ in range(12):
            start = time.perf_counter()
            await async_maybe_transform(grown, response_create_params.ResponseCreateParamsStreaming)
            times.append((time.perf_counter() - start) * 1000)
        dump = []
        for _ in range(12):
            start = time.perf_counter()
            json.dumps(grown)
            dump.append((time.perf_counter() - start) * 1000)
        print(
            f"input_items={len(grown['input'])}: transform p50 {statistics.median(times[2:]):.1f} ms, "
            f"json.dumps p50 {statistics.median(dump[2:]):.2f} ms"
        )


asyncio.run(main(sys.argv[1]))
