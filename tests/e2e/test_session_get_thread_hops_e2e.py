"""E2E: a session snapshot read makes a fixed, small number of worker-thread hops.

``GET /v1/sessions/{id}`` is the busiest session read: every open session view
polls it. Each synchronous read it makes goes through ``asyncio.to_thread``, and
each hop costs two handoffs of the interpreter lock plus a wait in the default
executor's queue, which dominates the request's time on a busy server. Several of
the snapshot's reads did almost no work yet each took its own hop, one after the
other.

This boots a real ``omnigent server`` on SQLite and a real runner connected over
the runner tunnel, creates a session from an uploaded openai-agents bundle and
binds it to the runner. A server bootstrap (identical on every branch) wraps
``asyncio.to_thread``, which ``to_thread_joined`` also goes through, with a
counter that calls straight through. Every HTTP request records the hops that its
own handler task starts; the hop is counted when the ``to_thread`` coroutine is
created, so one handed to ``ensure_future`` (as ``to_thread_joined`` does) still
counts for the task that started it. Hops started by tasks the request spawns
(background model-option refreshes, for example) are deliberately excluded from
the assertion, because when they run is not tied to the request; they are recorded
separately and printed.

After two warm-up reads, every snapshot read, with the default query and with the
web chat's (no items, liveness or usage), must make at most ``MAX_HOPS`` hops,
and must return the same session as before: id, agent, harness, model, context
window and items.

Run:
    uv run --no-sync pytest tests/e2e/test_session_get_thread_hops_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    compat_server_python,
    meets_min_server_version,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

pytestmark = pytest.mark.min_server_version("0.26.0")

_REPO = Path(__file__).resolve().parents[2]
_MIN_SERVER_VERSION = "0.26.0"
_ROUTE = "/v1/sessions/{session_id}"
# Hops one snapshot read may make: the authorized inputs, the routing reads, the
# spec reads and the overlay reads.
MAX_HOPS = 4
_READS_PER_QUERY = 3
_WARMUP_READS = 2
_QUERIES = {
    "default": {},
    "web chat": {
        "include_items": "false",
        "include_liveness": "false",
        "include_usage": "false",
    },
}

_COUNT_THREAD_HOPS_BOOTSTRAP = """
import asyncio
import contextvars
import functools
import json
import os

import fastapi.routing

_HOPS_FILE = os.environ["E2E_THREAD_HOPS_FILE"]
_request = contextvars.ContextVar("e2e_thread_hops", default=None)
_to_thread = asyncio.to_thread


def _name(func):
    while isinstance(func, functools.partial):
        func = func.func
    return getattr(func, "__qualname__", None) or type(func).__name__


def _counting_to_thread(func, /, *args, **kwargs):
    # Counted when the coroutine is created, in the task that creates it.
    record = _request.get()
    if record is not None:
        own = asyncio.current_task() is record["task"]
        record["hops" if own else "spawned"].append(_name(func))
    return _to_thread(func, *args, **kwargs)


asyncio.to_thread = _counting_to_thread
# Wrap APIRoute.handle, not starlette's Route.handle: on fastapi 0.162
# APIRoute dispatches included routes through its own handle (which calls
# the effective route context's ASGI app directly), so the starlette
# method never runs for them.
_handle = fastapi.routing.APIRoute.handle


async def _handle_counting(self, scope, receive, send):
    if scope["type"] != "http":
        return await _handle(self, scope, receive, send)
    record = {"task": asyncio.current_task(), "hops": [], "spawned": []}
    token = _request.set(record)
    try:
        await _handle(self, scope, receive, send)
    finally:
        _request.reset(token)
        # The prefix-applied template when the route is served through an
        # include (its original path lacks the include prefix on 0.162).
        fastapi_scope = scope.get("fastapi")
        effective = (
            fastapi_scope.get("effective_route_context")
            if isinstance(fastapi_scope, dict)
            else None
        )
        row = {
            "method": scope["method"],
            "route": getattr(effective, "path", None) or self.path,
            "query": scope.get("query_string", b"").decode(),
            "hops": record["hops"],
            "spawned": list(record["spawned"]),
        }
        with open(_HOPS_FILE, "a") as hops_file:
            hops_file.write(json.dumps(row) + "\\n")


fastapi.routing.APIRoute.handle = _handle_counting

from omnigent.cli import main

