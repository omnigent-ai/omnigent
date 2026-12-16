"""E2E server-CPU budget: a planned stream recycle hands off instead of catching up.

The chat page keeps one live SSE stream per open conversation, the one on screen
plus warm background ones, and recycles each before the platform ingress's
~5-minute cap (``SSE_MAX_STREAM_AGE_MS``, 270 s) and on presence flips. A recycle
that aborts and reopens leaves a gap, so the page catches up: it re-reads the
transcript's newest items, the session and its usage, and for the conversation on
screen re-reads status three more times over the next 20 s. When the replacement
opens while the old stream is still live, the server's stream positions (SSE
``id:``) can prove nothing fell between the two, and only the reads for state no
event signals remain owed.

This boots a real server and runner, holds two conversations live in one Chromium
tab over HTTP/1.1 (one on screen, one warm; the third stream slot is free for an
overlap) and drives the age-cap recycle with the page clock. Two server constants are
patched in the server process, the way the e2e suite patches ``_LEAVE_GRACE_S``: the
stream heartbeat runs every second instead of every 15 s, so the page clock can
advance in 25 s steps without a silent stream tripping the 45 s stall guard; and the
session-updates socket's 4 s rescan of its watched sessions is stretched past the
test's span, so the rounds count the recycles and the page's own reads, not that
unrelated (and separately changing) periodic work. The browser reaches the server
through a small TCP proxy that can drop or freeze one stream's connection.

The budget is the median, over rounds, of the instructions every server thread
retires over one round (60 s of page time holding both conversations' recycles and
everything else the page and server do meanwhile) divided by the instructions of one
bare ``GET /health``: the median of batches measured before every round and after the
last, so one batch that catches a background burst can't skew the rounds beside it.
The control runs the server's middleware and app but no store and nothing this change
touches, so the ratio cancels the interpreter build and machine. Instructions, not
CPU time, carry the assertion; ``/proc`` CPU time, the server's idle rate and each
round's request mix are printed alongside, as is how many of its recycles were proven
handoffs. The budget is a constant, identical on every branch, and runs only with
``OMNIGENT_CPU_BUDGETS=1`` where ``perf_event_open`` may count the server's threads:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest --ui-skip-build -s \\
        tests/e2e_ui/chat/test_planned_stream_recycle_server_cpu.py

Correctness always runs: each round opens exactly one stream per conversation;
items published around a recycle appear exactly once; a dropped connection, and a
stream that stops delivering before its replacement can prove continuity, are both
backfilled; and a recycle refused with 429 opens no new stream until the window
passes while the old stream keeps delivering.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import statistics
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from omnigent.entities import MessageData, NewConversationItem
from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    compat_server_python,
    meets_min_server_version,
)
from tests._helpers.cpu_budget import process_tree_cpu_s, requires_cpu_budgets
from tests._helpers.instruction_count import count_process, instruction_counting_unavailable
from tests._helpers.live_server import find_free_port
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle, seed_committed_items

# Servers before 0.27.0 send no stream positions (SSE `id:`), so no recycle can be proven.
# Checked only against a pinned compat server (see `recycle_stack`), not as a
# `min_server_version` marker: that compares the dev tree's own version too, and the
# tree that first ships positions still reads 0.26.0.dev0, so the marker would skip
# every test on a normal run.
_MIN_SERVER_VERSION = "0.27.0"

pytestmark = [
    pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="counts the server's instructions and reads /proc for CPU time",
    ),
    # The measured rounds step page time through nine 270 s stream lifetimes.
    pytest.mark.timeout(1500),
]

# Server heartbeat, patched from 15 s so each 25 s clock step sees fresh bytes.
_HEARTBEAT_S = 1.0
# Exclude session-update rescans from recycle measurements.
_UPDATES_RESCAN_S = 3600.0
_BOOTSTRAP = (
    "import omnigent.server.routes._sessions.helpers as _helpers\n"
    "import omnigent.server.routes.sessions as _sessions\n"
    f"_helpers._SESSION_STREAM_HEARTBEAT_INTERVAL_S = {_HEARTBEAT_S}\n"
    f"_sessions._SESSION_UPDATES_RESCAN_INTERVAL_S = {_UPDATES_RESCAN_S}\n"
    "from omnigent.cli import main\n"
    "main()\n"
)
# The web client's `SSE_MAX_STREAM_AGE_MS`.
_MAX_STREAM_AGE_MS = 270_000
# Each page-clock step stays well under the stall guard's 45 s.
_STEP_MS = 25_000
# Page time each measured round spans, from 2 s before the first stream's age cap. It covers
# both recycles, the old reconnect re-reads at 3, 8 and 20 s after them, and exactly one tick
# of the on-screen conversation's 60 s status check, whatever that tick's phase.
_ROUND_MS = 60_000
# Real time each measured round's count spans, so the server's own periodic work (stream
# heartbeats) lands the same number of times in every round, however long the steps take.
_ROUND_WALL_S = 12.0
_IDLE_SAMPLE_S = 4.0
_REAL_STEP_WAIT_S = 1.5
_ITEMS_PER_SESSION = 40

WARMUP_ROUNDS = 1
ROUNDS = 8
CONTROL_REQUESTS = 40

# Median per round of server instructions over instructions per bare `GET /health`,
# pre-registered as the geometric midpoint of each side's worst calibration run.
# Re-calibrate after any rebase onto a main that changes idle server work.
INSTRUCTION_RATIO_BUDGET = 253


# ── A proxy that can drop or freeze one stream's connection ────────────────

# Anchored at the end only: on a keep-alive connection a request line can follow the previous
# request's body with no newline between them (a JSON body ends without one).
_REQUEST_LINE = re.compile(rb"(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (\S+) HTTP/1\.[01]\r?$")


@dataclass(eq=False)
class _Connection:
    client: asyncio.StreamWriter
    upstream: asyncio.StreamWriter | None = None
    path: str = ""
    frozen: bool = False
    pending: bytes = b""


class _StreamProxy:
    """
    Plain TCP between the browser and the server, aware of each connection's request.

    ``freeze`` stops delivering a stream's bytes while its socket stays open, as a
    proxy that silently stalls does. ``drop`` resets its connection and holds the
    session's next stream connection for a moment, so the page reconnects across a gap.
    """

    def __init__(self, upstream_port: int) -> None:
        self.upstream_port = upstream_port
        self.port = find_free_port()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._connections: set[_Connection] = set()
        self._held: dict[str, float] = {}
        self._server: asyncio.base_events.Server | None = None

    def start(self) -> None:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._listen(), self._loop).result(timeout=10)

    def stop(self) -> None:
        async def close() -> None:
            if self._server is not None:
                self._server.close()
            for connection in list(self._connections):
                connection.client.transport.abort()
                if connection.upstream is not None:
                    connection.upstream.transport.abort()

        asyncio.run_coroutine_threadsafe(close(), self._loop).result(timeout=10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)

    def freeze(self, path_prefix: str) -> int:
        """Stop delivering bytes on connections serving ``path_prefix``; return how many."""

        def run() -> int:
            matched = [c for c in self._connections if c.path.startswith(path_prefix)]
            for connection in matched:
                connection.frozen = True
            return len(matched)

        return self._call(run)

    def drop(self, path_prefix: str, hold_s: float) -> int:
        """Reset connections serving ``path_prefix`` and hold new ones for ``hold_s``."""

        def run() -> int:
            self._held[path_prefix] = time.monotonic() + hold_s
            matched = [c for c in self._connections if c.path.startswith(path_prefix)]
            for connection in matched:
                connection.client.transport.abort()
                if connection.upstream is not None:
                    connection.upstream.transport.abort()
            return len(matched)

        return self._call(run)

    def live_streams(self, path_prefix: str) -> int:
        """How many open connections serve ``path_prefix``: two while a handoff overlaps."""
        return self._call(
            lambda: sum(1 for c in self._connections if c.path.startswith(path_prefix))
        )

    def _call(self, run: Callable[[], int]) -> int:
        async def wrapped() -> int:
            return run()

        return asyncio.run_coroutine_threadsafe(wrapped(), self._loop).result(timeout=10)

    async def _listen(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", self.port)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connection = _Connection(client=writer)
        try:
            first = await reader.readline()
            match = _REQUEST_LINE.match(first.rstrip(b"\n"))
            path = match.group(1).decode("latin-1") if match else ""
            for prefix, until in list(self._held.items()):
                if path.startswith(prefix) and (wait := until - time.monotonic()) > 0:
                    await asyncio.sleep(wait)
            connection.path = path
            upstream_reader, upstream = await asyncio.open_connection(
                "127.0.0.1", self.upstream_port
            )
            connection.upstream = upstream
            self._connections.add(connection)
            upstream.write(first)
            await asyncio.gather(
                self._client_to_server(reader, connection),
                self._server_to_client(upstream_reader, connection),
                return_exceptions=True,
            )
        finally:
            self._connections.discard(connection)
            writer.transport.abort()
            if connection.upstream is not None:
                connection.upstream.transport.abort()

    async def _client_to_server(
        self, reader: asyncio.StreamReader, connection: _Connection
    ) -> None:
        assert connection.upstream is not None
        while chunk := await reader.read(65536):
            # Track the request each keep-alive connection serves.
            lines = (connection.pending + chunk).split(b"\n")
            connection.pending = lines.pop()[-4096:]
            for line in lines:
                if match := _REQUEST_LINE.search(line):
                    connection.path = match.group(1).decode("latin-1")
            connection.upstream.write(chunk)
            await connection.upstream.drain()
        connection.upstream.write_eof()

    async def _server_to_client(
        self, reader: asyncio.StreamReader, connection: _Connection
    ) -> None:
        while chunk := await reader.read(65536):
            if connection.frozen:
                continue
            connection.client.write(chunk)
            await connection.client.drain()
        connection.client.write_eof()


# ── The stack: a server and runner, two runner-bound sessions with transcripts ──


@dataclass
class _Stack:
    server: ServerRunner
    proxy: _StreamProxy
    viewed: str
    warm: str
    viewed_title: str
    warm_title: str

    @property
    def base_url(self) -> str:
        return self.server.base_url

    @property
    def page_url(self) -> str:
        return f"http://127.0.0.1:{self.proxy.port}"

    @property
    def server_pid(self) -> int:
        assert self.server.server is not None
        return self.server.server.pid


def _create_session(stack: ServerRunner, title: str) -> str:
    response = post_session_bundle(
        httpx.post,
        f"{stack.base_url}/v1/sessions",
        _build_hello_world_bundle(),
        metadata={"title": title},
        timeout=30.0,
    )
    response.raise_for_status()
    session_id = str(response.json()["session_id"])
    bind_session_runner(httpx.patch, stack.base_url, session_id, stack.runner_id, timeout=10.0)
    seed_committed_items(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=f"resp_seed_{index // 2}",
                data=MessageData(
                    role="user" if index % 2 == 0 else "assistant",
                    content=[
                        {
                            "type": "input_text" if index % 2 == 0 else "output_text",
                            "text": f"Seeded {title} message {index}: " + "lorem ipsum " * 20,
                        }
                    ],
                    agent=None if index % 2 == 0 else "hello_world",
                ),
            )
            for index in range(_ITEMS_PER_SESSION)
        ],
        database_uri=stack.database_uri,
    )
    return session_id


@pytest.fixture(scope="module")
def recycle_stack(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Stack]:
    # Every test runs on this stack, so skip here, before booting anything, against a
    # pinned server older than positions.
    compat_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        compat_version, _MIN_SERVER_VERSION
    ):
        pytest.skip(f"requires server >= {_MIN_SERVER_VERSION}; running {compat_version}")
    tag = uuid.uuid4().hex[:6]
    with server_runner(
        tmp_path_factory.mktemp("planned-recycle"), server_bootstrap=_BOOTSTRAP
    ) as stack:
        stack.start_runner()
        viewed_title, warm_title = f"Recycle on screen {tag}", f"Recycle warm {tag}"
        warm = _create_session(stack, warm_title)
        viewed = _create_session(stack, viewed_title)
        proxy = _StreamProxy(stack.port)
        proxy.start()
        try:
            yield _Stack(stack, proxy, viewed, warm, viewed_title, warm_title)
        finally:
            proxy.stop()


# ── Driving the page ─────────────────────────────────────────────────────────


# Records, in the page, the page time of every request it makes, and of every stream open.
_RECORD_STREAM_OPENS = """
(() => {
  const originalFetch = window.fetch.bind(window);
  window.__streamOpens = [];
  window.__requests = [];
  window.fetch = (input, init) => {
    const raw = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const url = new URL(raw, window.location.origin);
    const match = /\\/v1\\/sessions\\/([^/?]+)\\/stream$/.exec(url.pathname);
    if (match) window.__streamOpens.push([match[1], Date.now()]);
    window.__requests.push([url.pathname + url.search, Date.now()]);
    return originalFetch(input, init);
  };
})()
"""


def _request_kind(path: str) -> str:
    """The kind of server read a page request is, for the per-round request mix."""
    base, _, query = path.partition("?")
    if re.fullmatch(r"/v1/sessions/[^/]+/stream", base):
        return "stream"
    if re.fullmatch(r"/v1/sessions/[^/]+/items", base):
        return "items"
    if re.fullmatch(r"/v1/sessions/[^/]+", base):
        return "usage" if "include_usage=true" in query else "session"
    if base in ("/health", "/v1/sessions"):
        return base
    return re.sub(r"/v1/sessions/[^/]+/", "/v1/sessions/{id}/", base)


def _recycle_outcomes(tab: _Tab, start: float, end: float) -> tuple[int, int]:
    """Of the conversations whose stream recycled in ``[start, end)`` of page time: how many
    re-read none of their transcript (a handoff proved nothing was missed), and how many
    re-read it (the catch-up of a handoff that fell back, or of a recycle that reopens)."""
    recycled = {session_id for session_id, at in tab.opens.all() if start <= at < end}
    caught_up: set[str] = set()
    for path, at in tab.page.evaluate("window.__requests"):
        match = re.fullmatch(r"/v1/sessions/([^/]+)/items", path.partition("?")[0])
        if match and start <= float(at) < end:
            caught_up.add(match.group(1))
    return len(recycled - caught_up), len(recycled & caught_up)


def _requests_between(page: Page, start: float, end: float) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path, at in page.evaluate("window.__requests"):
        if start <= float(at) < end:
            kind = _request_kind(path)
            counts[kind] = counts.get(kind, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


@dataclass
class _StreamOpens:
    """Every stream request the page has made: session id and page time."""

    page: Page

    def all(self) -> list[tuple[str, float]]:
        return [(sid, float(at)) for sid, at in self.page.evaluate("window.__streamOpens")]

    def count(self, session_id: str | None = None) -> int:
        return sum(1 for sid, _ in self.all() if session_id is None or sid == session_id)


def _wait_until(done: Callable[[], bool], timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not done():
        assert time.monotonic() < deadline, "timed out waiting for the page"
        time.sleep(0.05)


@dataclass
class _Tab:
    """A page holding live streams, with the page time each one reaches its age cap."""

    page: Page
    opens: _StreamOpens
    sessions: tuple[str, ...]
    proxy: _StreamProxy
    due: dict[str, float] = field(default_factory=dict)
    seen: dict[str, int] = field(default_factory=dict)

    def now(self) -> float:
        return float(self.page.evaluate("Date.now()"))

    def note_opens(self) -> set[str]:
        """Record the streams that opened since the last call; each cap restarts at its open."""
        fresh = set()
        opens = self.opens.all()
        for session_id in self.sessions:
            times = [at for sid, at in opens if sid == session_id]
            if len(times) > self.seen.get(session_id, 0):
                self.seen[session_id] = len(times)
                self.due[session_id] = times[-1] + _MAX_STREAM_AGE_MS
                fresh.add(session_id)
        return fresh

    def advance(
        self, total_ms: float, step_ms: int = _STEP_MS, wait_s: float = _REAL_STEP_WAIT_S
    ) -> None:
        """Move page time forward in steps; between steps a real heartbeat reaches every stream."""
        remaining = round(total_ms)
        while remaining > 0:
            step = min(step_ms, remaining)
            self.page.clock.run_for(step)
            remaining -= step
            time.sleep(wait_s)
            self.note_opens()

    def advance_to_cap(self, before_ms: float) -> None:
        """Move page time to ``before_ms`` before the next stream reaches its age cap."""
        self.advance(min(self.due.values()) - before_ms - self.now())

    def settle(self, timeout_s: float = 30.0) -> None:
        """Wait in real time until no session holds two stream connections at once.

        Page time stands still meanwhile, so a replacement that is slow to answer under
        load is never judged by a deadline that page time ran past. A session between
        an abort and its reopen holds none, and the next clock step moves it on.
        """
        _wait_until(
            lambda: all(
                self.proxy.live_streams(f"/v1/sessions/{session_id}/stream") <= 1
                for session_id in self.sessions
            ),
            timeout_s,
        )

    def run_until(self, done: Callable[[], bool], timeout_s: float = 30.0) -> None:
        """Wait in real time while stepping page time, so page timers such as a
        reconnect's backoff fire."""
        deadline = time.monotonic() + timeout_s
        while not done():
            assert time.monotonic() < deadline, "timed out waiting for the page"
            self.page.clock.run_for(250)
            time.sleep(0.1)

    def step_through_recycles(self, timeout_ms: int = 30_000) -> None:
        """Step page time a second at a time until every stream has reopened and settled."""
        pending = set(self.sessions)
        stepped = 0
        while pending:
            assert stepped <= timeout_ms, f"streams never recycled: {sorted(pending)}"
            self.page.clock.run_for(1_000)
            stepped += 1_000
            time.sleep(0.25)
            pending -= self.note_opens()
            self.settle()


