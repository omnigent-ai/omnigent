"""E2E: listing, reading and copying session files on a slow store don't freeze the server.

The Files panel lists a session's files and reads their metadata, and spawning a
sub-agent copies the parent's files into the child. Each request reads or
writes the ``files`` table, and a copy also reads every source blob and writes
its copy to the artifact store. If those synchronous calls run on the server's
event loop, a slow database or disk turns each request into a stall of every
request and socket message the server handles.

The server is real and runs on SQLite with the local artifact store. A
bootstrap fault slows two things once the test writes their delay file:
statements on the ``files`` table, and artifact blob reads and writes. Every
slowed call records whether it ran on the server's event loop; nothing else is
slowed. While a probe GETs ``/health`` back to back, no slowed call may run on
the loop, and every probe call that overlaps a request must answer within the
limit. Then, with the fault off and no probe running, a series of copies must
cost the event loop little CPU. That budget is checked only in the CPU lane
(``OMNIGENT_CPU_BUDGETS=1``).

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_session_file_routes_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.cpu_budget import cpu_budgets_enabled
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.session import bundle_files, create_sub_agent_sessions, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. The delay file is read per call, so setup runs
# at full speed. A reporter thread also publishes the event-loop thread's CPU time.
_SLOW_FILE_STORE_BOOTSTRAP = """
import json
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

from omnigent.stores.artifact_store.local import LocalArtifactStore

_DELAY_FILE = os.environ["E2E_FILE_STORE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_SLOW_FILE_STORE_HITS_FILE"]
_LOOP_CPU_FILE = os.environ["E2E_LOOP_CPU_FILE"]
_FILES_STATEMENT = re.compile(
    r'^\\s*(SELECT\\b.*\\bFROM\\s+"?files"?\\b|INSERT\\s+INTO\\s+"?files"?\\b)',
    re.IGNORECASE | re.DOTALL,
)
_loop_threads = []


def _slow(kind):
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {kind} {where}\\n")
    time.sleep(seconds)


@event.listens_for(Engine, "before_cursor_execute")
def _slow_files_statement(conn, cursor, statement, parameters, context, executemany):
    if _FILES_STATEMENT.search(statement):
        _slow("files_sql")


def _slowed(method):
    def slowed(self, *args, **kwargs):
        _slow("blob_io")
        return method(self, *args, **kwargs)

    return slowed


