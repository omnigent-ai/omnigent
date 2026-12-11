"""E2E server-CPU budget: one terminal's output relayed to several browser viewers.

Every browser tab that shows a terminal holds its own attach WebSocket
(``WS /v1/sessions/{id}/resources/terminals/{terminal_id}/attach``), and the
server relays the pane's output to each of them on its event loop. Browsers
always offer permessage-deflate, so the server also compresses every viewer's
copy of the output separately, on that same loop. Terminal output is bulky
(builds, logs, test runs, an agent's TUI redrawing), so with a few tabs open the
compression alone can keep the loop busy for a large share of each second,
delaying every other request and socket message the server handles.

This boots a real ``omnigent server`` on SQLite and a real runner connected over
the runner tunnel, whose terminals are real tmux panes. Five viewers attach to
one bash terminal through the server's attach route, each offering
permessage-deflate the way a browser does. The first viewer types a command that
writes about 9 KB of numbered lines every 10 ms. The server's main thread (its
event loop) is metered from ``/proc`` while the output is relayed.

Correctness always runs: every viewer receives the complete output, in order and
byte-for-byte identical across viewers, and the owner's typed command still runs
and echoes on every viewer afterwards.

The budget is the event loop's CPU per MB relayed (all viewers together), net of
its idle rate over the same wall time. The window must relay at least
``MIN_BUDGET_MB``, so the budget never passes on a window that observed nothing.
The budget is a constant, identical on every branch. CPU time depends on the
machine, so the budget assertion runs only with ``OMNIGENT_CPU_BUDGETS=1``, which
also raises the output to its full size:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/e2e/test_terminal_attach_fanout_loop_cpu_e2e.py -q -s -p no:randomly
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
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
from websockets.asyncio.client import ClientConnection, connect

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    compat_server_python,
    meets_min_server_version,
)
from tests._helpers.cpu_budget import cpu_budgets_enabled, main_thread_cpu_s, requires_cpu_budgets
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

pytestmark = [
    pytest.mark.min_server_version("0.26.0"),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="terminal resources need tmux"),
]

_REPO = Path(__file__).resolve().parents[2]
_MIN_SERVER_VERSION = "0.26.0"
FULL_LOAD = cpu_budgets_enabled()
VIEWERS = 5
# Each chunk is one ``seq`` of this many numbered lines (about 9 KB), written every 10 ms.
LINES_PER_CHUNK = 1300
CHUNKS = 800 if FULL_LOAD else 150
# Event-loop CPU per MB relayed, all viewers together.
LOOP_CPU_BUDGET_MS_PER_MB = 68.0
MIN_BUDGET_MB = 30.0
# Idle time with no new output that ends a viewer's settle wait.
_SETTLE_QUIET_S = 1.0
_SETTLE_MAX_S = 30.0
_WORKLOAD_TIMEOUT_S = 300.0
_ECHO_TIMEOUT_S = 30.0
_IDLE_SAMPLE_S = 2.0


class _CountingConnection(ClientConnection):
    """A client connection that counts the raw bytes it reads off the socket."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.wire_bytes = 0

    def data_received(self, data: bytes) -> None:
        self.wire_bytes += len(data)
        super().data_received(data)


class _Viewer:
    """One attached viewer: everything it received, in order."""

    def __init__(self, ws: _CountingConnection) -> None:
        self.ws = ws
        self.received = bytearray()
        self.last_at = time.monotonic()
        self._task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        async for message in self.ws:
            if isinstance(message, bytes):
                self.received += message
                self.last_at = time.monotonic()

    def mark(self) -> int:
        return len(self.received)

    async def settle(self) -> None:
        """Wait until this viewer has seen no output for ``_SETTLE_QUIET_S``."""
        deadline = time.monotonic() + _SETTLE_MAX_S
        while time.monotonic() - self.last_at < _SETTLE_QUIET_S:
            assert time.monotonic() < deadline, "terminal output never went quiet"
            assert not self._task.done(), f"viewer stopped reading: {self._task}"
            await asyncio.sleep(0.1)

    async def wait_for(self, needle: bytes, start: int, timeout: float) -> int:
        """Return the offset just past *needle* once it appears at or after *start*."""
        deadline = time.monotonic() + timeout
        while True:
            found = self.received.find(needle, start)
            if found >= 0:
                return found + len(needle)
            assert not self._task.done(), f"viewer stopped reading: {self._task}"
            assert time.monotonic() < deadline, (
                f"{needle!r} never reached this viewer; it has {len(self.received) - start} bytes "
                f"since the mark, ending {bytes(self.received[-200:])!r}"
            )
            await asyncio.sleep(0.05)

    async def close(self) -> None:
        await self.ws.close()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task