def _wait_for_stream(tab: _Tab, proxy: _StreamProxy, prefix: str, timeout_s: float = 30.0) -> None:
    """Step page time until at least one connection serves ``prefix``."""
    deadline = time.monotonic() + timeout_s
    while proxy.live_streams(prefix) < 1:
        assert time.monotonic() < deadline, f"no connection served {prefix} within {timeout_s} s"
        tab.page.clock.run_for(250)
        time.sleep(0.1)


def _open_two_live_streams(browser: Browser, stack: _Stack) -> tuple[_Tab, Callable[[], None]]:
    """Show the warm conversation, then switch to the viewed one; both streams stay live."""
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    page.add_init_script(_RECORD_STREAM_OPENS)
    opens = _StreamOpens(page)
    page.clock.install()
    page.goto(f"{stack.page_url}/c/{stack.warm}")
    expect(
        page.get_by_text(f"Seeded {stack.warm_title} message {_ITEMS_PER_SESSION - 1}:").first
    ).to_be_visible(timeout=60_000)
    sidebar_row = page.locator(f'li[data-sidebar-session-id="{stack.viewed}"] a').first
    expect(sidebar_row).to_be_visible(timeout=30_000)
    sidebar_row.click()
    page.wait_for_url(f"{stack.page_url}/c/{stack.viewed}")
    expect(
        page.get_by_text(f"Seeded {stack.viewed_title} message {_ITEMS_PER_SESSION - 1}:").first
    ).to_be_visible(timeout=60_000)
    _wait_until(lambda: opens.count(stack.viewed) >= 1 and opens.count(stack.warm) >= 1, 30)
    tab = _Tab(page, opens, (stack.warm, stack.viewed), stack.proxy)
    tab.note_opens()
    # Freeze page time on the next whole second (pause_at takes seconds): from here only
    # the tab's steps move it.
    page.clock.pause_at(math.ceil(tab.now() / 1_000) + 1)
    time.sleep(_REAL_STEP_WAIT_S)
    return tab, context.close


