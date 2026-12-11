"""Opt-in smoke test of host-owned Chrome against a real Chrome binary.

Skipped unless ``OMNIGENT_TEST_CHROME_BINARY`` names a Chrome or Chromium
binary. Chrome runs headless on a throwaway profile under the test's temporary
folder, never an everyday Chrome profile::

    OMNIGENT_TEST_CHROME_BINARY="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \\
        uv run --no-sync pytest tests/host/test_chrome_browser_real_chrome.py
"""

from __future__ import annotations

import asyncio
import io
import os
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from omnigent.host.chrome_browser_host import ChromeBrowserHost
from omnigent.runner.chrome_browser import bridge_chrome_browser_to_websocket
from omnigent.runner.chrome_browser_state import read_state
from tests._helpers.chrome_browser import FakeChromeBrowserViewer, decode_viewer_frame
from tests._helpers.polling import poll_until_async

_BINARY_ENV = "OMNIGENT_TEST_CHROME_BINARY"
_PAGE_TITLE = "Chrome browser smoke page"

pytestmark = pytest.mark.skipif(
    not os.environ.get(_BINARY_ENV), reason=f"set {_BINARY_ENV} to a real Chrome binary"
)


class _PageHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = f"<html><head><title>{_PAGE_TITLE}</title></head><body>ok</body></html>"
        encoded = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@pytest.fixture
def page_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
async def real_chrome(tmp_path: Path) -> AsyncIterator[ChromeBrowserHost]:
    chrome_host = ChromeBrowserHost(tmp_path, binary=os.environ[_BINARY_ENV])
    await chrome_host.start()
    try:
        assert await chrome_host.wait_until_launched(timeout=45)
        assert chrome_host.profile_dir.is_relative_to(tmp_path)
        yield chrome_host
    finally:
        await chrome_host.stop()


async def _attach(
    chrome_host: ChromeBrowserHost, session_id: str, *, read_only: bool = False
) -> tuple[FakeChromeBrowserViewer, asyncio.Task[None]]:
    viewer = FakeChromeBrowserViewer()
    bridge = asyncio.create_task(
        bridge_chrome_browser_to_websocket(
            viewer,
            read_only=read_only,
            cdp_url=chrome_host.cdp_url,
            session_id=session_id,
            state_file=chrome_host.state_file,
        )
    )
    await poll_until_async(
        lambda: viewer.of_type("ready") and viewer.of_type("state"), timeout_s=30
    )
    viewer.say(type="resize", width=800, height=600)
    return viewer, bridge


async def test_real_chrome_loads_a_page_and_gives_each_session_its_own_tab(
    real_chrome: ChromeBrowserHost, page_url: str
) -> None:
    first, first_bridge = await _attach(real_chrome, "session-a")
    first.say(type="navigate", url=page_url)
    await poll_until_async(
        lambda: any(state["title"] == _PAGE_TITLE for state in first.of_type("state")),
        timeout_s=30,
    )
    await poll_until_async(lambda: first.frames, timeout_s=30)

    second, second_bridge = await _attach(real_chrome, "session-b")

    tabs = read_state(real_chrome.state_file).tabs
    assert set(tabs) == {"session-a", "session-b"}
    assert not set(tabs["session-a"]) & set(tabs["session-b"])
    second_state = second.of_type("state")[-1]
    assert second_state["tab_id"] in tabs["session-b"]
    assert [tab["id"] for tab in second_state["tabs"]] == tabs["session-b"]
    assert second_state["title"] != _PAGE_TITLE

    for viewer in (first, second):
        viewer.disconnect()
    await asyncio.wait_for(asyncio.gather(first_bridge, second_bridge), timeout=10)


async def test_real_chrome_streams_frames_at_the_viewers_pixel_density(
    real_chrome: ChromeBrowserHost, page_url: str
) -> None:
    driver, driver_bridge = await _attach(real_chrome, "session-a")
    driver.say(type="navigate", url=page_url)
    # A read-only viewer of the same session watches the same tab.
    watcher, watcher_bridge = await _attach(real_chrome, "session-a", read_only=True)
    assert watcher.of_type("state")[-1]["tab_id"] == driver.of_type("state")[-1]["tab_id"]
    frame_headers: dict[int, dict[tuple[int, int], dict[str, int]]] = {}

    def has_frame(viewer: FakeChromeBrowserViewer, size: tuple[int, int]) -> bool:
        seen = frame_headers.setdefault(id(viewer), {})
        while viewer.frames:
            header, jpeg = decode_viewer_frame(viewer.frames.pop(0))
            viewer.say(type="frame_ack", seq=header["seq"])
            seen[Image.open(io.BytesIO(jpeg)).size] = header
        return size in seen

    # Chrome runs at 2x, so frames are 2x until a 1x viewer's cap scales them down; frames
    # seen before each request are dropped, since uncapped ones are already 2x.
    for driver_density, driver_size in ((1, (800, 600)), (2, (1600, 1200))):
        driver.say(type="resize", width=800, height=600, device_scale_factor=driver_density)
        watcher.say(type="resize", width=800, height=600, device_scale_factor=1)
        # A screencast sends frames as the page repaints, and this page is static.
        driver.say(type="reload")
        frame_headers.clear()
        await poll_until_async(
            lambda size=driver_size: has_frame(driver, size) and has_frame(watcher, (800, 600)),
            timeout_s=30,
        )
        # Pointer coordinates stay in CSS pixels.
        for viewer, size in ((driver, driver_size), (watcher, (800, 600))):
            header = frame_headers[id(viewer)][size]
            assert (header["width"], header["height"]) == (800, 600)
    # The driver's 2x never enlarges the watcher's frames.
    assert (1600, 1200) not in frame_headers[id(watcher)]

    for viewer in (driver, watcher):
        viewer.disconnect()
    await asyncio.wait_for(asyncio.gather(driver_bridge, watcher_bridge), timeout=10)
