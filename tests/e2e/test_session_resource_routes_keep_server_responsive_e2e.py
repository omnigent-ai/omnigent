"""E2E: file and terminal resource routes on a slow database don't freeze the server.

Deleting a session file, and creating, transferring or closing a terminal, each
append a ``session.resource.*`` item to the session. Copying files into a
sub-agent first walks the child's parent chain to check that the source is an
ancestor. If those synchronous store calls run on the server's event loop, a
slow database turns each request into a stall of every request and socket
message the server handles.

The server is real and runs on SQLite; the terminal case also runs a real
runner, whose terminals are real tmux panes. A bootstrap fault makes two kinds
of statement slow once the test writes their delay file: inserting a
conversation item (the resource event), and reading a session's stored record
(what the lineage walk reads for each ancestor). Every slowed statement records
whether it ran on the server's event loop. Nothing else is slowed. While a
probe GETs ``/health`` back to back, no slowed statement may run on the loop,
and every probe call that overlaps a request must answer within the limit.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_session_resource_routes_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import (
    bind_session_runner,
    bundle_files,
    create_sub_agent_sessions,
    post_session_bundle,
)

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay files per statement keeps
# setup fast: a delay applies only while the test has written its file.
_SLOW_RESOURCE_STORE_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILES = {
    "item_insert": os.environ["E2E_ITEM_INSERT_DELAY_FILE"],
    "session_read": os.environ["E2E_SESSION_READ_DELAY_FILE"],
}
_HITS_FILE = os.environ["E2E_SLOW_STORE_HITS_FILE"]
_KINDS = (
    (
        "item_insert",
        re.compile(r'^\\s*INSERT\\s+INTO\\s+"?conversation_items"?\\s*\\(', re.IGNORECASE),
    ),
    (
        "session_read",
        re.compile(
            r"^\\s*SELECT\\b.*\\b(?:FROM|JOIN)\\s+omnigent_conversation_metadata\\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)
_loop_threads = set()


@event.listens_for(Engine, "before_cursor_execute")
def _slow_resource_store(conn, cursor, statement, parameters, context, executemany):
    for kind, pattern in _KINDS:
        if pattern.search(statement):
            break
    else:
        return
    try:
        with open(_DELAY_FILES[kind]) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {kind} {where}\\n")
    time.sleep(seconds)


_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_DELAY_S = 1.5
# A healthy call answers in milliseconds while a request waits on the slow
# statement; a slowed statement on the loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5


class _SlowStore:
    """The test's handles on the bootstrap fault."""

    def __init__(self, root: Path) -> None:
        self.item_insert_delay = root / "item-insert-delay-seconds"
        self.session_read_delay = root / "session-read-delay-seconds"
        self.hits = root / "slow-store-hits"

    @property
    def env(self) -> dict[str, str]:
        return {
            "E2E_ITEM_INSERT_DELAY_FILE": str(self.item_insert_delay),
            "E2E_SESSION_READ_DELAY_FILE": str(self.session_read_delay),
            "E2E_SLOW_STORE_HITS_FILE": str(self.hits),
        }

    def hits_between(self, start: float, end: float) -> list[tuple[str, str]]:
        """Slowed statements that started in ``[start, end]``: ``(kind, loop|worker)``."""
        if not self.hits.exists():
            return []
        rows = (line.split() for line in self.hits.read_text().splitlines() if line.strip())
        return [(kind, where) for at, kind, where in rows if start <= float(at) <= end]


@dataclass(frozen=True)
class _TimedCall:
    """One request made while a delay file is in place, with its probe window."""

    label: str
    response: httpx.Response
    hits: list[tuple[str, str]]
    window: ProbeWindow