def _publish_item(base_url: str, session_id: str, text: str) -> None:
    httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "response_id": f"resp_{uuid.uuid4().hex[:8]}",
                "item_data": {
                    "role": "assistant",
                    "agent": "hello_world",
                    "content": [{"type": "output_text", "text": text}],
                },
            },
        },
        timeout=10.0,
    ).raise_for_status()


def _publish_status(base_url: str, session_id: str, status: str) -> None:
    httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={"type": "external_session_status", "data": {"status": status}},
        timeout=10.0,
    ).raise_for_status()


def _bubbles(page: Page, text: str):  # type: ignore[no-untyped-def]
    return page.locator('[data-testid="message-bubble"]').filter(
        has=page.get_by_text(text, exact=True)
    )


def _expect_once(page: Page, text: str, timeout_s: float = 30.0) -> None:
    """``text`` renders in exactly one message bubble."""
    deadline = time.monotonic() + timeout_s
    while True:
        # Flush the page's animation-frame batching under the paused clock.
        page.clock.run_for(100)
        found = _bubbles(page, text).count()
        if found == 1:
            return
        assert found == 0, f"{text!r} rendered in {found} bubbles"
        assert time.monotonic() < deadline, f"{text!r} never rendered"
        time.sleep(0.1)


# ── The budget ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Round:
    instructions: float
    idle_instructions_per_s: float
    wall_s: float
    server_cpu_ms: float
    runner_cpu_ms: float
    opens: int
    requests: dict[str, int]
    proven: int
    caught_up: int


