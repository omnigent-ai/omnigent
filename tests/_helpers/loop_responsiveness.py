"""Measure how quickly a real server answers while a heavy operation runs.

An event-loop regression test starts the real server (and its runner or host),
starts a :class:`ResponsivenessProbe`, runs the heavy operation, and asserts
that every probe call that overlapped the operation finished quickly::

    with rest_probe(base_url, "/health") as call, ResponsivenessProbe(call) as probe:
        probe.wait_for_samples(5)  # warm, healthy baseline before the load
        started = probe.mark()
        run_heavy_operation()
        window = probe.window(started, probe.mark(), label="heavy operation")
    assert_responsive(window, max_latency_s=2.0, min_samples=5)

The probe issues one call at a time from its own thread, so a loop stall of S
seconds shows up as one sample of roughly S seconds. Each call's timeout is far
above any threshold, so a stalled server yields a slow sample, not a lost one.
The client never times the server's internals: what it measures is what a user
waiting on the same request would see. An :func:`out_of_process_probe` records
REST timings with a separate GIL and heap to distinguish client-side pauses.
"""

from __future__ import annotations

import inspect
import json
import math
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
from websockets.sync.client import ClientConnection, connect

from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until

ProbeCall = Callable[[], None]


@dataclass(frozen=True)
class ProbeSample:
    """One probe call.

    :param started: ``time.monotonic()`` when the call was sent.
    :param latency_s: Seconds until the call finished or failed.
    :param error: ``None`` on success, else the failure, e.g. ``"HTTP 503"``.
    """

    started: float
    latency_s: float
    error: str | None = None
    sent: float | None = None
    headers: float | None = None
    body: float | None = None
    cpu_s: float | None = None
    gc_pauses: tuple[tuple[str, float, float], ...] = ()

    @property
    def finished(self) -> float:
        """``time.monotonic()`` when the call finished."""
        return self.started + self.latency_s


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """Nearest-rank quantile of a sorted, non-empty sequence."""
    index = max(0, math.ceil(q * len(sorted_values)) - 1)
    return sorted_values[index]


@dataclass(frozen=True)
class ProbeWindow:
    """Probe samples that overlapped one phase of a scenario.

    :param label: Phase name used in failure messages, e.g. ``"heavy operation"``.
    :param start: ``time.monotonic()`` when the phase started.
    :param end: ``time.monotonic()`` when the phase ended.
    :param samples: Calls that were in flight at any point during the phase.
    """

    label: str
    start: float
    end: float
    samples: tuple[ProbeSample, ...]

    @property
    def latencies(self) -> list[float]:
        """Sorted latencies in seconds."""
        return sorted(sample.latency_s for sample in self.samples)

    @property
    def errors(self) -> list[ProbeSample]:
        """Samples whose call failed."""
        return [sample for sample in self.samples if sample.error is not None]

    def quantile(self, q: float) -> float:
        """Latency quantile in seconds, e.g. ``quantile(0.95)``; ``nan`` when empty."""
        values = self.latencies
        return _quantile(values, q) if values else math.nan

    @property
    def max_s(self) -> float:
        """Slowest call in seconds; ``nan`` when empty."""
        return self.quantile(1.0)

    def describe(self, *, slowest: int = 5) -> str:
        """One-paragraph summary for assertion messages and evidence logs."""
        values = self.latencies
        head = (
            f"{self.label}: {len(values)} probe calls over {self.end - self.start:.2f}s"
            f" (p50 {self.quantile(0.5) * 1000:.0f} ms, p95 {self.quantile(0.95) * 1000:.0f} ms,"
            f" max {self.max_s * 1000:.0f} ms, {len(self.errors)} errors)"
        )
        worst = sorted(self.samples, key=lambda s: s.latency_s, reverse=True)[:slowest]
        rows = [
            f"  +{s.started - self.start:.2f}s: {s.latency_s * 1000:.0f} ms"
            + (f" ({s.error})" if s.error else "")
            for s in worst
        ]
        return "\n".join([head, *rows])

    def as_dict(self) -> dict[str, object]:
        """JSON-safe summary for before/after tables."""
        return {
            "label": self.label,
            "duration_s": round(self.end - self.start, 3),
            "count": len(self.samples),
            "errors": len(self.errors),
            "p50_ms": round(self.quantile(0.5) * 1000, 1),
            "p95_ms": round(self.quantile(0.95) * 1000, 1),
            "max_ms": round(self.max_s * 1000, 1),
        }