def _timed(
    label: str,
    delay_file: Path,
    store: _SlowStore,
    health: ResponsivenessProbe,
    request: Callable[[], httpx.Response],
) -> _TimedCall:
    """Make *request* while *delay_file* slows its statements; record what overlapped it."""
    # Atomic switch-on: a statement reading the file never sees it half-written.
    staged = delay_file.with_name(delay_file.name + ".tmp")
    staged.write_text(str(_DELAY_S))
    os.replace(staged, delay_file)
    started, started_wall = ResponsivenessProbe.mark(), time.time()
    try:
        response = request()
        ended, ended_wall = ResponsivenessProbe.mark(), time.time()
    finally:
        delay_file.unlink(missing_ok=True)
    window = health.window(started, ended, label=f"GET /health while {label}")
    return _TimedCall(label, response, store.hits_between(started_wall, ended_wall), window)


def _loop_problem(call: _TimedCall, kind: str, at_least: int) -> str | None:
    """Why *call* fails, or ``None``: it must hit *kind* at least *at_least* times,
    never on the loop, and keep every overlapping probe call fast."""
    print(json.dumps({"request": call.label, "slowed": call.hits, **call.window.as_dict()}))
    slowed = [where for hit_kind, where in call.hits if hit_kind == kind]
    if len(slowed) < at_least:
        return (
            f"expected at least {at_least} slowed {kind} statements while {call.label}, "
            f"saw {call.hits}"
        )
    on_loop = [hit for hit in call.hits if hit[1] == "loop"]
    if on_loop:
        return (
            f"slowed store statements ran on the event loop while {call.label}: {on_loop} "
            f"(expected none); all: {call.hits}\n{call.window.describe()}"
        )
    try:
        assert_responsive(
            call.window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS
        )
    except AssertionError as stalled:
        return str(stalled)
    return None


def _assert_kept_off_the_loop(*checks: tuple[_TimedCall, str, int]) -> None:
    """Check every request, then report all of them that failed."""
    problems = [problem for check in checks if (problem := _loop_problem(*check))]
    assert not problems, "\n\n".join(problems)


def _spec(name: str, *, terminals: bool) -> dict[str, object]:
    spec: dict[str, object] = {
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
    if terminals:
        local = {"type": "caller_process", "sandbox": {"type": "none"}}
        spec["os_env"] = local
        spec["terminals"] = {"bash": {"command": "bash", "os_env": local}}
    return spec


def _create_session(client: httpx.Client, *, terminals: bool = False) -> tuple[str, str]:
    """Create a session from an uploaded openai-agents bundle; return ``(session, agent)``."""
    name = f"resource-loop-{uuid.uuid4().hex[:6]}"
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(_spec(name, terminals=terminals)).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    snapshot = client.get(f"/v1/sessions/{session_id}")
    snapshot.raise_for_status()
    return session_id, str(snapshot.json()["agent_id"])


def _resource_events(client: httpx.Client, session_id: str) -> list[tuple[str, str, str]]:
    """The session's persisted resource events: ``(event_type, resource_type, resource_id)``."""
    items = client.get(
        f"/v1/sessions/{session_id}/items", params={"type": "resource_event", "limit": 100}
    )
    items.raise_for_status()
    return [
        (item["event_type"], item["resource_type"], item["resource_id"])
        for item in items.json()["data"]
    ]


def _terminal_ids(client: httpx.Client, session_id: str) -> set[str]:
    listed = client.get(f"/v1/sessions/{session_id}/resources/terminals")
    listed.raise_for_status()
    return {terminal["id"] for terminal in listed.json()["data"]}


def test_copying_and_deleting_files_with_a_slow_database_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    store = _SlowStore(tmp_path)
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_RESOURCE_STORE_BOOTSTRAP,
            env=store.env,
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        parent, agent_id = _create_session(client)
        (child,) = create_sub_agent_sessions(client, agent_id=agent_id, parent_id=parent, count=1)
        uploaded = client.post(
            f"/v1/sessions/{parent}/resources/files",
            files={"file": ("notes.txt", b"shared notes\n" * 64, "text/plain")},
        )
        assert uploaded.status_code == 201, uploaded.text
        file_id = uploaded.json()["id"]

        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            copy = _timed(
                "copying a file into a sub-agent",
                store.session_read_delay,
                store,
                health,
                lambda: client.post(
                    f"/v1/sessions/{child}/resources/files:copy",
                    json={"source_session_id": parent, "file_ids": [file_id]},
                ),
            )
            assert copy.response.status_code == 200, copy.response.text
            copied_id = copy.response.json()["mapping"][file_id]["new_id"]
            delete_copy = _timed(
                "deleting the sub-agent's copy",
                store.item_insert_delay,
                store,
                health,
                lambda: client.delete(f"/v1/sessions/{child}/resources/files/{copied_id}"),
            )
            delete_original = _timed(
                "deleting the original file",
                store.item_insert_delay,
                store,
                health,
                lambda: client.delete(f"/v1/sessions/{parent}/resources/files/{file_id}"),
            )

        # Positive evidence: the copy landed in the child, both deletes removed their
        # file, and each delete recorded its resource event.
        for call in (delete_copy, delete_original):
            assert call.response.status_code == 200, call.response.text
            assert call.response.json()["deleted"] is True, call.response.text
        for session_id in (parent, child):
            files = client.get(f"/v1/sessions/{session_id}/resources/files").json()["data"]
            assert files == [], files
        assert ("session.resource.deleted", "file", copied_id) in _resource_events(client, child)
        assert ("session.resource.deleted", "file", file_id) in _resource_events(client, parent)

    _assert_kept_off_the_loop(
        # The lineage walk reads the child's record and its parent's.
        (copy, "session_read", 2),
        (delete_copy, "item_insert", 1),
        (delete_original, "item_insert", 1),
    )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="terminal resources need tmux")