@dataclass(frozen=True)
class Measured:
    """One relay of the workload to every viewer, and what it cost the server."""

    streams: list[bytes]
    echoes: list[bytes]
    echo_command: bytes
    echo_output: bytes
    payload_bytes: int
    wire_bytes: int
    loop_cpu_s: float
    idle_loop_cpu_s: float
    wall_s: float

    @property
    def payload_mb(self) -> float:
        return self.payload_bytes / 1_048_576

    @property
    def loop_ms_per_mb(self) -> float:
        return 1000 * (self.loop_cpu_s - self.idle_loop_cpu_s) / self.payload_mb

    @property
    def report(self) -> dict[str, object]:
        return {
            "viewers": VIEWERS,
            "chunks": CHUNKS,
            "payload_mb": round(self.payload_mb, 2),
            "wire_mb": round(self.wire_bytes / 1_048_576, 2),
            "wire_ratio": round(self.wire_bytes / max(self.payload_bytes, 1), 3),
            "loop_cpu_s": round(self.loop_cpu_s, 3),
            "idle_loop_cpu_s": round(self.idle_loop_cpu_s, 3),
            "wall_s": round(self.wall_s, 2),
            "loop_ms_per_mb": round(self.loop_ms_per_mb, 2),
            "budget_ms_per_mb": LOOP_CPU_BUDGET_MS_PER_MB,
        }


def _spec(name: str) -> dict[str, object]:
    local = {"type": "caller_process", "sandbox": {"type": "none"}}
    return {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
        "os_env": local,
        "terminals": {"bash": {"command": "bash", "os_env": local}},
    }


def _create_session(client: httpx.Client) -> str:
    name = f"terminal-fanout-{uuid.uuid4().hex[:6]}"
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(_spec(name)).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    return str(created.json()["session_id"])


async def _relay(base_url: str, session_id: str, terminal_id: str, server_pid: int) -> Measured:
    url = (
        base_url.replace("http://", "ws://", 1)
        + f"/v1/sessions/{session_id}/resources/terminals/{terminal_id}/attach"
    )
    nonce = uuid.uuid4().hex[:8]
    viewers: list[_Viewer] = []
    try:
        for _ in range(VIEWERS):
            # Default compression="deflate": offer permessage-deflate, as browsers do.
            ws = await connect(
                url, max_size=None, open_timeout=60, create_connection=_CountingConnection
            )
            await ws.send(json.dumps({"type": "resize", "cols": 160, "rows": 48}))
            viewers.append(_Viewer(ws))  # type: ignore[arg-type]
        owner = viewers[0]
        await asyncio.gather(*(viewer.settle() for viewer in viewers))
        await owner.ws.send(b"clear\r")
        await asyncio.gather(*(viewer.settle() for viewer in viewers))

        # The marker is computed by the shell, so the typed (echoed) command can't match it.
        done = f"done-{nonce}-42".encode()
        command = (
            f"for i in $(seq 0 {CHUNKS - 1}); do seq $((i*{LINES_PER_CHUNK})) "
            f"$((i*{LINES_PER_CHUNK}+{LINES_PER_CHUNK - 1})); sleep 0.01; done; "
            f"echo done-{nonce}-$((6*7))\r"
        ).encode()
        starts = [viewer.mark() for viewer in viewers]
        wire_start = sum(viewer.ws.wire_bytes for viewer in viewers)

        idle_cpu, idle_started = main_thread_cpu_s(server_pid), time.monotonic()
        await asyncio.sleep(_IDLE_SAMPLE_S)
        idle_rate = (main_thread_cpu_s(server_pid) - idle_cpu) / (time.monotonic() - idle_started)

        cpu, started = main_thread_cpu_s(server_pid), time.monotonic()
        await owner.ws.send(command)
        ends = await asyncio.gather(
            *(
                viewer.wait_for(done, start, _WORKLOAD_TIMEOUT_S)
                for viewer, start in zip(viewers, starts, strict=True)
            )
        )
        loop_cpu, wall = main_thread_cpu_s(server_pid) - cpu, time.monotonic() - started
        wire = sum(viewer.ws.wire_bytes for viewer in viewers) - wire_start
        streams = [
            bytes(viewer.received[start:end])
            for viewer, start, end in zip(viewers, starts, ends, strict=True)
        ]

        # Afterwards the owner's keystrokes still reach the shell and echo everywhere.
        await asyncio.gather(*(viewer.settle() for viewer in viewers))
        echo_command = f"echo ok-{nonce}-$((20+22))".encode()
        echo_output = f"ok-{nonce}-42".encode()
        echo_starts = [viewer.mark() for viewer in viewers]
        await owner.ws.send(echo_command + b"\r")
        echo_ends = await asyncio.gather(
            *(
                viewer.wait_for(echo_output + b"\r\n", start, _ECHO_TIMEOUT_S)
                for viewer, start in zip(viewers, echo_starts, strict=True)
            )
        )
        echoes = [
            bytes(viewer.received[start:end])
            for viewer, start, end in zip(viewers, echo_starts, echo_ends, strict=True)
        ]
        return Measured(
            streams=streams,
            echoes=echoes,
            echo_command=echo_command,
            echo_output=echo_output,
            payload_bytes=sum(len(stream) for stream in streams),
            wire_bytes=wire,
            loop_cpu_s=loop_cpu,
            idle_loop_cpu_s=idle_rate * wall,
            wall_s=wall,
        )
    finally:
        for viewer in viewers:
            await viewer.close()


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Measured]:
    """Relay the workload to every viewer once; the tests below judge the run."""
    # The module fixture is set up before the marker's autouse skip runs.
    compat_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        compat_version, _MIN_SERVER_VERSION
    ):
        pytest.skip(
            f"pinned server {compat_version} predates terminal-attach compression settings"
        )
    root = tmp_path_factory.mktemp("terminal-fanout")
    # tmux and clipboard sockets live under the runner's TMPDIR; keep it short for AF_UNIX.
    runner_tmp = tempfile.mkdtemp(prefix="tfan-")
    try:
        with (
            server_runner(root / "stack", server_cwd=_REPO) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _create_session(client)
            bind_session_runner(client.patch, "", session_id, stack.runner_id)
            created = client.post(
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": "bash", "session_key": "fanout"},
            )
            assert created.status_code == 200, created.text
            assert stack.server is not None
            run = asyncio.run(
                _relay(stack.base_url, session_id, created.json()["id"], stack.server.pid)
            )
            print(json.dumps({"terminal_attach_fanout": run.report}))
            yield run
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)


