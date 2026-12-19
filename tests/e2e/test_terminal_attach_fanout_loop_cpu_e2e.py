"""E2E server-CPU budget: compressing one terminal's output for several browser viewers.

Every browser tab that shows a terminal holds its own attach WebSocket
(``WS /v1/sessions/{id}/resources/terminals/{terminal_id}/attach``), and the
server relays the pane's output to each of them on its event loop. Browsers
always offer permessage-deflate, so the server also compresses every viewer's
copy of the output separately, on that same loop. Terminal output is bulky
(builds, logs, test runs, an agent's TUI redrawing), so with a few tabs open the
compression can keep the loop busy for a large share of each second, delaying
every other request and socket message the server handles.

This boots a real ``omnigent server`` on SQLite and a real runner connected over
the runner tunnel, whose terminals are real tmux panes. Ten viewers attach to
one bash terminal through the server's attach route, and the first one types a
command that prints about 37 KB of CSV rows every 20 ms, like dumping a results
file or a query's output. That relay runs
four times, alternating viewers that offer permessage-deflate the way a browser
does with viewers that offer no compression. The server's main thread (its event
loop) is metered from ``/proc`` for each relay, net of its idle rate over the same
wall time.

Correctness always runs: every viewer receives the complete output, in order and
byte-for-byte identical across the viewers of a relay, viewers get compression
only when they offer it, and afterwards the owner's typed command still runs and
echoes on every viewer.

The budget is on what compression costs the loop per MB relayed. Most of the
relay's cost is per WebSocket frame, and how tmux and the runner split the output
into frames varies from run to run, so the plain relays' loop CPU per frame is
subtracted from the compressing relays' CPU for their own frame count. Each relay
must carry at least ``MIN_BUDGET_MB``, so the budget never passes on a window that
observed nothing. The budget is a constant, identical on every branch. CPU time
depends on the machine, so the budget assertion runs only with
``OMNIGENT_CPU_BUDGETS=1``, which also raises the output to its full size:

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
import sys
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
    pytest.mark.skipif(
        not sys.platform.startswith("linux"), reason="reads /proc for server CPU accounting"
    ),
]

_REPO = Path(__file__).resolve().parents[2]
_MIN_SERVER_VERSION = "0.26.0"
FULL_LOAD = cpu_budgets_enabled()
VIEWERS = 10
# Each chunk is one ``awk`` run printing this many CSV rows (about 37 KB), every 20 ms.
ROWS_PER_CHUNK = 1500
CHUNKS = 200 if FULL_LOAD else 40
# Event-loop CPU per MB that compressing every viewer's copy adds, net of per-frame cost.
COMPRESSION_LOOP_CPU_BUDGET_MS_PER_MB = 40.0
MIN_BUDGET_MB = 30.0
# Idle time with no new output that ends a viewer's settle wait.
_SETTLE_QUIET_S = 1.0
_SETTLE_MAX_S = 30.0
# A just-launched shell on a busy machine can take a while to print its first prompt.
_READY_TIMEOUT_S = 120.0
_READY_ATTEMPT_S = 15.0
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
        self.frames = 0
        # The attach's first binary message is its screen seed, sent before live output.
        self.seed_end: int | None = None
        self.last_at = time.monotonic()
        self._task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        async for message in self.ws:
            if isinstance(message, bytes):
                self.received += message
                self.frames += 1
                if self.seed_end is None:
                    self.seed_end = len(self.received)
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

    async def wait_live(self, needle: bytes) -> int:
        """Return the offset just past *needle* once it arrives as live output, after the seed."""
        while True:
            if self.seed_end is not None:
                found = self.received.find(needle, self.seed_end)
                if found >= 0:
                    return found + len(needle)
            assert not self._task.done(), f"viewer stopped reading: {self._task}"
            await asyncio.sleep(0.05)

    async def close(self) -> None:
        await self.ws.close()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task


@dataclass(frozen=True)
class Relay:
    """One run of the workload to a set of viewers, and what it cost the server's loop."""

    negotiated: str | None
    streams: list[bytes]
    payload_bytes: int
    wire_bytes: int
    frames: int
    loop_cpu_s: float
    idle_loop_cpu_s: float
    wall_s: float

    @property
    def payload_mb(self) -> float:
        return self.payload_bytes / 1_048_576

    @property
    def net_loop_cpu_s(self) -> float:
        return self.loop_cpu_s - self.idle_loop_cpu_s

    @property
    def loop_ms_per_mb(self) -> float:
        return 1000 * self.net_loop_cpu_s / self.payload_mb

    @property
    def report(self) -> dict[str, object]:
        return {
            "negotiated": self.negotiated,
            "payload_mb": round(self.payload_mb, 2),
            "wire_mb": round(self.wire_bytes / 1_048_576, 2),
            "wire_ratio": round(self.wire_bytes / max(self.payload_bytes, 1), 3),
            "frames_per_viewer": round(self.frames / VIEWERS),
            "loop_cpu_s": round(self.loop_cpu_s, 3),
            "idle_loop_cpu_s": round(self.idle_loop_cpu_s, 3),
            "wall_s": round(self.wall_s, 2),
            "loop_ms_per_mb": round(self.loop_ms_per_mb, 2),
        }


