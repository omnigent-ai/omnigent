"""E2E: a big item streamed to many viewers of a session is JSON-encoded once, not per viewer.

Every open tab, shared viewer or embed of a session holds a
``GET /v1/sessions/{id}/stream``. Native forwarders post whole transcript items
to ``POST /v1/sessions/{id}/events`` (up to several MB each), and each one is
streamed to every viewer. If the server validates and JSON-encodes the event
separately for each viewer, on the event loop, a large item costs the loop
milliseconds per megabyte per viewer, and every other request and socket
message waits behind that work.

The server is real; the database is SQLite. A bootstrap counts the server's
``json.dumps`` calls whose output is at least 1 MB, split by whether they ran on
the event loop thread, and reads that thread's CPU clock. Several viewers watch
one session while the test posts a few large assistant messages to it, and a
probe GETs ``/health`` back to back. Every viewer must receive every item. The
encode count is deterministic, so it needs no timing threshold: an item may be
encoded on the loop once or twice, not once per viewer. Every overlapping
``/health`` call must answer within the limit.

Run:
    uv run --no-sync pytest tests/e2e/test_session_stream_big_item_encoded_once_e2e.py -v -s
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts, so every module that imports ``json`` sees the
# counting ``dumps``. Reports the counts and the loop thread's CPU time to a file.
_BIG_ENCODE_STATS_BOOTSTRAP = """
import json
import os
import threading
import time

import uvicorn.server

_STATS_FILE = os.environ["E2E_ENCODE_STATS_FILE"]
_BIG_BYTES = 1024 * 1024
_loop = []
_stats = {"big_encodes_on_loop": 0, "big_encodes_in_workers": 0}
_dumps = json.dumps


def _counting_dumps(obj, *args, **kwargs):
    out = _dumps(obj, *args, **kwargs)
    if len(out) >= _BIG_BYTES:
        on_loop = bool(_loop) and threading.get_ident() == _loop[0]
        _stats["big_encodes_on_loop" if on_loop else "big_encodes_in_workers"] += 1
    return out


json.dumps = _counting_dumps
_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop.append(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread


def _report():
    while True:
        if _loop:
            # A per-thread CPU clock isn't available on every platform (e.g. macOS).
            getcpuclockid = getattr(time, "pthread_getcpuclockid", None)
            loop_cpu_s = time.clock_gettime(getcpuclockid(_loop[0])) if getcpuclockid else None
            stats = {**_stats, "loop_cpu_s": loop_cpu_s}
            with open(_STATS_FILE + ".tmp", "w") as out:
                out.write(_dumps(stats))
            os.replace(_STATS_FILE + ".tmp", _STATS_FILE)
        time.sleep(0.05)


threading.Thread(target=_report, name="encode-stats", daemon=True).start()

from omnigent.cli import main

main()
"""
_VIEWERS = 8
_ITEMS = 3
_ITEM_BYTES = 3 * 1024 * 1024
# The stream needs each item encoded once; allow one more, e.g. for a response.
_MAX_LOOP_ENCODES_PER_ITEM = 2
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 3
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _session(client: httpx.Client) -> str:
    """Create a session to watch; nothing needs to run in it."""
    config = {
        "spec_version": 1,
        "name": "big-item-viewers",
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": "big-item-viewers",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers=_INTERNAL,
    )
    created.raise_for_status()
    return str(created.json()["session_id"])


class _Viewer:
    """Read one session's SSE stream like an open tab, noting which markers arrive."""

    def __init__(self, base_url: str, session_id: str, markers: list[str]) -> None:
        self.connected = threading.Event()
        self.seen: set[str] = set()
        self._markers = markers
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
                if line.startswith("event:"):
                    self.connected.set()
                self.seen.update(marker for marker in self._markers if marker in line)
                if len(self.seen) == len(self._markers):
                    return

    def wait_for(self, marker: str, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while marker not in self.seen and time.monotonic() < deadline:
            time.sleep(0.02)
        return marker in self.seen


def _stats(stats_file: Path) -> dict[str, Any]:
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
    raise AssertionError(f"the server stopped reporting encode stats to {stats_file}")


def test_a_big_item_streamed_to_many_viewers_is_encoded_once(tmp_path: Path) -> None:
    stats_file = tmp_path / "encode-stats.json"
    markers = [f"big-item-{uuid.uuid4().hex}" for _ in range(_ITEMS)]
    word = "transcript text that a coding agent forwards in one item "
    filler = (word * (_ITEM_BYTES // len(word) + 1))[:_ITEM_BYTES]

    def item(marker: str) -> dict[str, Any]:
        return {
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "response_id": f"e2e:{uuid.uuid4().hex[:12]}",
                "item_data": {
                    "role": "assistant",
                    "agent": "e2e",
                    "content": [{"type": "output_text", "text": f"[{marker}] {filler}"}],
                },
            },
        }

    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_BIG_ENCODE_STATS_BOOTSTRAP,
            server_env={"E2E_ENCODE_STATS_FILE": str(stats_file)},
            server_cwd=_REPO,
            health_timeout=300,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        session_id = _session(client)
        viewers = [_Viewer(stack.base_url, session_id, markers) for _ in range(_VIEWERS)]
        for viewer in viewers:
            assert viewer.connected.wait(60), "SSE viewer never connected"
        with (
            rest_probe(stack.base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            before = _stats(stats_file)
            started = ResponsivenessProbe.mark()
            for marker in markers:
                posted = client.post(
                    f"/v1/sessions/{session_id}/events", json=item(marker), headers=_INTERNAL
                )
                posted.raise_for_status()
                for viewer in viewers:
                    assert viewer.wait_for(marker, 120), "a viewer never received a big item"
            ended = ResponsivenessProbe.mark()
            window = health.window(started, ended, label="GET /health while viewers get big items")
        after = _stats(stats_file)

    on_loop = after["big_encodes_on_loop"] - before["big_encodes_on_loop"]
    in_workers = after["big_encodes_in_workers"] - before["big_encodes_in_workers"]
    loop_cpu_ms = (
        None
        if after["loop_cpu_s"] is None
        else round((after["loop_cpu_s"] - before["loop_cpu_s"]) * 1000, 1)
    )
    print(json.dumps(window.as_dict()))
    print(
        json.dumps(
            {
                "viewers": _VIEWERS,
                "items": _ITEMS,
                "item_bytes": _ITEM_BYTES,
                "big_encodes_on_loop": on_loop,
                "big_encodes_in_workers": in_workers,
                "loop_cpu_ms": loop_cpu_ms,
            }
        )
    )
    # Positive evidence: the items were encoded for the stream, so the counter is live.
    assert on_loop + in_workers >= _ITEMS, (on_loop, in_workers)
    limit = _MAX_LOOP_ENCODES_PER_ITEM * _ITEMS
    assert on_loop <= limit, (
        f"the server JSON-encoded {_ITEMS} big items {on_loop} times on the event loop for "
        f"{_VIEWERS} viewers (limit {limit}: once or twice per item, not once per viewer)"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