@dataclass
class _Measured:
    rounds: list[_Round]
    control_instructions: list[float]
    unavailable: str | None
    loadavg: tuple[float, float, float]


def _idle_instructions_per_s(pid: int, window_s: float = _IDLE_SAMPLE_S) -> float:
    started = time.monotonic()
    counts, _ = count_process(pid, lambda: time.sleep(window_s))
    return counts.instructions / (time.monotonic() - started)


def _measure_round(tab: _Tab, stack: _Stack, counting: bool) -> _Round:
    """Both streams' age-cap recycles in a fixed span of page time.

    The count is every server instruction over the span. The server's idle rate just
    before it is reported, not subtracted: idle work is the same on every branch, and
    a short idle sample is noisier than the work it would remove.
    """
    pid = stack.server_pid
    tab.advance_to_cap(before_ms=2_000)
    before = tab.opens.count()
    idle_rate = _idle_instructions_per_s(pid) if counting else 0.0
    runner_pid = stack.server.runner.pid if stack.server.runner is not None else None

    span: list[float] = []

    def window() -> None:
        opened = time.monotonic()
        start = tab.now()
        span.append(start)
        tab.step_through_recycles()
        tab.advance(start + _ROUND_MS - tab.now(), step_ms=5_000, wait_s=0.3)
        span.append(tab.now())
        # Page time stands still from here; the last reads land meanwhile.
        time.sleep(max(1.5, _ROUND_WALL_S - (time.monotonic() - opened)))

    server_before = process_tree_cpu_s(pid)
    runner_before = process_tree_cpu_s(runner_pid) if runner_pid else 0.0
    started = time.monotonic()
    if counting:
        counts, _ = count_process(pid, window)
        instructions = float(counts.instructions)
    else:
        window()
        instructions = 0.0
    proven, caught_up = _recycle_outcomes(tab, span[0], span[1])
    return _Round(
        instructions=instructions,
        idle_instructions_per_s=idle_rate,
        wall_s=time.monotonic() - started,
        server_cpu_ms=(process_tree_cpu_s(pid) - server_before) * 1000,
        runner_cpu_ms=(process_tree_cpu_s(runner_pid) - runner_before) * 1000
        if runner_pid
        else 0.0,
        opens=tab.opens.count() - before,
        requests=_requests_between(tab.page, span[0], span[1]),
        proven=proven,
        caught_up=caught_up,
    )