LocalArtifactStore.get = _slowed(LocalArtifactStore.get)
LocalArtifactStore.put = _slowed(LocalArtifactStore.put)

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.append(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread


def _report_loop_cpu():
    while True:
        if _loop_threads:
            clock = time.pthread_getcpuclockid(_loop_threads[0])
            stats = {"loop_cpu_s": time.clock_gettime(clock), "at": time.time()}
            with open(_LOOP_CPU_FILE + ".tmp", "w") as out:
                out.write(json.dumps(stats))
            os.replace(_LOOP_CPU_FILE + ".tmp", _LOOP_CPU_FILE)
        time.sleep(0.02)


threading.Thread(target=_report_loop_cpu, daemon=True).start()

from omnigent.cli import main

main()
"""
_DELAY_S = 1.0
# A healthy call answers in milliseconds while a request waits on the slow call;
# a slowed call on the loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_FILES_PER_COPY = 3
_TIMED_COPIES = 10
# The event loop's CPU for one copy of three small files, idle time subtracted.
# Reading the sources and writing the copies' rows and blobs on the loop cost about
# 15 ms per copy; off the loop it's about 3 ms.
_MAX_LOOP_CPU_PER_COPY_S = 0.007


class _SlowFileStore:
    """The test's handles on the bootstrap fault and the loop CPU reporter."""

    def __init__(self, root: Path) -> None:
        self.delay = root / "file-store-delay-seconds"
        self.hits = root / "slow-file-store-hits"
        self.loop_cpu = root / "loop-cpu.json"

    @property
    def env(self) -> dict[str, str]:
        return {
            "E2E_FILE_STORE_DELAY_FILE": str(self.delay),
            "E2E_SLOW_FILE_STORE_HITS_FILE": str(self.hits),
            "E2E_LOOP_CPU_FILE": str(self.loop_cpu),
        }

    def hits_between(self, start: float, end: float) -> list[tuple[str, str]]:
        """Slowed calls that started in ``[start, end]``: ``(kind, loop|worker)``."""
        if not self.hits.exists():
            return []
        rows = (line.split() for line in self.hits.read_text().splitlines() if line.strip())
        return [(kind, where) for at, kind, where in rows if start <= float(at) <= end]

    def loop_cpu_s(self) -> tuple[float, float]:
        """The loop thread's CPU seconds and the reading's time, after the next report."""
        time.sleep(0.1)
        stats = json.loads(self.loop_cpu.read_text())
        return stats["loop_cpu_s"], stats["at"]


@dataclass(frozen=True)
class _TimedCall:
    """One request made while the fault is on, with its probe window."""

    label: str
    response: httpx.Response
    hits: list[tuple[str, str]]
    window: ProbeWindow


def _timed(
    label: str,
    store: _SlowFileStore,
    health: ResponsivenessProbe,
    request: Callable[[], httpx.Response],
) -> _TimedCall:
    """Make *request* while the fault slows file-store calls; record what overlapped it."""
    # Atomic switch-on: a call reading the file never sees it half-written.
    staged = store.delay.with_name(store.delay.name + ".tmp")
    staged.write_text(str(_DELAY_S))
    os.replace(staged, store.delay)
    started, started_wall = ResponsivenessProbe.mark(), time.time()
    try:
        response = request()
        ended, ended_wall = ResponsivenessProbe.mark(), time.time()
    finally:
        store.delay.unlink(missing_ok=True)
    window = health.window(started, ended, label=f"GET /health while {label}")
    return _TimedCall(label, response, store.hits_between(started_wall, ended_wall), window)


def _loop_problem(call: _TimedCall, kinds: set[str]) -> str | None:
    """Why *call* fails, or ``None``: it must hit every one of *kinds*, never on the
    loop, and keep every overlapping probe call fast."""
    print(json.dumps({"request": call.label, "slowed": call.hits, **call.window.as_dict()}))
    missing = kinds - {kind for kind, _ in call.hits}
    if missing:
        return f"expected slowed {sorted(missing)} calls while {call.label}, saw {call.hits}"
    on_loop = [hit for hit in call.hits if hit[1] == "loop"]
    if on_loop:
        return (
            f"slowed file-store calls ran on the event loop while {call.label}: {on_loop} "
            f"(expected none); all: {call.hits}\n{call.window.describe()}"
        )
    try:
        assert_responsive(
            call.window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS
        )
    except AssertionError as stalled:
        return str(stalled)
    return None


def _create_session(client: httpx.Client) -> tuple[str, str]:
    """Create a session from an uploaded openai-agents bundle; return ``(session, agent)``."""
    name = f"file-routes-{uuid.uuid4().hex[:6]}"
    spec = {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    snapshot = client.get(f"/v1/sessions/{session_id}")
    snapshot.raise_for_status()
    return session_id, str(snapshot.json()["agent_id"])


def _upload(client: httpx.Client, session_id: str, name: str) -> str:
    uploaded = client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": (name, f"notes for {name}\n".encode() * 256, "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    return str(uploaded.json()["id"])


@pytest.mark.min_server_version("0.26.0")
def test_listing_reading_and_copying_files_on_a_slow_store_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    store = _SlowFileStore(tmp_path)
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_FILE_STORE_BOOTSTRAP,
            env=store.env,
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        parent, agent_id = _create_session(client)
        (child,) = create_sub_agent_sessions(client, agent_id=agent_id, parent_id=parent, count=1)
        file_ids = [_upload(client, parent, f"notes-{i}.txt") for i in range(_FILES_PER_COPY)]

        # Event-loop CPU per copy, measured first: fault off and no probe running.
        client.post(
            f"/v1/sessions/{child}/resources/files:copy",
            json={"source_session_id": parent, "file_ids": file_ids},
        ).raise_for_status()
        idle_before, idle_start = store.loop_cpu_s()
        time.sleep(2.0)
        idle_after, idle_end = store.loop_cpu_s()
        idle_rate = (idle_after - idle_before) / (idle_end - idle_start)
        cpu_before, started = store.loop_cpu_s()
        for _ in range(_TIMED_COPIES):
            client.post(
                f"/v1/sessions/{child}/resources/files:copy",
                json={"source_session_id": parent, "file_ids": file_ids},
            ).raise_for_status()
        cpu_after, ended = store.loop_cpu_s()
        loop_cpu_per_copy_s = (
            (cpu_after - cpu_before) - idle_rate * (ended - started)
        ) / _TIMED_COPIES
        print(json.dumps({"loop_cpu_ms_per_copy": round(loop_cpu_per_copy_s * 1000, 3)}))

        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            listing = _timed(
                "listing the session's files",
                store,
                health,
                lambda: client.get(f"/v1/sessions/{parent}/resources/files"),
            )
            reading = _timed(
                "reading a file's metadata",
                store,
                health,
                lambda: client.get(f"/v1/sessions/{parent}/resources/files/{file_ids[0]}"),
            )
            copying = _timed(
                f"copying {_FILES_PER_COPY} files into a sub-agent",
                store,
                health,
                lambda: client.post(
                    f"/v1/sessions/{child}/resources/files:copy",
                    json={"source_session_id": parent, "file_ids": file_ids},
                ),
            )

        # Positive evidence: each request did its job.
        assert listing.response.status_code == 200, listing.response.text
        assert {item["id"] for item in listing.response.json()["data"]} == set(file_ids)
        assert reading.response.status_code == 200, reading.response.text
        assert reading.response.json()["id"] == file_ids[0]
        assert copying.response.status_code == 200, copying.response.text
        copied = {entry["new_id"] for entry in copying.response.json()["mapping"].values()}
        assert len(copied) == _FILES_PER_COPY
        child_files = client.get(f"/v1/sessions/{child}/resources/files").json()["data"]
        assert copied <= {item["id"] for item in child_files}

        problems = [
            problem
            for call, kinds in (
                (listing, {"files_sql"}),
                (reading, {"files_sql"}),
                (copying, {"files_sql", "blob_io"}),
            )
            if (problem := _loop_problem(call, kinds))
        ]
        assert not problems, "\n\n".join(problems)
        if cpu_budgets_enabled():
            assert loop_cpu_per_copy_s <= _MAX_LOOP_CPU_PER_COPY_S, (
                f"each copy of {_FILES_PER_COPY} files cost the event loop "
                f"{loop_cpu_per_copy_s * 1000:.1f} ms of CPU "
                f"(budget {_MAX_LOOP_CPU_PER_COPY_S * 1000:.0f} ms)"
            )
