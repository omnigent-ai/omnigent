"""E2E: reading a large binary file from a session's workspace doesn't freeze that session.

The Files panel opens a file with ``GET /v1/sessions/{id}/resources/environments/
default/filesystem/{path}``. For a binary file the runner answers with one JSON
envelope holding the bytes base64-encoded (up to 10 MiB), sent as a single tunnel
message. Runners offer permessage-deflate when they dial the tunnel, so the runner
used to deflate that message inside ``send`` on its own event loop: about 95 ms per
MB of base64, roughly a second for one 8 MiB read. Everything else that runner was
doing, including the session's streamed reply, waited behind it.

The server and runner are real, connected over the real tunnel with the runner's
default compression offer, and nothing is slowed or patched. An openai-agents
session on that runner streams a long reply from a scripted model, one word per SSE
event. A viewer reads the same session's SSE stream and timestamps every text delta
as it arrives. While the reply is still streaming, the test reads an 8 MiB
incompressible file four times from that session, and a probe lists the session's
workspace back to back. The listing is answered by the same runner, so it waits
whenever the runner is blocked.

Checked: every read returns the file's exact bytes; the reply keeps streaming through
the reads; and during the reads, neither the stream nor the listing goes quiet for
longer than the limit. The stream gap is sampled on a clock, so a freeze counts for
as long as it lasts, not once per delta.

Run:

    uv run --no-sync pytest \
        tests/e2e/test_large_binary_reads_keep_session_stream_live_e2e.py -v -s
"""

from __future__ import annotations

import base64
import bisect
import itertools
import json
import math
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ResponsivenessProbe, rest_probe
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_REPO = Path(__file__).resolve().parents[2]
_FILE_NAME = "photo.bin"
_FILE_BYTES = 8 * 1024 * 1024
_READS = 4
# A long reply, one word per SSE event, paced so it streams for about 20 s.
_WORDS = 2000
_CHUNK_DELAY_S = 0.01
# The reads start once this many deltas have reached the viewer, so the stream is live.
_DELTAS_BEFORE_READS = 20
# The stream is sampled on this clock while the reads run.
_TICK_S = 0.01
_MAX_STALL_S = 0.5
_MIN_STREAM_DELTAS_DURING_READS = 50
_MIN_LISTING_CALLS = 3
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


def _staleness_ticks(arrivals: list[float], start: float, end: float) -> list[float]:
    """Seconds since the last delta, sampled every tick over ``[start, end)``.

    One stall is one long gap between two deltas, but every tick inside the gap
    reports it. So the quantiles weigh a freeze by how long the stream sat frozen,
    rather than counting it as a single sample among hundreds of quick deltas.
    """
    ticks: list[float] = []
    now = start
    while now < end:
        index = bisect.bisect_right(arrivals, now) - 1
        if index >= 0:
            ticks.append(now - arrivals[index])
        now += _TICK_S
    return ticks


def _stream_metrics(arrivals: list[float], start: float, end: float) -> dict[str, Any]:
    """Stream health over ``[start, end]``: deltas received, staleness and event gaps."""
    lo = bisect.bisect_left(arrivals, start)
    hi = bisect.bisect_right(arrivals, end)
    during = arrivals[lo:hi]
    # Event-to-event gaps, including the gap from the last delta before the window.
    seq = arrivals[max(lo - 1, 0) : hi + 1]
    event_gaps = [later - earlier for earlier, later in itertools.pairwise(seq)]
    ticks = _staleness_ticks(arrivals, start, end)
    return {
        "label": "session stream during 8 MiB reads",
        "deltas": len(during),
        "stale_p50_ms": round(_nearest_rank(ticks, 0.5) * 1000, 1) if ticks else None,
        "stale_p95_ms": round(_nearest_rank(ticks, 0.95) * 1000, 1) if ticks else None,
        "max_ms": round(max(ticks) * 1000, 1) if ticks else None,
        "event_gap_p95_ms": round(_nearest_rank(event_gaps, 0.95) * 1000, 1)
        if event_gaps
        else None,
        "event_gap_max_ms": round(max(event_gaps) * 1000, 1) if event_gaps else None,
    }