def _measure_control(stack: _Stack, counting: bool) -> float:
    """Server instructions per bare ``GET /health``: the server's middleware and app, no store."""
    if not counting:
        return 0.0
    with httpx.Client(base_url=stack.base_url, timeout=30, trust_env=False) as client:
        client.get("/health").raise_for_status()

        def requests() -> None:
            for _ in range(CONTROL_REQUESTS):
                client.get("/health").raise_for_status()

        counts, _ = count_process(stack.server_pid, requests)
    return counts.instructions / CONTROL_REQUESTS


@pytest.fixture(scope="module")
def measured(browser: Browser, recycle_stack: _Stack) -> Iterator[_Measured]:
    stack = recycle_stack
    unavailable = instruction_counting_unavailable(stack.server_pid)
    counting = unavailable is None
    tab, close = _open_two_live_streams(browser, stack)
    rounds: list[_Round] = []
    controls: list[float] = []
    try:
        for index in range(WARMUP_ROUNDS + ROUNDS):
            started = time.monotonic()
            if index < WARMUP_ROUNDS:
                _measure_round(tab, stack, counting=False)
            else:
                controls.append(_measure_control(stack, counting))
                rounds.append(_measure_round(tab, stack, counting))
            print(
                f"[planned-recycle-cpu] round {index + 1 - WARMUP_ROUNDS} done in"
                f" {time.monotonic() - started:.1f}s real",
                flush=True,
            )
        controls.append(_measure_control(stack, counting))
    finally:
        close()
    loadavg = os.getloadavg()
    measured = _Measured(rounds, controls, unavailable, loadavg)
    for index, result in enumerate(rounds):
        ratio = f" ratio={_ratios(measured)[index]:.2f}" if counting else ""
        print(
            f"[planned-recycle-cpu] round {index + 1}:{ratio}"
            f" Minstr={result.instructions / 1e6:.1f}"
            f" control_Minstr={_control(measured) / 1e6:.3f}"
            f" idle_Minstr_per_s={result.idle_instructions_per_s / 1e6:.2f}"
            f" wall={result.wall_s:.1f}s server_cpu={result.server_cpu_ms:.0f}ms"
            f" runner_cpu={result.runner_cpu_ms:.0f}ms opens={result.opens}"
        )
        print(f"[planned-recycle-cpu]   requests {result.requests}")
        print(
            f"[planned-recycle-cpu]   recycles proven={result.proven} caught_up={result.caught_up}"
        )
    print(
        "[planned-recycle-cpu] recycles over the rounds:"
        f" proven={sum(result.proven for result in rounds)}"
        f" caught_up={sum(result.caught_up for result in rounds)}"
    )
    print(
        "[planned-recycle-cpu] control batches (M instr per bare /health):"
        f" {[round(value / 1e6, 3) for value in controls]}"
    )
    print(
        f"[planned-recycle-cpu] counting={unavailable or 'perf_event_open'}"
        f" loadavg={loadavg[0]:.1f}/{loadavg[1]:.1f}/{loadavg[2]:.1f}"
    )
    yield measured


