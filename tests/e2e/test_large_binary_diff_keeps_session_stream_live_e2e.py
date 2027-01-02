"""E2E: opening a large untracked binary file's diff doesn't freeze its session.

When the Files panel opens a changed file, the web app also fetches its diff with
``GET /v1/sessions/{id}/resources/environments/default/diff/{path}``. An untracked
file is diffed whole: the runner used to read up to 10 MiB of it and decode the
bytes as UTF-8 with replacement characters, so an 8 MiB binary became a ~20 MB JSON
response of U+FFFD text and a ~33 MB tunnel message. Encoding, framing and
compressing that kept the runner's event loop busy for seconds per open, and
everything else the runner was doing, including the session's streamed reply,
waited behind it. A text diff of binary bytes is also useless to show.

The server and runner are real, connected over the real tunnel, and nothing is
slowed or patched. The session workspace is a git repository with an 8 MiB
incompressible untracked file and a small untracked text file. An openai-agents
session on that runner streams a long reply from a scripted model, one word per SSE
event, and a viewer timestamps every text delta as it arrives. While the reply is
streaming, the test opens the binary file's diff four times from that session. A
probe posts ``interrupt`` events to a second, idle session on the same runner back
to back the whole time; the server forwards those to the runner, so they wait
whenever the runner is blocked.

Checked: during the diff opens, the stream's time since its last delta stays under
the limit at p95, and the POST ``/events`` calls answer within it at p95; the reply
keeps streaming through the opens and finishes; the binary diff says the file is
binary instead of carrying its bytes as text; and the text file's diff still carries
its exact content.

Run:

    uv run --no-sync pytest \
        tests/e2e/test_large_binary_diff_keeps_session_stream_live_e2e.py -v -s
"""

from __future__ import annotations

import bisect
import itertools
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ProbeCall, ResponsivenessProbe
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_REPO = Path(__file__).resolve().parents[2]
_BINARY_NAME = "photo.bin"
_BINARY_BYTES = 8 * 1024 * 1024
_TEXT_NAME = "notes.txt"
_TEXT = "".join(f"line {i}\n" for i in range(200))
_OPENS = 4
# A long reply, one word per SSE event, paced so it streams for about 20 s.
_WORDS = 2000
_CHUNK_DELAY_S = 0.01
# The opens start once this many deltas have reached the viewer, so the stream is live.
_DELTAS_BEFORE_OPENS = 20
# The stream is sampled on this clock while the opens run.
_TICK_S = 0.01
_MAX_STALL_S = 0.5
_MIN_EVENT_POSTS = 3
_TURN_TIMEOUT_S = 180.0


def _git_workspace(root: Path) -> None:
    """Make *root* a git repository with one commit, like a real project checkout."""
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "e2e@example.com"],
        ["config", "user.name", "e2e"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / "README.md").write_text("# project\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "initial"], check=True, capture_output=True
    )


def _session(client: httpx.Client, *, runner_id: str, mock_url: str, model: str) -> str:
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
        # The Files API only serves sessions whose agent declares an os_env.
        "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    bind_session_runner(client.patch, "", session_id, runner_id)
    return session_id


@contextmanager
def _events_probe(base_url: str, session_id: str) -> Iterator[ProbeCall]:
    """Yield a call that POSTs an ``interrupt`` event to an idle session and requires 2xx."""
    with httpx.Client(base_url=base_url, trust_env=False, timeout=60.0) as client:

        def call() -> None:
            response = client.post(f"/v1/sessions/{session_id}/events", json={"type": "interrupt"})
            if not response.is_success:
                raise AssertionError(f"HTTP {response.status_code}: {response.text[:200]}")

        yield call


class _Viewer:
    """Read one session's SSE stream like an open chat tab, timestamping each text delta."""

    def __init__(self, base_url: str, session_id: str) -> None:
        self.connected = threading.Event()
        self._arrivals: list[float] = []  # time.monotonic() of each delta, oldest first
        self._lock = threading.Lock()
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
                    with self._lock:
                        self._arrivals.append(time.monotonic())

    def arrivals(self) -> list[float]:
        """Delta arrival times so far, oldest first."""
        with self._lock:
            return list(self._arrivals)

    def stop(self) -> None:
        self._stop.set()


def _wait_for_deltas(viewer: _Viewer, count: int, *, timeout_s: float = 60.0) -> None:
    """Block until the viewer has seen *count* deltas."""
    deadline = time.monotonic() + timeout_s
    while len(viewer.arrivals()) < count:
        assert time.monotonic() < deadline, (
            f"the session stream delivered {len(viewer.arrivals())} deltas in {timeout_s}s"
        )
        time.sleep(0.02)