class ResponsivenessProbe:
    """Call ``call`` back to back on a daemon thread and record every latency.

    :param call: Performs one probe request and raises on failure. Build it with
        :func:`rest_probe` or :func:`session_updates_probe`.
    :param interval_s: Pause after each call, e.g. ``0.1``. Keep it small so a
        short stall cannot fall between two calls.
    :param name: Thread name, for py-spy dumps of the test process.
    """

    def __init__(self, call: ProbeCall, *, interval_s: float = 0.1, name: str = "probe") -> None:
        self._call = call
        self._interval_s = interval_s
        self._samples: list[ProbeSample] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def __enter__(self) -> ResponsivenessProbe:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        # An in-flight call ends at its own timeout at the latest.
        self._thread.join(timeout=120)

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            error = None
            try:
                self._call()
            except Exception as exc:  # recorded and asserted on by the test
                error = f"{type(exc).__name__}: {exc}"[:300]
            sample = ProbeSample(started, time.monotonic() - started, error)
            with self._lock:
                self._samples.append(sample)
            self._stop.wait(self._interval_s)

    @staticmethod
    def mark() -> float:
        """Return a phase boundary on the probe's clock (``time.monotonic()``)."""
        return time.monotonic()

    def samples(self) -> list[ProbeSample]:
        """All samples so far, oldest first."""
        with self._lock:
            return list(self._samples)

    def wait_for_samples(self, count: int, *, timeout_s: float = 60.0) -> None:
        """Block until at least ``count`` calls have finished.

        :raises AssertionError: If they don't finish within ``timeout_s``.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if len(self.samples()) >= count:
                return
            time.sleep(0.05)
        raise AssertionError(f"probe finished {len(self.samples())}/{count} calls in {timeout_s}s")

    def window(self, start: float, end: float, *, label: str) -> ProbeWindow:
        """Samples in flight at any time in ``[start, end]``, including a call
        still running at ``end``: a stall must not escape by outlasting the phase.

        Waits for that in-flight call to finish, so call this before leaving the
        ``with`` block.
        """
        deadline = time.monotonic() + 120
        while self._thread.is_alive() and time.monotonic() < deadline:
            samples = self.samples()
            if samples and samples[-1].finished >= end:
                break
            time.sleep(0.05)
        overlapping = tuple(s for s in self.samples() if s.started <= end and s.finished >= start)
        return ProbeWindow(label, start, end, overlapping)


class GCRecorder:
    """Record collection intervals on the same monotonic clock as the samples."""

    def __init__(self) -> None:
        self.pauses: list[tuple[str, float, float]] = []
        self.started = 0.0

    def __call__(self, phase: str, info: dict[str, int]) -> None:
        now = time.monotonic()
        if phase == "start":
            self.started = now
        else:
            self.pauses.append((f"GC gen{info['generation']}", self.started, now))


# Neither the isolated probe nor a pinned server can import checkout helpers.
GC_BOOTSTRAP = "import gc, time\n" + inspect.getsource(GCRecorder)
SERVER_LOOP_TIMINGS_BOOTSTRAP = (
    GC_BOOTSTRAP
    + """
import asyncio
import json
import os
import sys
import threading
import traceback
import uvicorn

try:
    import resource
except ImportError:
    resource = None

main_loop = uvicorn.Server.main_loop


def thread_switches():
    if sys.platform != "linux" or not hasattr(resource, "RUSAGE_THREAD"):
        return None
    usage = resource.getrusage(resource.RUSAGE_THREAD)
    return usage.ru_nvcsw, usage.ru_nivcsw


async def monitored_loop(server):
    loop = asyncio.get_running_loop()
    recorder = GCRecorder()
    lag = []
    loop_holds = []
    previous_thread_cpu = time.thread_time()
    previous_process_cpu = time.process_time()
    previous_switches = thread_switches()
    last_tick = time.monotonic()
    loop_thread_id = threading.get_ident()
    stopped = threading.Event()

    def watchdog():
        due = time.monotonic() + 0.005
        captured_tick = None
        while not stopped.wait(0.005):
            now = time.monotonic()
            tick_at = last_tick
            lateness = max(0.0, now - due)
            # A late wake still matters if the loop ticked first after a process pause.
            if (now - tick_at >= 0.050 or lateness >= 0.050) and tick_at != captured_tick:
                frame = sys._current_frames().get(loop_thread_id)
                stack = "unavailable"
                if frame is not None:
                    stack = "".join(traceback.format_stack(frame, limit=15))
                name = (
                    f"watchdog wake-lateness {lateness * 1000:.1f} ms "
                    f"loop-no-tick {(now - tick_at) * 1000:.1f} ms\\n{stack}"
                )
                lag.append((name, min(tick_at, due - 0.005), now))
                captured_tick = tick_at
            due = time.monotonic() + 0.005

    def tick(due):
        nonlocal timer, previous_thread_cpu, previous_process_cpu, previous_switches, last_tick
        now = time.monotonic()
        thread_cpu = time.thread_time()
        process_cpu = time.process_time()
        switches = thread_switches()
        if now - due >= 0.001:
            # High thread CPU means a busy loop; high process CPU alone points to other threads.
            # Low CPU in both needs the watchdog to separate blocking from descheduling.
            name = (
                f"loop lag thread-cpu {(thread_cpu - previous_thread_cpu) * 1000:.1f} ms "
                f"process-cpu {(process_cpu - previous_process_cpu) * 1000:.1f} ms"
            )
            if switches is not None and previous_switches is not None:
                name += (
                    f" context-switches voluntary {switches[0] - previous_switches[0]}"
                    f" involuntary {switches[1] - previous_switches[1]}"
                )
            lag.append((name, due, now))
            loop_holds.append((process_cpu - previous_process_cpu, due, now))
        previous_thread_cpu = thread_cpu
        previous_process_cpu = process_cpu
        previous_switches = switches
        last_tick = now
        timer = loop.call_later(0.005, tick, now + 0.005)

    timer = loop.call_soon(tick, time.monotonic())
    watcher = threading.Thread(target=watchdog, name="loop-watchdog", daemon=True)
    watcher.start()
    gc.callbacks.append(recorder)
    try:
        await main_loop(server)
    finally:
        timer.cancel()
        stopped.set()
        watcher.join()
        gc.callbacks.remove(recorder)
        with open(os.environ["E2E_SERVER_TIMINGS"], "w") as output:
            json.dump({"events": lag + recorder.pauses, "loop_holds": loop_holds}, output)