main()
"""


@dataclass(frozen=True)
class Read:
    """One snapshot read: its query, the hops its handler started, and the response."""

    query: str
    hops: list[str]
    spawned: list[str]
    body: dict[str, object]


def _spec(name: str) -> dict[str, object]:
    return {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": "gpt-4o",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }


def _hop_rows(hops_file: Path) -> list[dict[str, object]]:
    if not hops_file.exists():
        return []
    return [json.loads(line) for line in hops_file.read_text().splitlines() if line.strip()]


def _await_snapshot_rows(hops_file: Path, count: int) -> list[dict[str, object]]:
    """Return the snapshot GETs' hop rows once ``count`` have been recorded.

    The server writes a request's row after its response has gone out, so the
    last row can land just after the client has read the body.
    """
    deadline = time.monotonic() + 30.0
    while True:
        rows = [
            row
            for row in _hop_rows(hops_file)
            if row["method"] == "GET" and row["route"] == _ROUTE
        ]
        if len(rows) >= count or time.monotonic() > deadline:
            return rows
        time.sleep(0.05)


@pytest.fixture(scope="module")
def reads(tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[Read]]:
    """Read one bound session's snapshot repeatedly; the tests judge the reads."""
    # The module fixture is set up before the marker's autouse skip runs.
    compat_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        compat_version, _MIN_SERVER_VERSION
    ):
        pytest.skip(f"pinned server {compat_version} predates the folded snapshot reads")
    root = tmp_path_factory.mktemp("session-get-hops")
    hops_file = root / "thread-hops.jsonl"
    # The runner's sockets live under its TMPDIR; keep it short for AF_UNIX.
    runner_tmp = tempfile.mkdtemp(prefix="sghop-")
    try:
        with (
            server_runner(
                root / "stack",
                server_bootstrap=_COUNT_THREAD_HOPS_BOOTSTRAP,
                server_env={"E2E_THREAD_HOPS_FILE": str(hops_file)},
                server_cwd=_REPO,
            ) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            name = f"hop-count-{uuid.uuid4().hex[:6]}"
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"config.yaml": yaml.safe_dump(_spec(name)).encode()}),
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            )
            created.raise_for_status()
            session_id = str(created.json()["session_id"])
            bind_session_runner(client.patch, "", session_id, stack.runner_id)

            measured: list[Read] = []
            # Snapshot GETs recorded so far (none are expected before the warm-up).
            recorded = len(_await_snapshot_rows(hops_file, 0))
            for label, params in _QUERIES.items():
                for _ in range(_WARMUP_READS):
                    client.get(f"/v1/sessions/{session_id}", params=params).raise_for_status()
                recorded += _WARMUP_READS
                _await_snapshot_rows(hops_file, recorded)
                bodies = []
                for _ in range(_READS_PER_QUERY):
                    response = client.get(f"/v1/sessions/{session_id}", params=params)
                    response.raise_for_status()
                    bodies.append(response.json())
                rows = _await_snapshot_rows(hops_file, recorded + _READS_PER_QUERY)[recorded:]
                recorded += _READS_PER_QUERY
                assert len(rows) == _READS_PER_QUERY, rows
                for row, body in zip(rows, bodies, strict=True):
                    print(json.dumps({"session_get_hops": label, **row}))
                    measured.append(Read(label, row["hops"], row["spawned"], body))
            yield measured
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)


@pytest.mark.parametrize("query", list(_QUERIES))
def test_a_snapshot_read_makes_at_most_max_hops(reads: list[Read], query: str) -> None:
    """Every warm snapshot read makes the same small number of worker-thread hops."""
    counts = [len(read.hops) for read in reads if read.query == query]
    hops = next(read.hops for read in reads if read.query == query)
    assert len(set(counts)) == 1, f"{query} reads made different hop counts: {counts}"
    assert counts[0] <= MAX_HOPS, (
        f"GET {_ROUTE} ({query} query) made {counts[0]} worker-thread hops per request, "
        f"expected at most {MAX_HOPS}: {hops}"
    )


@pytest.mark.parametrize("query", list(_QUERIES))
def test_the_snapshot_still_describes_the_session(reads: list[Read], query: str) -> None:
    """The folded reads return the same session: identity, agent, harness and model."""
    bodies = [read.body for read in reads if read.query == query]
    first = bodies[0]
    assert first["agent_name"], first
    assert first["harness"] == "openai-agents", first
    assert first["llm_model"] == "gpt-4o", first
    assert isinstance(first["context_window"], int) and first["context_window"] > 0, first
    for body in bodies[1:]:
        for key in ("id", "agent_name", "harness", "llm_model", "context_window", "items"):
            assert body[key] == first[key], (key, body[key], first[key])
