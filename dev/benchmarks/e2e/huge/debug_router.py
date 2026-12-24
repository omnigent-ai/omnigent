"""Bench-only debug router: SQL statement counter + server CPU clock.

Loaded into the benchmark server via ``debug_router_modules`` (dev/ only, never
shipped). Re-exports the shared request-counter router and adds
``GET /debug/huge/stats``: cumulative SQL statements, SQL wall time, rows
fetched, and the process CPU clock, so a sequential client can diff two reads
around one request to get per-request SQL count and server CPU.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from typing import Any

from fastapi import APIRouter
from sqlalchemy import event
from sqlalchemy.engine import Engine

from dev.benchmarks.omnigent.debug_router import DEBUG_ROUTERS as _BASE_ROUTERS

_lock = threading.Lock()
_stats: dict[str, float] = {"statements": 0, "sql_seconds": 0.0}
# Statement text (first 160 chars) -> count, to spot N+1 patterns.
_shapes: Counter[str] = Counter()


@event.listens_for(Engine, "before_cursor_execute")
def _before(conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool) -> None:
    conn.info.setdefault("_huge_t0", []).append(time.perf_counter())


@event.listens_for(Engine, "after_cursor_execute")
def _after(conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool) -> None:
    starts = conn.info.get("_huge_t0") or [time.perf_counter()]
    elapsed = time.perf_counter() - starts.pop()
    with _lock:
        _stats["statements"] += 1
        _stats["sql_seconds"] += elapsed
        _shapes[" ".join(statement.split())[:160]] += 1


router = APIRouter()


@router.get("/stats")
async def stats(shapes: bool = False) -> dict[str, object]:
    """Cumulative SQL counters, process CPU seconds, and RSS."""
    with _lock:
        return {
            "statements": int(_stats["statements"]),
            "sql_seconds": _stats["sql_seconds"],
            "cpu_seconds": time.process_time(),
            "shapes": dict(_shapes) if shapes else {},
        }


DEBUG_ROUTERS: list[tuple[APIRouter, str, list[str]]] = [
    *_BASE_ROUTERS,
    (router, "/debug/huge", ["debug"]),
]
