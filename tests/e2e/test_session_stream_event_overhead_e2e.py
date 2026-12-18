"""E2E: delivering a streamed event to an SSE viewer does no per-event task-group work.

Every event a session publishes goes to every open tab's
``GET /v1/sessions/{id}/stream``. Work the server repeats for each event and
each viewer runs on the event loop thousands of times per turn, so it must stay
small. Spawning and cancelling an anyio task group per delivered event is the
kind of per-event cost that saturated the loop at a few dozen streaming
sessions.

The server, runner, openai-agents harness and SSE viewers are real; only the
model endpoint is scripted. A bootstrap counts the anyio task groups the server
process creates. Three viewers watch one session stream a long reply, every
delta crossing runner -> tunnel -> server -> SSE. The count is deterministic,
so the test needs no timing threshold: the server may create a handful of task
groups per request, not one per delivered event.

Run: uv run --no-sync pytest tests/e2e/test_session_stream_event_overhead_e2e.py -v -s
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts: counts every anyio task group the server
# process creates and keeps the running total in a file the test reads.
_COUNT_TASK_GROUPS_BOOTSTRAP = """
import os
import threading
import time

import anyio

_COUNT_FILE = os.environ["E2E_TASK_GROUP_COUNT_FILE"]
_created = 0
_create_task_group = anyio.create_task_group


def _counting_create_task_group(*args, **kwargs):
    global _created
    _created += 1
    return _create_task_group(*args, **kwargs)


anyio.create_task_group = _counting_create_task_group


def _report():
    while True:
        with open(_COUNT_FILE + ".tmp", "w") as out:
            out.write(str(_created))
        os.replace(_COUNT_FILE + ".tmp", _COUNT_FILE)
        time.sleep(0.05)


threading.Thread(target=_report, name="task-group-count", daemon=True).start()

from omnigent.cli import main

main()
"""
_VIEWERS = 3
_WORDS = 1000
_CHUNK_DELAY_S = 0.002
# A request costs a few task groups (middleware, response, disconnect
# listener). A per-event cost shows up as about one per delivered event.
_MAX_TASK_GROUPS_PER_DELIVERED_EVENT = 0.2
_TURN_TIMEOUT_S = 120.0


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
    """Read one session's SSE stream like an open chat tab, counting text deltas."""

    def __init__(self, base_url: str, session_id: str) -> None:
        self.deltas = 0
        self.connected = threading.Event()
        self._stop = threading.Event()
        self._url = f"{base_url}/v1/sessions/{session_id}/stream"
        self._thread = threading.Thread(target=self._run, name=f"viewer-{session_id}", daemon=True)
        self._thread.start()

    def _run(self) -> None:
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
                if line == "event: response.output_text.delta":
                    self.deltas += 1

    def stop(self) -> None:
        self._stop.set()


def _task_groups_created(count_file: Path) -> int:
    """The server's running total, once it has stopped changing."""
    previous = None
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            current = int(count_file.read_text())
        except (FileNotFoundError, ValueError):
            current = None
        if current is not None and current == previous:
            return current
        previous = current
        time.sleep(0.2)
    raise AssertionError(f"task-group count never settled (last {previous})")


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[tuple[str, str, Path]]:
    """Yield ``(base_url, runner_id, count_file)`` for a dedicated server and runner."""
    count_file = tmp_path / "task-groups-created"
    with server_runner(
        tmp_path / "stack",
        server_cwd=_REPO,
        server_bootstrap=_COUNT_TASK_GROUPS_BOOTSTRAP,
        server_env={"E2E_TASK_GROUP_COUNT_FILE": str(count_file)},
        health_timeout=120,
    ) as owned:
        owned.start_runner(cwd=_REPO)
        yield owned.base_url, owned.runner_id, count_file


def test_streamed_events_reach_viewers_without_per_event_task_groups(
    stack: tuple[str, str, Path], isolated_mock_llm_server_url: str
) -> None:
    base_url, runner_id, count_file = stack
    mock_url = isolated_mock_llm_server_url
    model = f"mock-sse-overhead-{uuid.uuid4().hex[:6]}"
    with httpx.Client(base_url=base_url, trust_env=False, timeout=30.0) as client:
        session_id = _streaming_session(
            client, runner_id=runner_id, mock_url=mock_url, model=model
        )
        reply = " ".join(f"word{i}" for i in range(_WORDS))
        configure_mock_llm(
            mock_url,
            [{"text": reply, "stream": True, "chunk_delay": _CHUNK_DELAY_S}],
            key=model,
        )
        viewers = [_Viewer(base_url, session_id) for _ in range(_VIEWERS)]
        try:
            for viewer in viewers:
                assert viewer.connected.wait(30), "SSE viewer never connected"
            before = _task_groups_created(count_file)
            response_id = send_user_message_to_session(
                client, session_id=session_id, content="Go."
            )
            result = poll_session_until_terminal(
                client, session_id=session_id, response_id=response_id, timeout=_TURN_TIMEOUT_S
            )
            deadline = time.monotonic() + 30
            while min(v.deltas for v in viewers) < _WORDS and time.monotonic() < deadline:
                time.sleep(0.05)
            after = _task_groups_created(count_file)
        finally:
            for viewer in viewers:
                viewer.stop()

    # Positive evidence: the turn completed and every viewer saw every delta live.
    assert result["status"] == "completed", (result.get("status"), result.get("error"))
    delta_counts = [viewer.deltas for viewer in viewers]
    assert min(delta_counts) >= _WORDS, delta_counts
    delivered = sum(delta_counts)
    created = after - before
    per_event = created / delivered
    print(
        json.dumps(
            {
                "label": "task groups per delivered SSE event",
                "delivered_events": delivered,
                "task_groups_created": created,
                "per_delivered_event": round(per_event, 4),
            }
        )
    )
    assert per_event < _MAX_TASK_GROUPS_PER_DELIVERED_EVENT, (
        f"the server created {created} anyio task groups to deliver {delivered} streamed events "
        f"({per_event:.2f} per event; limit {_MAX_TASK_GROUPS_PER_DELIVERED_EVENT})"
    )