def test_opening_moving_and_closing_a_terminal_with_a_slow_database_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    store = _SlowStore(tmp_path)
    # tmux sockets live under the runner's TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="term-loop-", dir="/tmp")
    try:
        with (
            server_runner(
                tmp_path / "stack",
                server_bootstrap=_SLOW_RESOURCE_STORE_BOOTSTRAP,
                server_env=store.env,
                server_cwd=_REPO,
            ) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            source, _ = _create_session(client, terminals=True)
            target, _ = _create_session(client, terminals=True)
            for session_id in (source, target):
                bind_session_runner(client.patch, "", session_id, stack.runner_id)

            with (
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(health_call, name="health") as health,
            ):
                health.wait_for_samples(5)
                create = _timed(
                    "opening a terminal",
                    store.item_insert_delay,
                    store,
                    health,
                    lambda: client.post(
                        f"/v1/sessions/{source}/resources/terminals",
                        json={"terminal": "bash", "session_key": "loop"},
                    ),
                )
                assert create.response.status_code == 200, create.response.text
                terminal_id = create.response.json()["id"]
                transfer = _timed(
                    "moving the terminal to another session",
                    store.item_insert_delay,
                    store,
                    health,
                    lambda: client.post(
                        f"/v1/sessions/{source}/resources/terminals/{terminal_id}/transfer",
                        json={"target_session_id": target},
                    ),
                )
                assert transfer.response.status_code == 200, transfer.response.text
                moved = _terminal_ids(client, target)
                close = _timed(
                    "closing the terminal",
                    store.item_insert_delay,
                    store,
                    health,
                    lambda: client.delete(
                        f"/v1/sessions/{target}/resources/terminals/{terminal_id}"
                    ),
                )

            # Positive evidence: the terminal opened, moved, then closed, and each step
            # recorded its resource events on the session it affected.
            assert close.response.status_code == 200, close.response.text
            assert terminal_id in moved, moved
            assert terminal_id not in _terminal_ids(client, source)
            assert terminal_id not in _terminal_ids(client, target)
            source_events = _resource_events(client, source)
            target_events = _resource_events(client, target)
            assert ("session.resource.created", "terminal", terminal_id) in source_events
            assert ("session.resource.deleted", "terminal", terminal_id) in source_events
            assert ("session.resource.created", "terminal", terminal_id) in target_events
            assert ("session.resource.deleted", "terminal", terminal_id) in target_events
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    _assert_kept_off_the_loop(
        (create, "item_insert", 1),
        # A transfer records a deleted event on the source and a created one on the target.
        (transfer, "item_insert", 2),
        (close, "item_insert", 1),
    )
