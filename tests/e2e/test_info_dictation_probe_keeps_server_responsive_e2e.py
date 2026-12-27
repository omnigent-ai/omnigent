"""E2E: a slow module lookup in ``GET /v1/info`` doesn't freeze the server.

``/v1/info`` reports whether server dictation can serve. The Sherpa probe looks up the
optional speech extra's module (``importlib.util.find_spec("sherpa_onnx")``) and,
when it is installed, stats the model files, on every call: models may appear
later without a restart. ``find_spec`` walks the import path on the filesystem,
so when a disk or network mount is slow, a probe run on the event loop holds
every other request and socket message until the lookup returns.

The server is real. A bootstrap puts a path entry first on ``sys.path`` whose
finder, while the test's delay file exists, takes a second to answer a lookup
of ``sherpa_onnx`` (and only that name) and records whether it ran on the event
loop. The test calls ``/v1/info`` three times while a probe GETs ``/health``
back to back. Every ``/info`` must succeed, the slow lookup must run for each,
and every ``/health`` call overlapping them must answer within the limit.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_info_dictation_probe_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import httpx
import pytest

from tests._helpers.loop_responsiveness import (
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.server_runner import server_runner

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. The finder answers only while the delay file
# exists, and only for the speech extra's module; every other lookup passes on.
_SLOW_EXTRA_LOOKUP_BOOTSTRAP = """
import os
import sys
import threading
import time

import uvicorn.server

_DELAY_FILE = os.environ["E2E_SLOW_LOOKUP_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_SLOW_LOOKUP_HITS_FILE"]
_ENTRY = "<e2e-slow-import-path>"
_loop_threads = set()


class _SlowFinder:
    def find_spec(self, fullname, target=None):
        if fullname != "sherpa_onnx":
            return None
        try:
            with open(_DELAY_FILE) as delay:
                seconds = float(delay.read())
        except FileNotFoundError:
            return None
        where = "loop" if threading.get_ident() in _loop_threads else "worker"
        with open(_HITS_FILE, "a") as hits:
            hits.write(f"{time.time()} {where}\\n")
        time.sleep(seconds)
        return None

    def invalidate_caches(self):
        pass


def _slow_hook(path):
    if path == _ENTRY:
        return _SlowFinder()
    raise ImportError


sys.path_hooks.insert(0, _slow_hook)
sys.path.insert(0, _ENTRY)

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_LOOKUP_DELAY_S = 1.0
# A healthy call answers in milliseconds; a lookup on the loop holds every call
# for the whole second.
_MAX_PROBE_LATENCY_S = 0.2
_MIN_PROBE_CALLS = 5
_INFO_CALLS = 3


@pytest.mark.min_server_version("0.26.0")
def test_info_with_a_slow_extra_lookup_keeps_other_requests_fast(tmp_path: Path) -> None:
    delay = tmp_path / "slow-lookup-delay-seconds"
    hits = tmp_path / "slow-lookup-hits"
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_SLOW_EXTRA_LOOKUP_BOOTSTRAP,
            server_env={
                "OMNIGENT_DICTATION_ENGINE": "sherpa",
                "E2E_SLOW_LOOKUP_DELAY_FILE": str(delay),
                "E2E_SLOW_LOOKUP_HITS_FILE": str(hits),
            },
            server_cwd=_REPO,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60.0) as client,
        rest_probe(stack.base_url, "/health") as health_call,
        ResponsivenessProbe(health_call, name="health") as health,
    ):
        client.get("/v1/info").raise_for_status()  # warm the route
        health.wait_for_samples(5)
        staged = delay.with_name(delay.name + ".tmp")
        staged.write_text(str(_LOOKUP_DELAY_S))
        os.replace(staged, delay)
        try:
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            responses = [client.get("/v1/info") for _ in range(_INFO_CALLS)]
            ended, ended_wall = ResponsivenessProbe.mark(), time.time()
        finally:
            delay.unlink(missing_ok=True)
        window = health.window(started, ended, label="GET /health during GET /v1/info")

    rows = [line.split() for line in hits.read_text().splitlines()] if hits.exists() else []
    lookups = [where for at, where in rows if started_wall <= float(at) <= ended_wall]
    print(
        json.dumps(
            {"lookups": lookups, "took_s": round(ended_wall - started_wall, 3)} | window.as_dict()
        )
    )
    # Positive evidence: every /info answered with its dictation capability, and
    # the slow lookup ran for each, so a pass can't be vacuous.
    for response in responses:
        assert response.status_code == 200, response.text[:300]
        assert isinstance(response.json()["dictation_available"], bool)
    assert len(lookups) == _INFO_CALLS, f"expected {_INFO_CALLS} slow lookups; saw {lookups}"
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    on_loop = lookups.count("loop")
    assert on_loop == 0, (
        f"the speech extra's module lookup ran on the event loop {on_loop} of {_INFO_CALLS} "
        f"times (expected none)\n{window.describe()}"
    )