@dataclass(frozen=True)
class Measured:
    """The compressing relays, their uncompressed controls, and the owner's echo check."""

    compressed: list[Relay]
    plain: list[Relay]
    echoes: list[bytes]
    echo_command: bytes
    echo_output: bytes

    @property
    def plain_loop_ms_per_frame(self) -> float:
        """The loop's relay cost per frame sent to a viewer, from the plain relays."""
        return (
            1000
            * sum(relay.net_loop_cpu_s for relay in self.plain)
            / sum(relay.frames for relay in self.plain)
        )

    @property
    def compression_loop_ms_per_mb(self) -> float:
        """What compression adds per MB: compressing relays' CPU beyond their frames' cost."""
        cpu_ms = 1000 * sum(relay.net_loop_cpu_s for relay in self.compressed)
        frames = sum(relay.frames for relay in self.compressed)
        payload_mb = sum(relay.payload_mb for relay in self.compressed)
        return (cpu_ms - frames * self.plain_loop_ms_per_frame) / payload_mb

    @property
    def report(self) -> dict[str, object]:
        return {
            "viewers": VIEWERS,
            "chunks": CHUNKS,
            "compressed": [relay.report for relay in self.compressed],
            "plain": [relay.report for relay in self.plain],
            "plain_loop_us_per_frame": round(1000 * self.plain_loop_ms_per_frame, 1),
            "compression_loop_ms_per_mb": round(self.compression_loop_ms_per_mb, 2),
            "budget_ms_per_mb": COMPRESSION_LOOP_CPU_BUDGET_MS_PER_MB,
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


async def _attach(url: str, *, compression: str | None) -> tuple[list[_Viewer], list[int]]:
    """Attach the viewers; return them and where each one's shared output starts."""
    viewers: list[_Viewer] = []
    try:
        for _ in range(VIEWERS):
            # compression="deflate" offers permessage-deflate, as browsers do.
            ws = await connect(
                url,
                compression=compression,
                max_size=None,
                open_timeout=60,
                create_connection=_CountingConnection,
            )
            await ws.send(json.dumps({"type": "resize", "cols": 160, "rows": 48}))
            viewers.append(_Viewer(ws))  # type: ignore[arg-type]
        # Each viewer's attach seed and the shell's startup output differ by when it attached.
        # Output after a marker that every viewer receives live reaches them all alike; a
        # viewer whose live output began after the marker only has it in its seed, so print
        # another.
        deadline = time.monotonic() + _READY_TIMEOUT_S
        while True:
            nonce = uuid.uuid4().hex[:8]
            await viewers[0].ws.send(f"clear; echo attached-{nonce}-$((3*3))\r".encode())
            ready = f"attached-{nonce}-9\r\n".encode()
            try:
                starts = await asyncio.wait_for(
                    asyncio.gather(*(viewer.wait_live(ready) for viewer in viewers)),
                    timeout=_READY_ATTEMPT_S,
                )
            except TimeoutError:
                assert time.monotonic() < deadline, "some viewer never received live output"
                continue
            return viewers, list(starts)
    except BaseException:
        # Close what attached, so the failure isn't buried under pending-task noise.
        for viewer in viewers:
            with contextlib.suppress(Exception):
                await viewer.close()
        raise


async def _relay(viewers: list[_Viewer], starts: list[int], server_pid: int) -> Relay:
    """Have the first viewer run the workload; meter the loop until every viewer has it all."""
    nonce = uuid.uuid4().hex[:8]
    # The marker is computed by the shell, so the typed (echoed) command can't match it.
    done = f"done-{nonce}-42".encode()
    rows = (
        f"awk -v s=$((i*{ROWS_PER_CHUNK})) -v n={ROWS_PER_CHUNK} 'BEGIN{{for(j=s;j<s+n;j++) "
        f'printf "%d,%.1f,%d,%d,ok\\n", j, j*0.5, (j*7)%1000, (j*13)%97}}\''
    )
    command = (
        f"for i in $(seq 0 {CHUNKS - 1}); do {rows}; sleep 0.02; done; "
        f"echo done-{nonce}-$((6*7))\r"
    ).encode()
    wire_start = sum(viewer.ws.wire_bytes for viewer in viewers)
    frames_start = sum(viewer.frames for viewer in viewers)

    idle_cpu, idle_started = main_thread_cpu_s(server_pid), time.monotonic()
    await asyncio.sleep(_IDLE_SAMPLE_S)
    idle_rate = (main_thread_cpu_s(server_pid) - idle_cpu) / (time.monotonic() - idle_started)

    cpu, started = main_thread_cpu_s(server_pid), time.monotonic()
    await viewers[0].ws.send(command)
    ends = await asyncio.gather(
        *(
            viewer.wait_for(done, start, _WORKLOAD_TIMEOUT_S)
            for viewer, start in zip(viewers, starts, strict=True)
        )
    )
    loop_cpu, wall = main_thread_cpu_s(server_pid) - cpu, time.monotonic() - started
    streams = [
        bytes(viewer.received[start:end])
        for viewer, start, end in zip(viewers, starts, ends, strict=True)
    ]
    response = viewers[0].ws.response
    return Relay(
        negotiated=response.headers.get("Sec-WebSocket-Extensions") if response else None,
        streams=streams,
        payload_bytes=sum(len(stream) for stream in streams),
        wire_bytes=sum(viewer.ws.wire_bytes for viewer in viewers) - wire_start,
        frames=sum(viewer.frames for viewer in viewers) - frames_start,
        loop_cpu_s=loop_cpu,
        idle_loop_cpu_s=idle_rate * wall,
        wall_s=wall,
    )


async def _echo(viewers: list[_Viewer]) -> tuple[list[bytes], bytes, bytes]:
    """The owner types a command; return what each viewer saw of it."""
    nonce = uuid.uuid4().hex[:8]
    await asyncio.gather(*(viewer.settle() for viewer in viewers))
    command = f"echo ok-{nonce}-$((20+22))".encode()
    output = f"ok-{nonce}-42".encode()
    starts = [viewer.mark() for viewer in viewers]
    await viewers[0].ws.send(command + b"\r")
    ends = await asyncio.gather(
        *(
            viewer.wait_for(output + b"\r\n", start, _ECHO_TIMEOUT_S)
            for viewer, start in zip(viewers, starts, strict=True)
        )
    )
    seen = [
        bytes(viewer.received[start:end])
        for viewer, start, end in zip(viewers, starts, ends, strict=True)
    ]
    return seen, command, output


async def _measure(base_url: str, session_id: str, terminal_id: str, server_pid: int) -> Measured:
    url = (
        base_url.replace("http://", "ws://", 1)
        + f"/v1/sessions/{session_id}/resources/terminals/{terminal_id}/attach"
    )
    compressed: list[Relay] = []
    plain: list[Relay] = []
    echoes: list[bytes] = []
    echo_command = echo_output = b""
    # Alternate, so drift on the host weighs on both kinds of relay alike.
    for compression in ("deflate", None, "deflate", None):
        viewers, starts = await _attach(url, compression=compression)
        try:
            relay = await _relay(viewers, starts, server_pid)
            (compressed if compression else plain).append(relay)
            if not echoes:
                echoes, echo_command, echo_output = await _echo(viewers)
        finally:
            for viewer in viewers:
                await viewer.close()
    return Measured(compressed, plain, echoes, echo_command, echo_output)


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Measured]:
    """Relay the workload to compressing and to plain viewers once; the tests judge the runs."""
    # The module fixture is set up before the marker's autouse skip runs.
    compat_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        compat_version, _MIN_SERVER_VERSION
    ):
        pytest.skip(f"pinned server {compat_version} predates terminal attach compression levels")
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
                _measure(stack.base_url, session_id, created.json()["id"], stack.server.pid)
            )
            print(json.dumps({"terminal_attach_fanout": run.report}))
            yield run
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)


