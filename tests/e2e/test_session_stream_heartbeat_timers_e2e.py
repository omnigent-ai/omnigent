"""E2E: an SSE session-stream subscriber arms no loop timer per delivered event.

``GET /v1/sessions/{id}/stream`` sends a heartbeat when no event has arrived for an
interval. Every live event a subscriber waits for used to arm, cancel and close a loop
timer just to bound that wait, so busy streams paid one timer per event per viewer.

This boots a real ``omnigent server`` (``isolated_local_server``) with a test-owned
bootstrap that:
- builds the server's event loop as a counting subclass of the loop class uvicorn picks
  (uvloop when installed), whose ``call_at`` / ``call_later`` count and call through;
- sets the stream heartbeat interval to ``HEARTBEAT_INTERVAL_S``;
- publishes events into one session's stream from a worker thread when asked, the way
  producers publish, and records the timer count at the window's edges.

One real SSE client subscribes. The test measures an idle window (heartbeats only), then
``EVENTS`` events published ``SPACING_S`` apart, then another idle window. Timers per
event are the publish window's timers, less the idle rate over the same time, divided by
the events delivered. It also checks that every event arrives once and in order, and
that heartbeats keep their cadence when the stream is idle.
"""

from __future__ import annotations

import itertools
import json
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.live_server import isolated_local_server

pytestmark = [
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux event loop"),
    pytest.mark.timeout(300),
    pytest.mark.min_server_version("0.26.0"),
]

HEARTBEAT_INTERVAL_S = 1.0
EVENTS = 500
SPACING_S = 0.002
IDLE_WINDOW_S = 2.5
# Loop timers armed per delivered event, net of the idle rate: one per event when each
# wait arms its own timeout, about zero when a subscriber keeps one wakeup.
TIMERS_PER_EVENT_BUDGET = 0.2

_BOOTSTRAP = f"""
import asyncio
import json
import os
import threading
import time

import uvicorn.config

import omnigent.server.routes._sessions.helpers as session_helpers
from omnigent.runtime import session_stream

_STATE_FILE = os.environ["E2E_TIMER_STATE_FILE"]
_TRIGGER_FILE = os.environ["E2E_PUBLISH_TRIGGER_FILE"]
_STOP_FILE = os.environ["E2E_PUBLISH_STOP_FILE"]
_lock = threading.Lock()
_state = {{"loop": None, "timers": 0}}
_nested = threading.local()

session_helpers._SESSION_STREAM_HEARTBEAT_INTERVAL_S = {HEARTBEAT_INTERVAL_S!r}
_get_loop_factory = uvicorn.config.Config.get_loop_factory


def _counted(name):
    def method(self, *args, **kwargs):
        call = getattr(super(type(self), self), name)
        # uvloop's call_at defers to call_later and asyncio's the other way round:
        # count only the outermost call. Either way, call straight through.
        if getattr(_nested, "active", False):
            return call(*args, **kwargs)
        _nested.active = True
        try:
            with _lock:
                _state["timers"] += 1
            return call(*args, **kwargs)
        finally:
            _nested.active = False

    return method


def _counting_loop_factory(self):
    base_factory = _get_loop_factory(self) or asyncio.new_event_loop
    probe = base_factory()
    base = type(probe)
    probe.close()
    methods = {{"call_at": _counted("call_at"), "call_later": _counted("call_later")}}
    counting = type("CountingLoop", (base,), methods)
    _state["loop"] = f"{{base.__module__}}.{{base.__qualname__}}"
    return counting


uvicorn.config.Config.get_loop_factory = _counting_loop_factory


def _snapshot(**extra):
    with _lock:
        state = dict(_state, **extra)
    with open(_STATE_FILE + ".tmp", "w") as out:
        json.dump(state, out)
    os.replace(_STATE_FILE + ".tmp", _STATE_FILE)


def _publisher():
    while not os.path.exists(_TRIGGER_FILE):
        time.sleep(0.02)
    with open(_TRIGGER_FILE) as trigger:
        request = json.load(trigger)
    with _lock:
        idle_start = (_state["timers"], time.monotonic())
    time.sleep(request["idle_s"])
    with _lock:
        publish_start = (_state["timers"], time.monotonic())
    recipients = 0
    for index in range(request["events"]):
        recipients += session_stream.publish(
            request["conversation_id"],
            {{"type": "response.output_text.delta", "delta": str(index), "index": index}},
        )
        time.sleep(request["spacing_s"])
    while not os.path.exists(_STOP_FILE):
        time.sleep(0.01)
    with _lock:
        publish_end = (_state["timers"], time.monotonic())
    _snapshot(
        idle_start=idle_start,
        publish_start=publish_start,
        publish_end=publish_end,
        recipients=recipients,
    )


threading.Thread(target=_publisher, name="e2e-stream-publisher", daemon=True).start()

from omnigent.cli import main

main()
"""