def _numbered_lines(stream: bytes) -> list[int]:
    return [int(line) for line in re.findall(rb"^(\d+)\r?$", stream, flags=re.MULTILINE)]


def test_every_viewer_receives_the_whole_output_in_order(measured: Measured) -> None:
    """Each viewer gets every line, in order, and all viewers get the same bytes."""
    expected = list(range(CHUNKS * LINES_PER_CHUNK))
    for index, stream in enumerate(measured.streams):
        lines = _numbered_lines(stream)
        first_gap = next(
            (
                at
                for at, (got, want) in enumerate(zip(lines, expected, strict=False))
                if got != want
            ),
            min(len(lines), len(expected)),
        )
        assert lines == expected, (
            f"viewer {index} got {len(lines)} numbered lines, expected {len(expected)}; "
            f"first mismatch at line {first_gap}"
        )
    first = measured.streams[0]
    for index, stream in enumerate(measured.streams[1:], start=1):
        assert stream == first, (
            f"viewer {index}'s output differs from viewer 0's "
            f"({len(stream)} vs {len(first)} bytes)"
        )


def test_the_owners_keystrokes_still_echo_on_every_viewer(measured: Measured) -> None:
    """After the relay, the owner's typed command echoes and its output reaches everyone."""
    for index, echo in enumerate(measured.echoes):
        assert measured.echo_command in echo, (
            f"viewer {index} never saw the typed command: {echo!r}"
        )
        assert measured.echo_output in echo, (
            f"viewer {index} never saw the command's output: {echo!r}"
        )


@requires_cpu_budgets
def test_relaying_to_several_viewers_stays_within_the_loop_cpu_budget(measured: Measured) -> None:
    """The server's event loop spends at most the budget per MB of terminal output relayed."""
    assert measured.payload_mb >= MIN_BUDGET_MB, (
        f"window relayed only {measured.payload_mb:.1f} MB (< {MIN_BUDGET_MB}); "
        f"{json.dumps(measured.report)}"
    )
    assert measured.loop_ms_per_mb <= LOOP_CPU_BUDGET_MS_PER_MB, (
        f"server event loop spent {measured.loop_ms_per_mb:.1f} ms of CPU per MB relayed to "
        f"{VIEWERS} terminal viewers > budget {LOOP_CPU_BUDGET_MS_PER_MB} ms/MB; "
        f"{json.dumps(measured.report)}"
    )
