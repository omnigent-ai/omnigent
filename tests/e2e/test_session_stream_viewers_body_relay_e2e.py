"""E2E: a streaming session's SSE viewers get each delta without an extra relay on the loop.

Every open tab, shared viewer or embed of a session holds a
``GET /v1/sessions/{id}/stream``, and every delta the agent streams is written to
each of them. Work the server adds per delta and per viewer runs on the event
loop viewers x deltas times per turn. A middleware that hands each response
body chunk from the handler's task to its own task through an in-process
memory stream adds a cross-task hop to every one of those writes.

The server, runner, openai-agents harness and SSE viewers are real; only the
model endpoint is scripted. A bootstrap counts the response-body messages the
server process puts on anyio memory streams, and reads the event-loop thread's
CPU clock. Many viewers watch one session stream a long reply while a probe
GETs ``/health``. The relay count is deterministic, so it needs no timing
threshold: a body chunk may cross a memory stream for a handful of requests, not
once per delivered event. Every overlapping ``/health`` call must answer within
the limit. The loop CPU per delivered event is printed, and asserted against a
budget only in the CPU lane (``OMNIGENT_CPU_BUDGETS=1``), since CPU time depends
on the machine.

Run:
    uv run --no-sync pytest tests/e2e/test_session_stream_viewers_body_relay_e2e.py -v -s
    OMNIGENT_CPU_BUDGETS=1 uv run --no-sync pytest \
        tests/e2e/test_session_stream_viewers_body_relay_e2e.py -v -s
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.cpu_budget import cpu_budgets_enabled
from tests._helpers.loop_responsiveness import ProbeWindow, assert_responsive, out_of_process_probe
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Counts every ASGI response-body message put on
# an anyio memory stream (``send`` enqueues through ``send_nowait``), and reports
# that count with the event-loop thread's CPU time in a file the test reads.
_RELAY_STATS_BOOTSTRAP = """
import json
import os
import threading
import time

import anyio.streams.memory
import uvicorn.server

_STATS_FILE = os.environ["E2E_RELAY_STATS_FILE"]
_stats = {"body_relays": 0}
_loop_clock = []
_send_stream = anyio.streams.memory.MemoryObjectSendStream
_send_nowait = _send_stream.send_nowait


def _counting_send_nowait(self, item):
    if isinstance(item, dict) and item.get("type") == "http.response.body":
        _stats["body_relays"] += 1
    return _send_nowait(self, item)


_send_stream.send_nowait = _counting_send_nowait
_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    # A per-thread CPU clock isn't available on every platform (e.g. macOS).
    getcpuclockid = getattr(time, "pthread_getcpuclockid", None)
    _loop_clock.append(getcpuclockid(threading.get_ident()) if getcpuclockid else None)
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread


def _report():
    while True:
        if _loop_clock:
            clock = _loop_clock[0]
            stats = {**_stats, "loop_cpu_s": None if clock is None else time.clock_gettime(clock)}
            with open(_STATS_FILE + ".tmp", "w") as out:
                json.dump(stats, out)
            os.replace(_STATS_FILE + ".tmp", _STATS_FILE)
        time.sleep(0.05)


threading.Thread(target=_report, name="relay-stats", daemon=True).start()

from omnigent.cli import main

main()
"""
_VIEWERS = 25
_WORDS = 1000
_CHUNK_DELAY_S = 0.004
# A request may relay a few body messages (a small response, the stream's
# end). A per-event relay shows up as about one per delivered event.
_MAX_BODY_RELAYS_PER_DELIVERED_EVENT = 0.05
# CPU lane only: event-loop CPU per event delivered to a viewer.
_MAX_LOOP_CPU_US_PER_DELIVERED_EVENT = 52.0
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_TURN_TIMEOUT_S = 180.0


def _streaming_session(client: httpx.Client, *, runner_id: str, mock_url: str, model: str) -> str:
    """Create a runner-bound openai-agents session whose model calls go to the mock."""
    config = {
        "spec_version": 1,
        "name": model,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": model,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_url}/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = created.json()["session_id"]
    bind_session_runner(client.patch, "", session_id, runner_id)
    return session_id


class _Viewer:
    """Read one session's SSE stream like an open tab, keeping the text deltas."""

    def __init__(self, base_url: str, session_id: str) -> None:
        self.text: list[str] = []
        self.connected = threading.Event()
        self._stop = threading.Event()
        self._url = f"{base_url}/v1/sessions/{session_id}/stream"
        self._thread = threading.Thread(target=self._run, name=f"viewer-{session_id}", daemon=True)
        self._thread.start()

    @property
    def deltas(self) -> int:
        return len(self.text)

    def _run(self) -> None:
        delta_event = False
        with (
            httpx.Client(trust_env=False, timeout=httpx.Timeout(10.0, read=None)) as client,
            client.stream("GET", self._url) as response,
        ):
            response.raise_for_status()
            for line in response.iter_lines():
                if self._stop.is_set():
                    return
                if line.startswith("event:"):
                    self.connected.set()
                    delta_event = line == "event: response.output_text.delta"
                elif delta_event and line.startswith("data:"):
                    self.text.append(json.loads(line[len("data:") :])["delta"])
                    delta_event = False

    def stop(self) -> None:
        self._stop.set()