uvicorn.Server.main_loop = monitored_loop
from omnigent.cli import main
main()
"""
)


_OUT_OF_PROCESS_PROBE = (
    GC_BOOTSTRAP
    + """
import http.client
import json
import select
import sys
from urllib.parse import urlsplit

url = urlsplit(sys.argv[1])
connection_type = (
    http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
)
connection = connection_type(url.hostname, url.port, timeout=60)
recorder = GCRecorder()
gc.callbacks.append(recorder)
with open(sys.argv[2], "w", buffering=1) as output:
    while True:
        recorder.pauses.clear()
        sent = headers = body = None
        cpu_start = time.process_time()
        started = time.monotonic()
        error = None
        try:
            connection.request("GET", url.path or "/")
            sent = time.monotonic()
            response = connection.getresponse()
            headers = time.monotonic()
            response.read()
            body = time.monotonic()
            if response.status != 200:
                error = f"HTTP {response.status}"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
            connection.close()
        latency = time.monotonic() - started
        cpu = time.process_time() - cpu_start
        output.write(json.dumps(dict(
            started=started, latency_s=latency, error=error, sent=sent, headers=headers,
            body=body, cpu_s=cpu, gc_pauses=recorder.pauses,
        )) + "\\n")
        if select.select([sys.stdin], [], [], float(sys.argv[3]))[0]:
            break