def _control(measured: _Measured) -> float:
    """The run's instructions per bare ``GET /health``: the median over its batches."""
    return statistics.median(measured.control_instructions)


def _ratios(measured: _Measured) -> list[float]:
    """Each round's instructions over the run's control."""
    control = _control(measured)
    return [result.instructions / control for result in measured.rounds]


def test_every_round_recycles_both_streams(measured: _Measured) -> None:
    """Each round recycles each live conversation's stream once, with no extra reconnects."""
    assert [result.opens for result in measured.rounds] == [2] * ROUNDS


@requires_cpu_budgets
def test_planned_recycle_server_instructions_within_budget(measured: _Measured) -> None:
    """A recycle round stays under its instruction budget relative to one bare /health."""
    if measured.unavailable is not None:
        pytest.skip(f"cannot count server instructions: {measured.unavailable}")
    ratios = _ratios(measured)
    ratio = statistics.median(ratios)
    assert ratio <= INSTRUCTION_RATIO_BUDGET, (
        f"median server instructions per recycle round / per bare /health = {ratio:.2f}"
        f" > budget {INSTRUCTION_RATIO_BUDGET}; per round: {[round(r, 2) for r in ratios]}"
    )


# ── Correctness ──────────────────────────────────────────────────────────────


@pytest.fixture
def tab(browser: Browser, recycle_stack: _Stack) -> Iterator[_Tab]:
    opened, close = _open_two_live_streams(browser, recycle_stack)
    try:
        yield opened
    finally:
        close()