def _relay_stats(stats_file: Path) -> dict[str, Any]:
    """The server's next report, written after this call started."""
    try:
        seen = stats_file.stat().st_mtime_ns
    except FileNotFoundError:
        seen = None
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        time.sleep(0.1)
        try:
            if stats_file.stat().st_mtime_ns != seen:
                return json.loads(stats_file.read_text())
        except (FileNotFoundError, ValueError):
            continue
    raise AssertionError(f"the server stopped reporting relay stats to {stats_file}")


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[tuple[str, str, Path]]:
    """Yield ``(base_url, runner_id, stats_file)`` for a dedicated server and runner."""
    stats_file = tmp_path / "relay-stats.json"
    with server_runner(
        tmp_path / "stack",
        server_cwd=_REPO,
        server_bootstrap=_RELAY_STATS_BOOTSTRAP,
        server_env={"E2E_RELAY_STATS_FILE": str(stats_file)},
        health_timeout=300,
    ) as owned:
        owned.start_runner(cwd=_REPO)
        yield owned.base_url, owned.runner_id, stats_file


def test_many_viewers_get_streamed_deltas_without_a_per_event_body_relay(
    stack: tuple[str, str, Path], isolated_mock_llm_server_url: str, tmp_path: Path
) -> None:
    base_url, runner_id, stats_file = stack
    mock_url = isolated_mock_llm_server_url
    model = f"mock-sse-viewers-{uuid.uuid4().hex[:6]}"
    words = [f"word{i}" for i in range(_WORDS)]
    with httpx.Client(base_url=base_url, trust_env=False, timeout=30.0) as client:
        session_id = _streaming_session(
            client, runner_id=runner_id, mock_url=mock_url, model=model
        )
        configure_mock_llm(
            mock_url,
            [{"text": " ".join(words), "stream": True, "chunk_delay": _CHUNK_DELAY_S}],
            key=model,
        )
        viewers = [_Viewer(base_url, session_id) for _ in range(_VIEWERS)]
        try:
            for viewer in viewers:
                assert viewer.connected.wait(60), "SSE viewer never connected"
            # Keep pytest's SSE readers, GIL and GC pauses out of the server latency measurement.
            with out_of_process_probe(
                f"{base_url}/health", tmp_path / "health-subprocess.jsonl", interval_s=0.1
            ) as samples:
                before = _relay_stats(stats_file)
                started = time.monotonic()
                response_id = send_user_message_to_session(
                    client, session_id=session_id, content="Go."
                )
                result = poll_session_until_terminal(
                    client,
                    session_id=session_id,
                    response_id=response_id,
                    timeout=_TURN_TIMEOUT_S,
                )
                deadline = time.monotonic() + 60
                while min(v.deltas for v in viewers) < _WORDS and time.monotonic() < deadline:
                    time.sleep(0.05)
                ended = time.monotonic()
            window = ProbeWindow(
                "GET /health while viewers stream",
                started,
                ended,
                tuple(s for s in samples if s.started <= ended and s.finished >= started),
            )
            after = _relay_stats(stats_file)
        finally:
            for viewer in viewers:
                viewer.stop()

    # Positive evidence: the turn completed and every viewer got the whole reply live.
    assert result["status"] == "completed", (result.get("status"), result.get("error"))
    delta_counts = [viewer.deltas for viewer in viewers]
    assert min(delta_counts) >= _WORDS, delta_counts
    for viewer in viewers:
        assert "".join(viewer.text).split() == words
    delivered = sum(delta_counts)
    relays = after["body_relays"] - before["body_relays"]
    loop_cpu_us = (
        None
        if after["loop_cpu_s"] is None
        else (after["loop_cpu_s"] - before["loop_cpu_s"]) * 1e6 / delivered
    )
    print(json.dumps(window.as_dict()))
    print(
        json.dumps(
            {
                "viewers": _VIEWERS,
                "delivered_events": delivered,
                "body_relays": relays,
                "body_relays_per_delivered_event": round(relays / delivered, 4),
                "loop_cpu_us_per_delivered_event": (
                    None if loop_cpu_us is None else round(loop_cpu_us, 2)
                ),
            }
        )
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    problems = []
    if relays / delivered >= _MAX_BODY_RELAYS_PER_DELIVERED_EVENT:
        problems.append(
            f"the server relayed {relays} response-body messages through in-process memory "
            f"streams to deliver {delivered} streamed events ({relays / delivered:.2f} per "
            f"event; limit {_MAX_BODY_RELAYS_PER_DELIVERED_EVENT})"
        )
    if (
        cpu_budgets_enabled()
        and loop_cpu_us is not None
        and loop_cpu_us >= _MAX_LOOP_CPU_US_PER_DELIVERED_EVENT
    ):
        problems.append(
            f"event-loop CPU per delivered event: {loop_cpu_us:.1f} us "
            f"(budget {_MAX_LOOP_CPU_US_PER_DELIVERED_EVENT:.0f} us)"
        )
    assert not problems, "; ".join(problems)