def _nearest_rank(values: list[float], q: float) -> float:
    """Nearest-rank quantile of a non-empty list."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _stream_metrics(arrivals: list[float], start: float, end: float) -> dict[str, Any]:
    """Stream health over ``[start, end]``: deltas received and time since the last one.

    Staleness is sampled every tick, so a freeze weighs as long as it lasted rather
    than counting once among hundreds of quick deltas.
    """
    ticks: list[float] = []
    now = start
    while now < end:
        index = bisect.bisect_right(arrivals, now) - 1
        if index >= 0:
            ticks.append(now - arrivals[index])
        now += _TICK_S
    lo = bisect.bisect_left(arrivals, start)
    hi = bisect.bisect_right(arrivals, end)
    seq = arrivals[max(lo - 1, 0) : hi + 1]
    gaps = [later - earlier for earlier, later in itertools.pairwise(seq)]
    return {
        "label": "session stream during binary diff opens",
        "deltas": hi - lo,
        "stale_p50_ms": round(_nearest_rank(ticks, 0.5) * 1000, 1) if ticks else None,
        "stale_p95_ms": round(_nearest_rank(ticks, 0.95) * 1000, 1) if ticks else None,
        "max_ms": round(max(ticks) * 1000, 1) if ticks else None,
        "event_gap_max_ms": round(max(gaps) * 1000, 1) if gaps else None,
    }


# Older runners ship the binary's bytes as text on their loop; compat runs pinning one would fail.
@pytest.mark.min_runner_version("0.27.0")
def test_large_binary_diff_keeps_the_session_stream_live(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    data = os.urandom(_BINARY_BYTES)
    mock_url = isolated_mock_llm_server_url
    model = f"mock-binary-diff-{uuid.uuid4().hex[:6]}"
    reply = " ".join(f"word{i}" for i in range(_WORDS))
    # The runner's sockets live under TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="binary-diff-", dir="/tmp")
    try:
        with (
            server_runner(tmp_path / "stack", server_cwd=_REPO) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as client,
        ):
            _git_workspace(stack.workspace)
            (stack.workspace / _BINARY_NAME).write_bytes(data)
            (stack.workspace / _TEXT_NAME).write_text(_TEXT)
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _session(
                client, runner_id=stack.runner_id, mock_url=mock_url, model=model
            )
            idle_id = _session(client, runner_id=stack.runner_id, mock_url=mock_url, model=model)
            diff_base = f"/v1/sessions/{session_id}/resources/environments/default/diff"
            text_diff = client.get(f"{diff_base}/{_TEXT_NAME}")
            configure_mock_llm(
                mock_url,
                [{"text": reply, "stream": True, "chunk_delay": _CHUNK_DELAY_S}],
                key=model,
            )
            viewer = _Viewer(stack.base_url, session_id)
            try:
                assert viewer.connected.wait(30), "SSE viewer never connected"
                with (
                    _events_probe(stack.base_url, idle_id) as post_event,
                    ResponsivenessProbe(post_event, interval_s=0.05, name="events") as events,
                ):
                    events.wait_for_samples(5)
                    response_id = send_user_message_to_session(
                        client, session_id=session_id, content="Go."
                    )
                    _wait_for_deltas(viewer, _DELTAS_BEFORE_OPENS)
                    opens_started = ResponsivenessProbe.mark()
                    diffs: list[httpx.Response] = []
                    open_s: list[float] = []
                    for _ in range(_OPENS):
                        started = time.monotonic()
                        diffs.append(client.get(f"{diff_base}/{_BINARY_NAME}"))
                        open_s.append(time.monotonic() - started)
                    opens_ended = ResponsivenessProbe.mark()
                    window = events.window(
                        opens_started, opens_ended, label="POST /events during binary diff opens"
                    )
                result = poll_session_until_terminal(
                    client,
                    session_id=session_id,
                    response_id=response_id,
                    timeout=_TURN_TIMEOUT_S,
                )
                arrivals = viewer.arrivals()
            finally:
                viewer.stop()
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    stream = _stream_metrics(arrivals, opens_started, opens_ended)
    streamed_after_opens = sum(1 for at in arrivals if at > opens_ended)
    print(json.dumps(window.as_dict()))
    print(json.dumps(stream))
    print(
        json.dumps(
            {
                "label": "8 MiB binary diff opens",
                "opens": _OPENS,
                "open_s": [round(s, 3) for s in open_s],
                "response_bytes": [len(r.content) for r in diffs],
                "stream_deltas_total": len(arrivals),
                "stream_deltas_after_opens": streamed_after_opens,
            }
        )
    )

    # Positive evidence: the route works and text diffs carry the file's exact content.
    assert text_diff.status_code == 200, f"text diff: HTTP {text_diff.status_code}"
    assert text_diff.json()["after"] == _TEXT, "the text file's diff lost its content"
    assert text_diff.json()["before"] is None, "an untracked file has no original content"
    for index, response in enumerate(diffs):
        assert response.status_code == 200, (
            f"diff {index}: HTTP {response.status_code} {response.text[:300]}"
        )
    # The reply was still streaming when the opens ended, and it finished in full.
    assert streamed_after_opens > 0, "the reply finished before the diff opens ended"
    assert result["status"] == "completed", (result.get("status"), result.get("error"))
    assert len(arrivals) >= _WORDS, f"the viewer saw {len(arrivals)} of {_WORDS} deltas"

    # The session's stream must not freeze while its binary file's diff opens.
    assert stream["stale_p95_ms"] / 1000 <= _MAX_STALL_S, (
        f"the session's stream froze: no new delta for {stream['stale_p95_ms']} ms at p95 "
        f"(limit {_MAX_STALL_S * 1000:.0f} ms) during the binary diff opens\n{json.dumps(stream)}"
    )
    # Events posted to the same runner must answer promptly meanwhile.
    assert not window.errors, f"POST /events failed during the diff opens\n{window.describe()}"
    assert len(window.samples) >= _MIN_EVENT_POSTS, (
        f"only {len(window.samples)} POST /events calls overlapped the diff opens\n"
        f"{window.describe()}"
    )
    assert window.quantile(0.95) <= _MAX_STALL_S, (
        f"the runner stalled: POST /events took {window.quantile(0.95) * 1000:.0f} ms at p95 "
        f"(limit {_MAX_STALL_S * 1000:.0f} ms) during the binary diff opens\n{window.describe()}"
    )

    # The diff says the file is binary instead of shipping its bytes as text.
    for index, response in enumerate(diffs):
        payload = response.json()
        assert payload.get("content_state") == "binary", (
            f"diff {index}: expected a binary marker, got keys {sorted(payload)}"
        )
        assert payload["before"] is None and payload["after"] is None, (
            f"diff {index}: a binary diff must not carry the file's content"
        )