_CSV_ROW = re.compile(rb"\d+,[0-9.]+,\d+,\d+,ok")
# Terminal control sequences a shell may write at a line's start, such as bash 5.1+
# turning bracketed paste off (``ESC [?2004l``) right before a command's first output.
_CONTROL_SEQUENCE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\r")


def _csv_rows(stream: bytes) -> list[bytes]:
    lines = (_CONTROL_SEQUENCE.sub(b"", line) for line in stream.split(b"\n"))
    return [line for line in lines if _CSV_ROW.fullmatch(line)]


def _expected_row(index: int) -> bytes:
    return f"{index},{index * 0.5:.1f},{(index * 7) % 1000},{(index * 13) % 97},ok".encode()


@pytest.mark.parametrize("relay", ["compressed", "plain"])
@pytest.mark.parametrize("round_index", [0, 1])
def test_every_viewer_receives_the_whole_output_in_order(
    measured: Measured, relay: str, round_index: int
) -> None:
    """Each viewer gets every row, in order, and every viewer of a relay gets the same bytes."""
    streams = getattr(measured, relay)[round_index].streams
    expected = [_expected_row(row) for row in range(CHUNKS * ROWS_PER_CHUNK)]
    for index, stream in enumerate(streams):
        lines = _csv_rows(stream)
        first_gap = next(
            (
                at
                for at, (got, want) in enumerate(zip(lines, expected, strict=False))
                if got != want
            ),
            min(len(lines), len(expected)),
        )
        assert lines == expected, (
            f"{relay} viewer {index} got {len(lines)} CSV rows, expected {len(expected)}; "
            f"first mismatch at row {first_gap}"
        )
    for index, stream in enumerate(streams[1:], start=1):
        assert stream == streams[0], (
            f"{relay} viewer {index}'s output differs from viewer 0's "
            f"({len(stream)} vs {len(streams[0])} bytes)"
        )