def test_items_published_around_a_recycle_appear_exactly_once(
    recycle_stack: _Stack, tab: _Tab
) -> None:
    """Items and a status change published while the streams recycle each land once."""
    stack = recycle_stack
    tab.advance_to_cap(before_ms=2_000)
    texts = [f"Published around the recycle {index} {uuid.uuid4().hex[:6]}" for index in range(12)]
    stop = threading.Event()

    def publish() -> None:
        _publish_status(stack.base_url, stack.viewed, "running")
        for text in texts:
            if stop.is_set():
                return
            _publish_item(stack.base_url, stack.viewed, text)
            time.sleep(0.25)
        _publish_status(stack.base_url, stack.viewed, "idle")

    publisher = threading.Thread(target=publish)
    publisher.start()
    try:
        time.sleep(0.5)
        tab.step_through_recycles()
        publisher.join(timeout=30)
    finally:
        stop.set()
        publisher.join(timeout=30)
    for text in texts:
        _expect_once(tab.page, text)
    expect(tab.page.locator('[data-testid="working-indicator"]')).to_have_count(0, timeout=15_000)


def test_a_dropped_stream_backfills_what_it_missed(recycle_stack: _Stack, tab: _Tab) -> None:
    """A connection reset mid-stream reconnects and backfills an item committed in the gap."""
    stack = recycle_stack
    prefix = f"/v1/sessions/{stack.viewed}/stream"
    # Right after setup the stream can sit between an abort and its reopen (a page timer) or
    # overlap a replacement; reset whatever serves it once something does.
    _wait_for_stream(tab, stack.proxy, prefix)
    before = tab.opens.count(stack.viewed)
    assert stack.proxy.drop(prefix, hold_s=2.0) >= 1
    text = f"Committed while the stream was down {uuid.uuid4().hex[:6]}"
    _publish_item(stack.base_url, stack.viewed, text)
    tab.run_until(lambda: tab.opens.count(stack.viewed) > before)
    _expect_once(tab.page, text)