@dataclass(frozen=True)
class _Server:
    base_url: str
    root: Path
    state_file: Path
    trigger_file: Path
    stop_file: Path


@contextmanager
def _server(tmp_path: Path) -> Iterator[_Server]:
    root = tmp_path / "server"
    files = {
        "state_file": tmp_path / "timer-state.json",
        "trigger_file": tmp_path / "publish-trigger.json",
        "stop_file": tmp_path / "publish-stop",
    }
    with isolated_local_server(
        root,
        bootstrap=_BOOTSTRAP,
        env={
            "E2E_TIMER_STATE_FILE": str(files["state_file"]),
            "E2E_PUBLISH_TRIGGER_FILE": str(files["trigger_file"]),
            "E2E_PUBLISH_STOP_FILE": str(files["stop_file"]),
        },
    ) as base_url:
        yield _Server(base_url=base_url, root=root, **files)


def _read_stream(
    base_url: str, session_id: str, frames: list[tuple[float, dict[str, Any]]]
) -> None:
    """Append every SSE frame with its arrival time until the server closes the stream."""
    with (
        httpx.Client(base_url=base_url, trust_env=False, timeout=None) as client,
        client.stream("GET", f"/v1/sessions/{session_id}/stream") as response,
    ):
        assert response.status_code == 200, response.read()
        for line in response.iter_lines():
            if line.startswith("data: ") and line != "data: [DONE]":
                frames.append((time.monotonic(), json.loads(line[len("data: ") :])))


def _wait_for(predicate: Any, timeout_s: float, what: str) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def test_session_stream_arms_no_timer_per_delivered_event(tmp_path: Path) -> None:
    with _server(tmp_path) as server:
        session_id = (
            SqlAlchemyConversationStore(f"sqlite:///{server.root / 'chat.db'}")
            .create_conversation(title="stream", agent_id=uuid4().hex)
            .id
        )
        frames: list[tuple[float, dict[str, Any]]] = []
        reader = threading.Thread(
            target=_read_stream, args=(server.base_url, session_id, frames), daemon=True
        )
        reader.start()
        _wait_for(lambda: frames, 30, "the stream's ready event")

        def deltas() -> list[int]:
            return [
                frame["index"]
                for _, frame in list(frames)
                if frame.get("type") == "response.output_text.delta"
            ]

        server.trigger_file.write_text(
            json.dumps(
                {
                    "conversation_id": session_id,
                    "events": EVENTS,
                    "spacing_s": SPACING_S,
                    "idle_s": IDLE_WINDOW_S,
                }
            )
        )
        _wait_for(lambda: len(deltas()) >= EVENTS, 60, f"{EVENTS} events")
        server.stop_file.write_text("stop")
        _wait_for(server.state_file.exists, 10, "the publisher's timer counts")
        state = json.loads(server.state_file.read_text())
        idle_ended = time.monotonic()
        time.sleep(3.5 * HEARTBEAT_INTERVAL_S)
        idle_heartbeats = [
            at
            for at, frame in list(frames)
            if frame.get("type") == "session.heartbeat" and at > idle_ended
        ]

    (idle_timers, idle_t0), (publish_timers, publish_t0) = (
        state["idle_start"],
        state["publish_start"],
    )
    end_timers, end_t = state["publish_end"]
    idle_rate = (publish_timers - idle_timers) / (publish_t0 - idle_t0)
    per_event = ((end_timers - publish_timers) - idle_rate * (end_t - publish_t0)) / EVENTS
    gaps = [later - earlier for earlier, later in itertools.pairwise(idle_heartbeats)]
    print(
        json.dumps(
            {
                "loop": state["loop"],
                "timers_per_event": round(per_event, 3),
                "budget": TIMERS_PER_EVENT_BUDGET,
                "idle_timers_per_s": round(idle_rate, 2),
                "publish_window_timers": end_timers - publish_timers,
                "publish_window_s": round(end_t - publish_t0, 2),
                "recipients": state["recipients"],
                "idle_heartbeat_gaps_s": [round(gap, 2) for gap in gaps],
            }
        )
    )
    assert state["loop"], "the counting loop was never built; the server ran some other loop"
    assert deltas() == list(range(EVENTS)), "events missing, duplicated or out of order"
    assert state["recipients"] == EVENTS, state["recipients"]
    # The idle window's heartbeat waits arm timers on every build, so the counter works.
    assert publish_timers > idle_timers, state
    assert len(idle_heartbeats) >= 3, idle_heartbeats
    assert all(0.8 * HEARTBEAT_INTERVAL_S <= gap <= 1.6 * HEARTBEAT_INTERVAL_S for gap in gaps), (
        gaps
    )
    assert per_event < TIMERS_PER_EVENT_BUDGET, (
        f"{per_event:.2f} loop timers armed per delivered event on {state['loop']} "
        f"(budget {TIMERS_PER_EVENT_BUDGET})"
    )