def test_large_binary_reads_keep_the_session_stream_live(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    data = os.urandom(_FILE_BYTES)
    mock_url = isolated_mock_llm_server_url
    model = f"mock-large-binary-{uuid.uuid4().hex[:6]}"
    reply = " ".join(f"word{i}" for i in range(_WORDS))
    # The runner's sockets live under TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="large-binary-", dir="/tmp")
    try:
        with (
            server_runner(tmp_path / "stack", server_cwd=_REPO) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as client,
        ):
            (stack.workspace / _FILE_NAME).write_bytes(data)
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _streaming_session(
                client, runner_id=stack.runner_id, mock_url=mock_url, model=model
            )
            configure_mock_llm(
                mock_url,
                [{"text": reply, "stream": True, "chunk_delay": _CHUNK_DELAY_S}],
                key=model,
            )
            viewer = _Viewer(stack.base_url, session_id)
            try:
                assert viewer.connected.wait(30), "SSE viewer never connected"
                file_url = (
                    f"/v1/sessions/{session_id}/resources/environments/default/filesystem/"
                    f"{_FILE_NAME}"
                )
                listing_url = (
                    f"/v1/sessions/{session_id}/resources/environments/default/filesystem/"
                )
                with (
                    rest_probe(stack.base_url, listing_url, params={"limit": "1"}) as list_call,
                    ResponsivenessProbe(list_call, interval_s=0.05, name="listing") as listing,
                ):
                    listing.wait_for_samples(5)
                    response_id = send_user_message_to_session(
                        client, session_id=session_id, content="Go."
                    )
                    _wait_for_deltas(viewer, _DELTAS_BEFORE_READS)
                    reads_started = ResponsivenessProbe.mark()
                    responses: list[httpx.Response] = []
                    read_s: list[float] = []
                    for _ in range(_READS):
                        read_started = time.monotonic()
                        responses.append(client.get(file_url, timeout=300.0))
                        read_s.append(time.monotonic() - read_started)
                    reads_ended = ResponsivenessProbe.mark()
                    window = listing.window(
                        reads_started, reads_ended, label="workspace listing during 8 MiB reads"
                    )
                result = poll_session_until_terminal(
                    client,
                    session_id=session_id,
                    response_id=response_id,
                    timeout=_TURN_TIMEOUT_S,
                )
                arrivals = viewer.arrivals()
                stream = _stream_metrics(arrivals, reads_started, reads_ended)
                streamed_after_reads = sum(1 for at in arrivals if at > reads_ended)
                total_deltas = len(arrivals)
            finally:
                viewer.stop()
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    # Positive evidence: every read returned the file's exact bytes.
    for index, response in enumerate(responses):
        assert response.status_code == 200, (
            f"read {index}: HTTP {response.status_code} {response.text[:300]}"
        )
        payload = response.json()
        assert payload["encoding"] == "base64", f"read {index}: encoding {payload['encoding']}"
        assert payload["bytes"] == _FILE_BYTES and not payload["truncated"], (
            f"read {index}: short or truncated read: {payload['bytes']} bytes"
        )
        assert base64.b64decode(payload["content"]) == data, (
            f"read {index}: the bytes read back differ from the file"
        )

    mib = _FILE_BYTES / (1024 * 1024)
    listing_metrics = window.as_dict()
    print(json.dumps(listing_metrics))
    print(json.dumps(stream))
    print(
        json.dumps(
            {
                "label": "8 MiB binary reads",
                "reads": _READS,
                "read_s": [round(s, 3) for s in read_s],
                "read_mib_per_s": round(mib * _READS / sum(read_s), 2),
                "stream_deltas_total": total_deltas,
                "stream_deltas_after_reads": streamed_after_reads,
            }
        )
    )

    # Positive evidence: the reply was still streaming when the reads ended, and it
    # finished with every word delivered.
    assert streamed_after_reads > 0, "the reply finished before the reads ended"
    assert result["status"] == "completed", (result.get("status"), result.get("error"))
    assert total_deltas >= _WORDS, f"the viewer saw {total_deltas} of {_WORDS} deltas"

    # The session's stream must not freeze during the reads, and must still be
    # sending deltas when the last read ends (checked in the positive block above).
    assert stream["stale_p95_ms"] / 1000 <= _MAX_STALL_S, (
        f"the session's stream froze: no new delta for {stream['stale_p95_ms']} ms at p95 "
        f"(limit {_MAX_STALL_S * 1000:.0f} ms) during the 8 MiB reads\n{json.dumps(stream)}"
    )
    assert stream["deltas"] >= _MIN_STREAM_DELTAS_DURING_READS, (
        f"only {stream['deltas']} deltas arrived during the reads; "
        f"expected at least {_MIN_STREAM_DELTAS_DURING_READS}"
    )

    # The same runner's workspace listing must answer promptly during the reads.
    assert not window.errors, f"listing calls failed during the reads\n{window.describe()}"
    assert window.max_s <= _MAX_STALL_S, (
        f"the session's runner stalled for {window.max_s:.2f}s on a listing during the 8 MiB "
        f"reads (limit {_MAX_STALL_S:.2f}s)\n{window.describe()}"
    )
    assert window.samples and len(window.samples) >= _MIN_LISTING_CALLS, (
        f"only {len(window.samples)} listing calls overlapped the reads; "
        f"expected at least {_MIN_LISTING_CALLS}\n{window.describe()}"
    )