def test_a_stream_that_stops_delivering_is_backfilled_at_its_recycle(
    recycle_stack: _Stack, tab: _Tab
) -> None:
    """A stream stalled before its recycle can't prove continuity; its lost item is backfilled."""
    stack = recycle_stack
    prefix = f"/v1/sessions/{stack.viewed}/stream"
    tab.advance(tab.due[stack.viewed] - 3_000 - tab.now())
    _wait_for_stream(tab, stack.proxy, prefix)
    assert stack.proxy.freeze(prefix) >= 1
    text = f"Sent into a stalled connection {uuid.uuid4().hex[:6]}"
    _publish_item(stack.base_url, stack.viewed, text)
    time.sleep(0.5)
    assert _bubbles(tab.page, text).count() == 0
    before = tab.opens.count(stack.viewed)
    # Past the viewed stream's cap, then past a replacement's 5 s proof deadline.
    tab.advance(10_000, step_ms=1_000, wait_s=0.25)
    tab.run_until(lambda: tab.opens.count(stack.viewed) > before)
    _expect_once(tab.page, text)
    # One stream for the recycle, proven or not, so the server sets up one stream (and runs its
    # connect snapshot once), as a reopen does.
    tab.advance(5_000, step_ms=1_000, wait_s=0.25)
    assert tab.opens.count(stack.viewed) - before == 1


def _refuse_next_stream(page: Page, session_id: str, retry_after_s: int) -> list[float]:
    refused: list[float] = []

    def refuse_once(route) -> None:  # type: ignore[no-untyped-def]
        if refused:
            route.continue_()
            return
        refused.append(time.monotonic())
        route.fulfill(
            status=429,
            headers={"content-type": "application/json", "retry-after": str(retry_after_s)},
            body='{"error": {"code": "rate_limited", "message": "Too many requests"}}',
        )

    page.route(re.compile(rf"/v1/sessions/{session_id}/stream"), refuse_once)
    return refused


def test_a_rate_limited_recycle_opens_no_stream_until_the_window_passes(
    recycle_stack: _Stack, tab: _Tab
) -> None:
    """A recycle refused with 429 opens no new stream until Retry-After passes."""
    stack = recycle_stack
    retry_after_s = 10
    refused = _refuse_next_stream(tab.page, stack.viewed, retry_after_s)
    tab.advance(tab.due[stack.viewed] - 2_000 - tab.now())
    tab.advance(3_000, step_ms=1_000, wait_s=0.25)
    _wait_until(lambda: bool(refused), 30)
    refused_at = tab.opens.count(stack.viewed)
    # Inside the window: no new stream.
    tab.advance((retry_after_s - 1) * 1_000, step_ms=1_000, wait_s=0.25)
    assert tab.opens.count(stack.viewed) == refused_at
    # Past it, with the window's jitter: the stream opens again.
    tab.advance(4_000, step_ms=1_000, wait_s=0.25)
    tab.run_until(lambda: tab.opens.count(stack.viewed) > refused_at)


def test_the_old_stream_keeps_delivering_while_a_refused_recycle_waits(
    recycle_stack: _Stack, tab: _Tab
) -> None:
    """While a recycle refused with 429 waits out the window, the old stream still delivers."""
    stack = recycle_stack
    refused = _refuse_next_stream(tab.page, stack.viewed, retry_after_s=10)
    tab.advance(tab.due[stack.viewed] - 2_000 - tab.now())
    tab.advance(3_000, step_ms=1_000, wait_s=0.25)
    _wait_until(lambda: bool(refused), 30)
    text = f"Delivered while the recycle waits {uuid.uuid4().hex[:6]}"
    _publish_item(stack.base_url, stack.viewed, text)
    _expect_once(tab.page, text, timeout_s=5.0)