def test_viewers_negotiate_compression_only_when_they_offer_it(measured: Measured) -> None:
    """Browser-like viewers get permessage-deflate; viewers that don't offer it get none."""
    assert [relay.negotiated for relay in measured.compressed] == ["permessage-deflate"] * 2
    assert [relay.negotiated for relay in measured.plain] == [None, None]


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
def test_compressing_terminal_output_stays_within_the_loop_cpu_budget(measured: Measured) -> None:
    """Compressing every viewer's copy costs the loop at most the budget per MB relayed."""
    for relay in (*measured.compressed, *measured.plain):
        assert relay.payload_mb >= MIN_BUDGET_MB, (
            f"a relay carried only {relay.payload_mb:.1f} MB (< {MIN_BUDGET_MB}); "
            f"{json.dumps(measured.report)}"
        )
    assert measured.compression_loop_ms_per_mb <= COMPRESSION_LOOP_CPU_BUDGET_MS_PER_MB, (
        f"server event loop spent {measured.compression_loop_ms_per_mb:.1f} ms of CPU per MB "
        f"compressing terminal output for {VIEWERS} viewers, beyond its per-frame relay cost, "
        f"> budget {COMPRESSION_LOOP_CPU_BUDGET_MS_PER_MB} ms/MB; {json.dumps(measured.report)}"
    )
