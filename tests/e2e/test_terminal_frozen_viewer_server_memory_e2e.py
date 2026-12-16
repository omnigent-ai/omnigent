"""E2E: a terminal viewer that stops reading must not make the server buffer the pane's output.

A browser tab that shows a terminal holds an attach WebSocket
(``WS /v1/sessions/{id}/resources/terminals/{terminal_id}/attach``) that the
server relays from the runner over the runner tunnel. When the tab stops reading
(a frozen background tab, a laptop lid closed, a stalled link) while the pane
prints fast (a build log, ``yes``, a runaway loop), the server keeps draining the
tunnel at full speed. Without flow control it holds every byte the viewer has not
taken yet, so its memory grows by the pane's output rate for as long as the
viewer stays frozen, and the memory is not given back afterwards. When the viewer
comes back, it has to chew through that whole backlog before anything new (its
own typing included) appears.

This boots a real ``omnigent server`` on SQLite and a real runner connected over
the runner tunnel, whose terminals are real tmux panes. One viewer attaches to a
bash terminal through the server's attach route, starts ``yes`` for
``FLOOD_S`` seconds, and stops reading for the whole flood, the way a client
whose machine went to sleep or whose link stalled does (its socket fills and the
server's sends to it block). The test samples the server process's resident
memory during the flood. Then the viewer resumes reading, first without typing
anything for up to ``_QUIET_RESUME_S``, and counts what the frozen attach still
delivers. Then it types a command, behaving like the web client: when the server
ends the attach with a transport-shaped close (``1006``/``1011``/``1013``...), it
re-dials at once and types the command on the new attach, which tmux repaints
with the current screen. It measures how long the command's output takes to
appear.

Both budgets are constants, identical on every branch:

- the server's resident memory may grow at most ``MAX_SERVER_RSS_GROWTH_MB``
  during the flood (an unbounded relay grows by hundreds of MB);
- the frozen attach may deliver at most ``MAX_DRAINED_AFTER_RESUME_MB`` once the
  viewer resumes (an unbounded relay replays the whole backlog);
- the typed command's output must appear within ``MAX_ECHO_AFTER_RESUME_S`` of
  the viewer resuming.

Run it with::

    .venv/bin/python -m pytest -q -s -p no:randomly \\
        tests/e2e/test_terminal_frozen_viewer_server_memory_e2e.py
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
import yaml
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    compat_server_python,
    meets_min_server_version,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

# The reset and the backlog bound ship in 0.27.0; older pinned servers can't pass these.
_MIN_SERVER_VERSION = "0.27.0"

pytestmark = [
    pytest.mark.min_server_version(_MIN_SERVER_VERSION),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="terminal resources need tmux"),
    pytest.mark.skipif(
        not sys.platform.startswith("linux"), reason="reads /proc for server memory"
    ),
]

_REPO = Path(__file__).resolve().parents[2]
FLOOD_S = 60
# A long build-log line, printed by ``yes`` as fast as the pane takes it (~10+ MB/s).
FLOOD_LINE = (
    "[ 42%] Building CXX object src/core/CMakeFiles/core.dir/module_util_impl.cc.o -O2 -Wall"
)
MAX_SERVER_RSS_GROWTH_MB = 64.0
MAX_ECHO_AFTER_RESUME_S = 1.0
# Pane output the frozen attach may still deliver after resuming: at most what already
# reached the viewer's own socket, not the server's backlog.
MAX_DRAINED_AFTER_RESUME_MB = 32.0
# How long the resumed viewer reads before it types, so a server that only stops
# sending (without discarding what it already queued) still shows up as a replay.
_QUIET_RESUME_S = 2.0
# The flood must have produced real output while the viewer was frozen, or the budget
# passed on a window that observed nothing.
MIN_FLOOD_OUTPUT_MB = 100.0
# Close codes the web client treats as a transport drop and re-dials on
# (``isUnexpectedTerminalClose`` in web/src/components/blocks/TerminalSession.ts).
_REDIAL_CODES = frozenset({1001, 1005, 1006, 1011, 1012, 1013, 1014})
_READY_TIMEOUT_S = 120.0
_READY_ATTEMPT_S = 15.0
# How long to wait for the typed command once the viewer resumes, so a slow replay is
# measured rather than cut off.
_ECHO_DEADLINE_S = 300.0
_RSS_SAMPLE_S = 0.25
# The viewer's receive queue, in frames: small, so the frozen viewer's socket fills fast.
_CLIENT_MAX_QUEUE = 4


def _rss_mb(pid: int) -> float:
    with open(f"/proc/{pid}/statm") as statm:
        return int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1_048_576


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
    name = f"terminal-frozen-{uuid.uuid4().hex[:6]}"
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(_spec(name)).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    return str(created.json()["session_id"])


class _Viewer:
    """One attach; reads only while not held, like a tab that can freeze."""

    def __init__(self, ws: ClientConnection) -> None:
        self.ws = ws
        self.received = bytearray()
        self.held = False
        self.close_code: int | None = None
        self.closed_at: float | None = None
        self._resumed = asyncio.Event()
        self._resumed.set()
        self._task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            while True:
                await self._resumed.wait()
                message = await self.ws.recv()
                if isinstance(message, bytes):
                    self.received += message
        except ConnectionClosed as closed:
            frame = closed.rcvd
            self.close_code = frame.code if frame is not None else 1006
            self.closed_at = time.monotonic()

    def hold(self) -> None:
        self._resumed.clear()

    def resume(self) -> None:
        self._resumed.set()

    @property
    def closed(self) -> bool:
        return self._task.done()

    async def wait_for(self, needle: bytes, start: int, timeout: float) -> int | None:
        """Offset just past *needle* at or after *start*; ``None`` if the attach closed first."""
        deadline = time.monotonic() + timeout
        while True:
            found = self.received.find(needle, start)
            if found >= 0:
                return found + len(needle)
            if self.closed:
                return None
            assert time.monotonic() < deadline, (
                f"{needle!r} never reached the viewer; {len(self.received) - start} bytes since "
                f"the mark, ending {bytes(self.received[-200:])!r}"
            )
            await asyncio.sleep(0.01)

    async def close(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        with contextlib.suppress(Exception):
            await self.ws.close()


async def _attach(url: str) -> _Viewer:
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while True:
        try:
            ws = await connect(
                url,
                max_size=None,
                max_queue=_CLIENT_MAX_QUEUE,
                open_timeout=60,
                ping_interval=None,
            )
            break
        except InvalidStatus:
            assert time.monotonic() < deadline, "terminal attach kept failing"
            await asyncio.sleep(0.5)
    await ws.send(json.dumps({"type": "resize", "cols": 160, "rows": 48}))
    return _Viewer(ws)


async def _ready(viewer: _Viewer) -> None:
    """Wait until the shell answers typed input live."""
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while True:
        nonce = uuid.uuid4().hex[:8]
        start = len(viewer.received)
        await viewer.ws.send(f"echo ready-{nonce}-$((3*3))\r".encode())
        if await viewer.wait_for(f"ready-{nonce}-9\r\n".encode(), start, _READY_ATTEMPT_S):
            return
        assert time.monotonic() < deadline, "the shell never answered"


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


@dataclass
class Measured:
    baseline_rss_mb: float
    peak_rss_mb: float
    end_rss_mb: float
    flood_output_mb: float
    echo_after_resume_s: float
    redials: int
    # When, after resuming, the frozen attach ended and the re-dialed one opened.
    closed_after_resume_s: float | None
    reattached_after_resume_s: float | None
    # Pane output the frozen attach still delivered after the viewer resumed.
    drained_after_resume_mb: float
    close_codes: list[int | None] = field(default_factory=list)

    @property
    def rss_growth_mb(self) -> float:
        return self.peak_rss_mb - self.baseline_rss_mb

    @property
    def report(self) -> dict[str, object]:
        return {
            "label": "terminal_frozen_viewer",
            "flood_s": FLOOD_S,
            "server_rss_mb": [
                round(self.baseline_rss_mb),
                round(self.peak_rss_mb),
                round(self.end_rss_mb),
            ],
            "server_rss_growth_mb": round(self.rss_growth_mb, 1),
            "flood_output_mb": round(self.flood_output_mb, 1),
            "echo_after_resume_s": round(self.echo_after_resume_s, 3),
            "redials": self.redials,
            "closed_after_resume_s": _rounded(self.closed_after_resume_s),
            "reattached_after_resume_s": _rounded(self.reattached_after_resume_s),
            "drained_after_resume_mb": round(self.drained_after_resume_mb, 1),
            "close_codes": self.close_codes,
        }


async def _measure(base_url: str, session_id: str, terminal_id: str, server_pid: int) -> Measured:
    url = (
        base_url.replace("http://", "ws://", 1)
        + f"/v1/sessions/{session_id}/resources/terminals/{terminal_id}/attach"
    )
    viewer = await _attach(url)
    try:
        await _ready(viewer)
        # The flood's size, from the pane itself, so it doesn't depend on what the viewer saw.
        count_file = Path(tempfile.gettempdir()) / f"tfrz-{uuid.uuid4().hex[:8]}"
        baseline = _rss_mb(server_pid)
        viewer.hold()
        # ``tee /dev/tty`` prints to the pane; the shell writes the count once the flood ends.
        await viewer.ws.send(
            f"clear; n=$(timeout {FLOOD_S} yes '{FLOOD_LINE}' | tee /dev/tty | wc -c); "
            f"echo $n > {count_file}\r".encode()
        )
        samples: list[float] = []
        flood_end = time.monotonic() + FLOOD_S + 3.0
        while time.monotonic() < flood_end:
            samples.append(_rss_mb(server_pid))
            await asyncio.sleep(_RSS_SAMPLE_S)
        resumed_at = time.monotonic()
        held_bytes = len(viewer.received)
        frozen = viewer
        viewer.resume()
        # Read without typing first: input on a reset connection would make the server's
        # kernel reset it anyway, hiding a server that only flushed and closed.
        quiet_deadline = resumed_at + _QUIET_RESUME_S
        while not frozen.closed and time.monotonic() < quiet_deadline:
            await asyncio.sleep(0.01)
        # Type a command the way the user would on coming back, re-dialing like the web
        # client whenever the server ends the attach with a transport-shaped close.
        close_codes: list[int | None] = []
        redials = 0
        closed_after: float | None = None
        reattached_after: float | None = None
        while True:
            nonce = uuid.uuid4().hex[:8]
            start = len(viewer.received)
            with contextlib.suppress(ConnectionClosed):
                await viewer.ws.send(f"echo back-{nonce}-$((20+22))\r".encode())
            remaining = _ECHO_DEADLINE_S - (time.monotonic() - resumed_at)
            assert remaining > 0, f"the typed command never echoed; closes {close_codes}"
            if await viewer.wait_for(f"back-{nonce}-42\r\n".encode(), start, remaining):
                echo_after = time.monotonic() - resumed_at
                break
            close_codes.append(viewer.close_code)
            assert viewer.close_code in _REDIAL_CODES, (
                f"the server ended the attach with {viewer.close_code}, which the web client "
                "does not re-dial on"
            )
            if closed_after is None and viewer.closed_at is not None:
                closed_after = viewer.closed_at - resumed_at
            await viewer.close()
            viewer = await _attach(url)
            redials += 1
            if reattached_after is None:
                reattached_after = time.monotonic() - resumed_at
        end = _rss_mb(server_pid)
        try:
            flood_bytes = int(count_file.read_text().strip() or 0)
        except (OSError, ValueError):
            flood_bytes = 0
        finally:
            with contextlib.suppress(OSError):
                count_file.unlink()
        return Measured(
            baseline_rss_mb=baseline,
            peak_rss_mb=max(samples),
            end_rss_mb=end,
            flood_output_mb=flood_bytes / 1_048_576,
            echo_after_resume_s=echo_after,
            redials=redials,
            closed_after_resume_s=closed_after,
            reattached_after_resume_s=reattached_after,
            drained_after_resume_mb=(len(frozen.received) - held_bytes) / 1_048_576,
            close_codes=close_codes,
        )
    finally:
        await viewer.close()


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Measured]:
    # The module fixture is set up before the marker's autouse skip runs.
    compat_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        compat_version, _MIN_SERVER_VERSION
    ):
        pytest.skip(f"pinned server {compat_version} predates the terminal viewer backlog bound")
    root = tmp_path_factory.mktemp("terminal-frozen")
    # tmux and clipboard sockets live under the runner's TMPDIR; keep it short for AF_UNIX.
    runner_tmp = tempfile.mkdtemp(prefix="tfrz-")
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
                json={"terminal": "bash", "session_key": "frozen"},
            )
            assert created.status_code == 200, created.text
            assert stack.server is not None
            run = asyncio.run(
                _measure(stack.base_url, session_id, created.json()["id"], stack.server.pid)
            )
            print(json.dumps(run.report))
            yield run
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)


def test_the_flood_ran_while_the_viewer_was_frozen(measured: Measured) -> None:
    """The workload really produced output, so the budgets below observed something."""
    assert measured.flood_output_mb >= MIN_FLOOD_OUTPUT_MB, json.dumps(measured.report)


def test_a_frozen_viewer_does_not_grow_server_memory(measured: Measured) -> None:
    """The server holds a bounded amount of a frozen viewer's pending output."""
    assert measured.rss_growth_mb <= MAX_SERVER_RSS_GROWTH_MB, (
        f"server memory grew {measured.rss_growth_mb:.0f} MB while one terminal viewer was "
        f"frozen for {FLOOD_S} s (budget {MAX_SERVER_RSS_GROWTH_MB:.0f} MB); "
        f"{json.dumps(measured.report)}"
    )


def test_a_resumed_viewer_does_not_replay_the_backlog(measured: Measured) -> None:
    """Coming back doesn't stream the output the viewer missed; it gets the current screen."""
    assert measured.drained_after_resume_mb <= MAX_DRAINED_AFTER_RESUME_MB, (
        f"the frozen attach delivered {measured.drained_after_resume_mb:.0f} MB after the "
        f"viewer resumed (budget {MAX_DRAINED_AFTER_RESUME_MB:.0f} MB); "
        f"{json.dumps(measured.report)}"
    )


def test_typing_echoes_promptly_after_the_viewer_resumes(measured: Measured) -> None:
    """Coming back to the tab shows the current screen and new typing at once."""
    assert measured.echo_after_resume_s <= MAX_ECHO_AFTER_RESUME_S, (
        f"typed command took {measured.echo_after_resume_s:.1f} s to echo after the viewer "
        f"resumed (budget {MAX_ECHO_AFTER_RESUME_S} s); {json.dumps(measured.report)}"
    )