connection.close()
"""
)


@contextmanager
def out_of_process_probe(
    url: str, output: Path, *, interval_s: float = 0.025
) -> Iterator[list[ProbeSample]]:
    """Probe a REST URL independently of pytest; populate samples on context exit.

    Wait for the first completed call before yielding. Closing stdin stops the
    child after its current call, retaining samples that outlast the load window.
    """
    # 25 ms gaps still catch any block over ~75 ms; shorter ones may fall between requests.
    samples: list[ProbeSample] = []
    with subprocess.Popen(
        [sys.executable, "-I", "-c", _OUT_OF_PROCESS_PROBE, url, str(output), str(interval_s)],
        stdin=subprocess.PIPE,
    ) as process:
        try:
            poll_until(
                lambda: (
                    (output.exists() and output.stat().st_size > 0) or process.poll() is not None
                ),
                timeout_s=65,
                interval_s=0.01,
            )
            assert process.poll() is None, f"probe subprocess exited: {process.returncode}"
            yield samples
        finally:
            assert process.stdin is not None
            process.stdin.close()
            try:
                process.wait(timeout=65)
            finally:
                terminate_process(process)
            for line in output.read_text().splitlines():
                record = json.loads(line)
                record["gc_pauses"] = tuple(map(tuple, record["gc_pauses"]))
                samples.append(ProbeSample(**record))


def format_stall_diagnostics(
    window: ProbeWindow,
    samples: Sequence[ProbeSample],
    *,
    started_wall: float,
    server_events: Sequence[tuple[str, float, float]] | None,
    pytest_gc_pauses: Sequence[tuple[str, float, float]] = (),
    milestones: Sequence[tuple[float, str]] = (),
) -> str:
    """Correlate the slowest probe with nearby samples and overlapping server events."""
    origin = datetime.fromtimestamp(started_wall, UTC).isoformat(timespec="microseconds")

    def offset(at: float | None) -> str:
        return "-" if at is None else f"{(at - window.start) * 1000:.3f}"

    diagnostics = [f"Stall diagnostics (ms from {origin})"]
    if window.samples:
        slow = max(window.samples, key=lambda sample: sample.latency_s)
        index = samples.index(slow)
        diagnostics.append("  probe start sent headers body total CPU GC-count (* slowest)")
        for sample in samples[max(0, index - 10) : index + 11]:
            cpu = "-" if sample.cpu_s is None else f"{sample.cpu_s * 1000:.3f}"
            diagnostics.append(
                f"  {'*' if sample is slow else ' '} {offset(sample.started)} "
                f"{offset(sample.sent)} {offset(sample.headers)} {offset(sample.body)} "
                f"{sample.latency_s * 1000:.3f} {cpu} {len(sample.gc_pauses)}"
            )

        def overlaps(source: str, events: Sequence[tuple[str, float, float]]) -> None:
            matches = [
                f"  {source} {name} {offset(start)}..{offset(end)} ({(end - start) * 1000:.3f} ms)"
                for name, start, end in sorted(events, key=lambda event: event[1])
                if start <= slow.finished and end >= slow.started
            ]
            diagnostics.extend(matches[:50] or [f"  {source} none overlapping slowest"])
            if len(matches) > 50:
                diagnostics.append(f"  {source} {len(matches) - 50} more events")

        overlaps("probe", slow.gc_pauses)
        if server_events is not None:
            overlaps("server (loop lag >=1 ms, watchdog or GC)", server_events)

    diagnostics.extend(
        f"  pytest {name} {offset(start)}..{offset(end)}"
        for name, start, end in pytest_gc_pauses
        if end - start >= 0.005
    )
    diagnostics.extend(f"  {event} {offset(at)}" for at, event in sorted(milestones))
    return "\n".join(diagnostics[:160])


def assert_responsive(window: ProbeWindow, *, max_latency_s: float, min_samples: int) -> None:
    """Fail unless the probe stayed fast for the whole window.

    :param window: The phase to check, from :meth:`ResponsivenessProbe.window`.
    :param max_latency_s: The slowest acceptable call. Pick it far from both
        sides: several times the healthy maximum, and several times below the
        stall the regression produces.
    :param min_samples: Calls that must overlap the phase. This is the positive
        evidence that the probe ran during the heavy operation at all.
    """
    assert not window.errors, f"probe calls failed during {window.label!r}\n{window.describe()}"
    # A stall also starves the call count, so report it as the stall it is.
    if window.samples:
        assert window.max_s <= max_latency_s, (
            f"server stalled for {window.max_s:.2f}s (limit {max_latency_s:.2f}s) during "
            f"{window.label!r}\n{window.describe()}"
        )
    assert window.samples and len(window.samples) >= min_samples, (
        f"probe recorded no samples during {window.label!r}"
        if not window.samples
        else f"only {len(window.samples)} probe calls overlapped {window.label!r}; "
        f"expected at least {min_samples}\n{window.describe()}"
    )


@contextmanager
def rest_probe(
    base_url: str,
    path: str,
    *,
    params: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 60.0,
) -> Iterator[ProbeCall]:
    """Yield a call that GETs ``path`` on its own connection and requires 200.

    Use an endpoint that does no blocking work of its own (``/health``) to
    measure the loop, or the user's real request (``/v1/sessions/{id}``) to
    measure what they wait for.
    """
    with httpx.Client(base_url=base_url, trust_env=False, timeout=timeout_s) as client:

        def call() -> None:
            response = client.get(path, params=params, headers=headers)
            if response.status_code != 200:
                raise AssertionError(f"HTTP {response.status_code}: {response.text[:200]}")

        yield call


@contextmanager
def session_updates_probe(
    base_url: str,
    session_ids: Sequence[str],
    *,
    timeout_s: float = 60.0,
) -> Iterator[ProbeCall]:
    """Yield a call that round-trips one ``watch`` frame on ``/v1/sessions/updates``.

    This is the web sidebar's socket: the client sends ``watch`` and the server
    answers with a ``snapshot`` of those sessions. Heartbeats and deltas that
    arrive in between are skipped.
    """
    url = base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
    # Loopback only; never route the probe through an ambient proxy.
    no_proxy = {"proxy": None} if "proxy" in inspect.signature(connect).parameters else {}
    socket: ClientConnection = connect(
        f"{url}/v1/sessions/updates", open_timeout=timeout_s, **no_proxy
    )
    frame = json.dumps({"type": "watch", "session_ids": list(session_ids)})
    try:

        def call() -> None:
            socket.send(frame)
            deadline = time.monotonic() + timeout_s
            while True:
                message = json.loads(socket.recv(timeout=max(0.0, deadline - time.monotonic())))
                if message.get("type") == "snapshot":
                    return

        yield call
    finally:
        socket.close()
