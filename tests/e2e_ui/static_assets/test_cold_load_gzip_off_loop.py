"""E2E: a cold load of the bundled web UI doesn't gzip its assets on the event loop.

The SPA's ``index.html`` modulepreloads a few hundred hashed chunks, so a
browser with an empty cache fetches every one of them on its first visit. The
server gzips static responses for clients that accept it. Compressing each
asset body at level 9 on the event loop, for every request, more than doubles
the loop time a cold load costs compared with serving the same files
uncompressed, and every other request and socket message on the server waits
behind it.

The server is real and serves this checkout's web UI build. A bootstrap notes
which OS thread runs uvicorn's event loop, and the test reads that thread's CPU
time from ``/proc`` around each page load. A browser with a fresh context (no
HTTP cache) loads the app several times, alternating a client that accepts gzip
with one that asks for ``identity``, while a probe GETs ``/health`` back to back.
Each gzip load must still receive gzip-encoded assets and must cost the loop
about what an identity load costs, rather than ~2x.

Run:
    uv run --no-sync pytest \\
        tests/e2e_ui/static_assets/test_cold_load_gzip_off_loop.py -v -s
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Response

from tests._helpers.compat import compat_server_python, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ResponsivenessProbe, rest_probe
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads thread CPU time from /proc"
)

_LOOP_THREAD_FILE_ENV = "E2E_LOOP_THREAD_FILE"
# Records the process and native thread ids of the thread that runs uvicorn's
# event loop, then starts the real CLI unchanged.
_NOTE_LOOP_THREAD_BOOTSTRAP = f"""
import os
import threading

import uvicorn.server

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    with open(os.environ[{_LOOP_THREAD_FILE_ENV!r}], "w") as out:
        out.write(f"{{os.getpid()}} {{threading.get_native_id()}}")
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
# Cold loads per encoding, interleaved gzip, identity, gzip, identity, ...
_ROUNDS = 4
# With per-request level-9 gzip on the loop, a gzip cold load costs the loop
# ~2.2x an identity one. Compressing off the loop (once) brings it to ~1x.
_MAX_GZIP_TO_IDENTITY_LOOP_RATIO = 1.4
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK")


def _thread_cpu_s(pid: int, tid: int) -> float:
    """CPU seconds (user + system) the thread has used so far."""
    stat = Path(f"/proc/{pid}/task/{tid}/stat").read_text()
    # Field 2 (comm) may contain spaces; it is parenthesized, so split after it.
    fields = stat.rsplit(")", 1)[1].split()
    utime, stime = int(fields[11]), int(fields[12])
    return (utime + stime) / _CLOCK_TICKS


@pytest.fixture(scope="module")
def web_ui_server(
    built_spa: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[str, int, int]]:
    """This checkout's server serving the built SPA; yields (url, pid, loop tid)."""
    if compat_server_python() is not None:
        pytest.skip("measures this checkout's static serving, not a pinned server's")
    root = tmp_path_factory.mktemp("cold_load_gzip")
    loop_thread_file = root / "loop-thread.txt"
    with isolated_local_server(
        root,
        bootstrap=_NOTE_LOOP_THREAD_BOOTSTRAP,
        env={
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
            _LOOP_THREAD_FILE_ENV: str(loop_thread_file),
        },
        health_timeout=180.0,
    ) as base_url:
        poll_until(
            lambda: loop_thread_file.exists() and loop_thread_file.read_text().strip(),
            timeout_s=30,
        )
        pid, tid = (int(part) for part in loop_thread_file.read_text().split())
        yield base_url, pid, tid


def _cold_load(
    browser: Browser, base_url: str, pid: int, tid: int, *, encoding: str
) -> dict[str, object]:
    """Load the app once in a fresh context; return loop CPU and asset stats."""
    headers = {"Accept-Encoding": "identity"} if encoding == "identity" else {}
    context = browser.new_context(extra_http_headers=headers)
    assets: list[tuple[int, str | None]] = []

    def on_response(response: Response) -> None:
        if "/assets/" in response.url:
            assets.append((response.status, response.headers.get("content-encoding")))

    try:
        page = context.new_page()
        page.on("response", on_response)
        cpu_before = _thread_cpu_s(pid, tid)
        started = time.monotonic()
        page.goto(f"{base_url}/", wait_until="networkidle", timeout=120_000)
        wall_s = time.monotonic() - started
    finally:
        context.close()
    # Let requests the closed page left in flight finish before reading the CPU.
    time.sleep(0.5)
    loop_s = _thread_cpu_s(pid, tid) - cpu_before
    return {
        "encoding": encoding,
        "loop_ms": round(loop_s * 1000),
        "wall_ms": round(wall_s * 1000),
        "assets": len(assets),
        "failed": sum(1 for status, _ in assets if status >= 400),
        "gzip": sum(1 for _, enc in assets if enc == "gzip"),
    }


def test_cold_load_does_not_gzip_assets_on_the_event_loop(
    browser: Browser, web_ui_server: tuple[str, int, int]
) -> None:
    """Gzip cold loads cost the loop about what identity cold loads do."""
    base_url, pid, tid = web_ui_server
    loads: list[dict[str, object]] = []
    with (
        rest_probe(base_url, "/health") as call,
        ResponsivenessProbe(call, interval_s=0.02) as probe,
    ):
        probe.wait_for_samples(5)
        started = probe.mark()
        for _ in range(_ROUNDS):
            for encoding in ("gzip", "identity"):
                load = _cold_load(browser, base_url, pid, tid, encoding=encoding)
                print(json.dumps({"label": "cold load", **load}), flush=True)
                loads.append(load)
        window = probe.window(started, probe.mark(), label="cold loads")
    print(
        json.dumps(
            {
                "label": "health during cold loads",
                "samples": len(window.latencies),
                "p50_ms": round(window.quantile(0.5) * 1000, 1),
                "p99_ms": round(window.quantile(0.99) * 1000, 1),
                "max_ms": round(window.max_s * 1000, 1),
            }
        ),
        flush=True,
    )

    gzip_loads = [load for load in loads if load["encoding"] == "gzip"]
    identity_loads = [load for load in loads if load["encoding"] == "identity"]
    for load in loads:
        # The page really loaded its bundle: hundreds of chunks, none failing.
        assert int(load["assets"]) >= 50, load
        assert load["failed"] == 0, load
    for load in identity_loads:
        assert load["gzip"] == 0, load
    for load in gzip_loads:
        # Still compressed: most chunks are well above the gzip minimum size.
        assert int(load["gzip"]) >= int(load["assets"]) // 2, load

    gzip_ms = statistics.median(int(load["loop_ms"]) for load in gzip_loads)
    identity_ms = statistics.median(int(load["loop_ms"]) for load in identity_loads)
    ratio = gzip_ms / max(identity_ms, 1)
    print(
        json.dumps(
            {
                "label": "loop ms per cold load",
                "gzip_median": gzip_ms,
                "identity_median": identity_ms,
                "ratio": round(ratio, 2),
            }
        ),
        flush=True,
    )
    assert ratio <= _MAX_GZIP_TO_IDENTITY_LOOP_RATIO, (
        f"a gzip cold load cost the event loop {gzip_ms:.0f} ms, {ratio:.2f}x the "
        f"{identity_ms:.0f} ms an identity cold load costs (limit "
        f"{_MAX_GZIP_TO_IDENTITY_LOOP_RATIO}x): assets are being compressed on the loop"
    )
