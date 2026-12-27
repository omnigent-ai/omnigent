"""Opt-in smoke test of host-owned Chrome against a real Chrome binary.

Skipped unless ``OMNIGENT_TEST_CHROME_BINARY`` names a Chrome or Chromium
binary. Chrome runs headless on a throwaway profile under the test's temporary
folder, never an everyday Chrome profile::

    OMNIGENT_TEST_CHROME_BINARY="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \\
        uv run --no-sync pytest tests/host/test_chrome_browser_real_chrome.py
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import struct
import threading
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from omnigent.host.chrome_browser_host import ChromeBrowserHost
from omnigent.runner.chrome_browser import (
    attach_to_tab,
    bridge_chrome_browser_to_websocket,
    connect_cdp,
    resolve_browser_websocket_url,
)
from omnigent.runner.chrome_browser_agent import run_host_chrome_browser_action
from omnigent.runner.chrome_browser_state import read_state
from tests._helpers.chrome_browser import FakeChromeBrowserViewer, decode_viewer_frame
from tests._helpers.polling import poll_until_async

_BINARY_ENV = "OMNIGENT_TEST_CHROME_BINARY"
_PAGE_TITLE = "Chrome browser smoke page"
# A name field and a button that greets it in the title, for the agent's tools.
_FORM_PAGE = (
    "<html><head><title>Form</title></head><body>"
    '<input aria-label="Name"><button onclick="document.title = '
    "'Hello ' + document.querySelector('input').value\">Greet</button></body></html>"
)

pytestmark = pytest.mark.skipif(
    not os.environ.get(_BINARY_ENV), reason=f"set {_BINARY_ENV} to a real Chrome binary"
)


# Controls whose guards the agent's tools must keep, as the desktop app's do.
_CONTROLS_PAGE = (
    "<html><head><title>Controls</title></head><body>"
    "<form onsubmit=\"event.preventDefault(); document.title = 'Sent ' + "
    "document.querySelector('#q').value\"><input id=q aria-label=Query></form>"
    "<input id=day type=date aria-label=Day>"
    "<select id=size aria-label=Size><option>Small</option><option>Large</option></select>"
    "<label><input id=agree type=checkbox> Agree</label>"
    "<input id=upload type=file aria-label=Upload>"
    "<button id=feed onclick=\"new WebSocket('ws://192.0.2.1/feed')\">Feed</button>"
    # A cross-site frame is a target of its own, which the agent must let load.
    '<iframe src="http://localhost:{port}/form"></iframe>'
    '<div style="height: 3000px">tall</div></body></html>'
)


# Each button opens a blank pop-up and fills it where its markup doesn't show.
_OPENER_PAGE = (
    "<html><head><title>Opener</title></head><body>"
    "<button id=open onclick=\"fill(window.open(''), 'open')\">Open</button>"
    "<button id=closed onclick=\"fill(window.open(''), 'closed')\">Closed</button>"
    "<button id=sheet onclick=\"fill(window.open(''), 'sheet')\">Sheet</button>"
    "<script>"
    "function fill(popup, how) {"
    "  const secret = '<p style=\"font: 80px sans-serif; color: red\">secret</p>';"
    "  if (how === 'sheet') {"
    "    const sheet = new popup.CSSStyleSheet();"
    "    sheet.replaceSync("
    "      'body::before { content: \"secret\"; font: 80px sans-serif; color: red }');"
    "    popup.document.adoptedStyleSheets = [sheet];"
    "  } else {"
    "    popup.document.body.attachShadow({mode: how}).innerHTML = secret;"
    "  }"
    "}"
    "</script></body></html>"
)
_EMPTY_MARKUP = "<html><head></head><body></body></html>"
# Buttons rendered by components as React keeps them: a fiber on the node and its `return`
# chain. Save's is a development build's (`_debugOwner` on each fiber), through a forwardRef,
# a context provider and a minified name, with its words in a span. Pay's is a production
# build's, whose mangled names mean nothing. Share's is inside an open shadow root.
_ANNOTATE_PAGE = (
    '<html><head><title>Annotate</title></head><body style="margin: 0">'
    '<button id=save data-testid=save-order style="position: absolute; left: 100px; '
    'top: 100px; width: 200px; height: 50px"><span>Save</span></button>'
    '<button id=pay style="position: absolute; left: 100px; top: 200px; width: 200px; '
    'height: 50px">Pay</button>'
    '<div id=widget style="position: absolute; left: 100px; top: 300px; width: 200px; '
    'height: 50px"></div>'
    "<script>"
    "function dev(type, parent) { return { type: type, return: parent, _debugOwner: null }; }"
    "function Toolbar() {} function a() {} function SaveButton() {} function ShareButton() {}"
    "var toolbar = dev(Toolbar, null);"
    "var provider = dev({ $$typeof: 1, _context: {} }, dev(a, toolbar));"
    "var field = dev({ $$typeof: 2, render: SaveButton }, provider);"
    "document.getElementById('save')['__reactFiber$test'] = dev('button', field);"
    "function Xe() {} function Qt() {}"
    "document.getElementById('pay')['__reactFiber$test'] = "
    "{ type: 'button', return: { type: Xe, return: { type: Qt, return: null } } };"
    "var shadow = document.getElementById('widget').attachShadow({ mode: 'open' });"
    "shadow.innerHTML = '<button style=\"width: 100%; height: 100%\">Share</button>';"
    "shadow.querySelector('button')['__reactFiber$test'] = "
    "dev('button', dev(ShareButton, null));"
    "</script></body></html>"
)


class _PageHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = f"<html><head><title>{_PAGE_TITLE}</title></head><body>ok</body></html>"
        if self.path == "/form":
            body = _FORM_PAGE
        elif self.path == "/opener":
            body = _OPENER_PAGE
        elif self.path == "/annotate":
            body = _ANNOTATE_PAGE
        elif self.path == "/controls":
            body = _CONTROLS_PAGE.replace("{port}", str(self.server.server_address[1]))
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


async def test_real_chrome_runs_the_agents_tools_in_the_tab_the_viewer_watches(
    real_chrome: ChromeBrowserHost, page_url: str
) -> None:
    viewer, bridge = await _attach(real_chrome, "session-a")

    async def act(tool_name: str, **args: object) -> dict[str, object]:
        output = await run_host_chrome_browser_action(
            tool_name,
            args,
            session_id="session-a",
            cdp_url=real_chrome.cdp_url,
            state_file=real_chrome.state_file,
            mode="on",
        )
        result = json.loads(output)
        assert result["ok"] is True, result
        return result

    # The user opens the page before the agent's first action: the agent hasn't
    # seen where it came from, so it may read it only once it reloads it.
    viewer.say(type="navigate", url=f"{page_url}form")
    await poll_until_async(
        lambda: any(state["title"] == "Form" for state in viewer.of_type("state")),
        timeout_s=30,
    )
    unseen = json.loads(
        await run_host_chrome_browser_action(
            "browser_snapshot",
            {},
            session_id="session-a",
            cdp_url=real_chrome.cdp_url,
            state_file=real_chrome.state_file,
            mode="on",
        )
    )
    assert unseen["ok"] is False
    assert "hasn't seen where this page was loaded from" in unseen["error"]
    assert (await act("browser_reload"))["data"]["title"] == "Form"
    navigated = await act("browser_navigate", url=f"{page_url}form")
    assert navigated["data"]["title"] == "Form"
    snapshot = (await act("browser_snapshot"))["data"]
    assert isinstance(snapshot, dict)
    tree = str(snapshot["tree"])
    name_ref = int(re.search(r'textbox "Name" \[ref=(\d+)\]', tree).group(1))
    greet_ref = int(re.search(r'button "Greet" \[ref=(\d+)\]', tree).group(1))
    snapshot_id = snapshot["snapshot_id"]
    await act("browser_type", ref=name_ref, snapshot_id=snapshot_id, text="Ada")
    await act("browser_click", ref=greet_ref, snapshot_id=snapshot_id)

    # The viewer shows the agent's work: it acted in the session's tab on screen.
    await poll_until_async(
        lambda: any(state["title"] == "Hello Ada" for state in viewer.of_type("state")),
        timeout_s=30,
    )
    assert read_state(real_chrome.state_file).tabs["session-a"] == [
        viewer.of_type("state")[-1]["tab_id"]
    ]
    shot = await act("browser_screenshot")
    assert str(shot["data_url"]).startswith("data:image/png;base64,")

    viewer.disconnect()
    await asyncio.wait_for(bridge, timeout=10)


async def test_real_chrome_keeps_the_desktop_apps_guards_on_the_agents_tools(
    real_chrome: ChromeBrowserHost, page_url: str
) -> None:
    async def act(tool_name: str, **args: object) -> dict[str, object]:
        output = await run_host_chrome_browser_action(
            tool_name,
            args,
            session_id="session-a",
            cdp_url=real_chrome.cdp_url,
            state_file=real_chrome.state_file,
            mode="on",
        )
        return json.loads(output)

    assert (await act("browser_navigate", url=f"{page_url}form"))["ok"] is True
    controls = await act("browser_navigate", url=f"{page_url}controls")
    assert controls["ok"] is True
    # The load waits for the cross-site frame: it would still be loading had it stayed paused.
    assert "loading" not in controls["data"]

    assert (await act("browser_type", selector="#q", text="news"))["ok"] is True
    assert (await act("browser_press_key", key="Enter"))["ok"] is True
    page = await act("browser_snapshot")
    assert page["data"]["title"] == "Sent news", page

    refused = await act("browser_type", selector="#day", text="12/25/2026")
    assert refused["ok"] is False
    assert "takes a value like YYYY-MM-DD" in refused["error"]
    assert (await act("browser_type", selector="#day", text="2026-12-25"))["ok"] is True
    picker = await act("browser_click", selector="#day")
    assert "picker — use browser_type" in picker["error"]

    assert "native <select>" in (await act("browser_click", selector="#size"))["error"]
    selected = await act("browser_select_option", selector="#size", values=["Large"])
    assert selected == {"ok": True, "data": {"selected": ["Large"]}}
    assert await act("browser_check", selector="#agree") == {"ok": True, "data": {"checked": True}}

    upload = await act("browser_click", selector="#upload")
    assert upload == {
        "ok": False,
        "error": "the click opened a file picker, which was cancelled: uploading files "
        "isn't supported",
    }
    assert (await act("browser_hover", selector="#q"))["ok"] is True
    scrolled = await act("browser_scroll", direction="down")
    assert scrolled["ok"] is True
    assert scrolled["data"]["scroll_y"] > 0

    await _assert_screenshots_are_css_sized(real_chrome, act)
    back = await act("browser_go_back")
    assert back["ok"] is True, back
    assert back["data"]["title"] == "Form"

    # A WebSocket to a private address during an action cancels the page.
    assert str((await act("browser_go_forward"))["data"]["url"]).endswith("/controls")
    cancelled = await act("browser_click", selector="#feed")
    assert cancelled["ok"] is False
    assert "opened a WebSocket the agent may not" in cancelled["error"]
    await poll_until_async(lambda: _tab_url(real_chrome) == "about:blank", timeout_s=10)


async def test_real_chrome_shows_the_agent_no_blank_page_another_page_filled(
    real_chrome: ChromeBrowserHost, page_url: str
) -> None:
    viewer, bridge = await _attach(real_chrome, "session-a")

    async def act(tool_name: str, **args: object) -> dict[str, object]:
        output = await run_host_chrome_browser_action(
            tool_name,
            args,
            session_id="session-a",
            cdp_url=real_chrome.cdp_url,
            state_file=real_chrome.state_file,
            mode="on",
        )
        return json.loads(output)

    def show(tab_id: str) -> Awaitable[object]:
        viewer.say(type="select_tab", id=tab_id)
        return poll_until_async(
            lambda: viewer.of_type("state") and viewer.of_type("state")[-1]["tab_id"] == tab_id,
            timeout_s=10,
        )

    assert (await act("browser_navigate", url=f"{page_url}opener"))["ok"] is True
    opener_id = _tab_id(real_chrome)
    known = {opener_id}
    popup_id = ""
    for how in ("open", "closed", "sheet"):
        await show(opener_id)
        clicked = await act("browser_click", selector=f"#{how}")
        assert clicked["ok"] is True, clicked
        await poll_until_async(lambda: _new_blank_tab(real_chrome, known), timeout_s=10)
        popup_id = str(_new_blank_tab(real_chrome, known))
        known.add(popup_id)
        # The markup a check would read is empty, though the pop-up shows the secret.
        assert await _evaluate_in(real_chrome, popup_id, "document.documentElement.outerHTML") == (
            _EMPTY_MARKUP
        )
        await show(popup_id)

        for tool_name in ("browser_screenshot", "browser_snapshot"):
            refused = await act(tool_name)
            assert refused["ok"] is False, (how, refused)
            assert "another page may have written into" in str(refused["error"])
            assert "data_url" not in refused
        # Left as the opener made it, for the user.
        shown = "document.body.getBoundingClientRect().height > 0"
        assert await _evaluate_in(real_chrome, popup_id, shown) is True

    # A page can blank and fill a tab no page opened, through a window it opened: the
    # agent gets a blank page of the runner's own instead, which the page can't reach.
    fill_opener = (
        "new Promise(done => { opener.location.href = 'about:blank'; setTimeout(() => {"
        " opener.document.body.attachShadow({mode: 'closed'}).innerHTML ="
        " '<p style=\"font: 80px sans-serif\">secret</p>'; done(true); }, 500); })"
    )
    assert await _evaluate_in(real_chrome, popup_id, fill_opener) is True
    assert (
        await _evaluate_in(
            real_chrome, opener_id, "document.body.getBoundingClientRect().height > 0"
        )
        is True
    )
    await show(opener_id)
    shot = await act("browser_screenshot")
    assert shot["ok"] is True, shot
    png = base64.b64decode(str(shot["data_url"]).split(",", 1)[1])
    # One colour throughout (the theme's blank page): nothing the page wrote is drawn.
    darkest, lightest = Image.open(io.BytesIO(png)).convert("L").getextrema()
    assert darkest == lightest
    reach = (
        "(() => { try { return String(opener.document.body); } catch (e) { return e.name; } })()"
    )
    assert await _evaluate_in(real_chrome, popup_id, reach) == "SecurityError"

    viewer.disconnect()
    await asyncio.wait_for(bridge, timeout=10)


async def test_real_chrome_answers_annotate_from_an_isolated_world_and_the_pages_components(
    real_chrome: ChromeBrowserHost, page_url: str
) -> None:
    viewer, bridge = await _attach(real_chrome, "session-a")
    assert viewer.of_type("ready")[0]["design_ops"] == ["hit_test", "react"]
    viewer.say(type="navigate", url=f"{page_url}annotate")
    await poll_until_async(
        lambda: any(state["title"] == "Annotate" for state in viewer.of_type("state")),
        timeout_s=30,
    )

    def answer(request_id: str) -> object:
        for message in viewer.of_type("design_result"):
            if message["id"] == request_id:
                assert "error" not in message, message
                return json.loads(message["result"])
        return None

    # Over the button's word: the button is what's meant, not the span holding the word.
    viewer.say(type="design", id="d1", op="hit_test", x=150, y=125)
    await poll_until_async(lambda: answer("d1") is not None, timeout_s=10)
    hit = answer("d1")
    assert isinstance(hit, dict)
    assert hit["element"]["tag"] == "button"
    assert hit["element"]["testId"] == "save-order"
    assert hit["rect"] == {"x": 100, "y": 100, "width": 200, "height": 50}
    assert re.fullmatch(r"\d+-e\d+", hit["key"])
    # Nothing that means anything outside it.
    viewer.say(type="design", id="d2", op="hit_test", x=700, y=500)
    await poll_until_async(
        lambda: any(message["id"] == "d2" for message in viewer.of_type("design_result")),
        timeout_s=10,
    )
    assert answer("d2") is None

    tab_id = viewer.of_type("state")[-1]["tab_id"]
    # Hovering added nothing to the page's own world, and its keys stay out of the page's reach.
    probe = "typeof window.__omnigentComponentProbe + ' ' + typeof window.omnigentElementKeys"
    assert await _evaluate_in(real_chrome, tab_id, probe) == "undefined undefined"

    viewer.say(type="design", id="d3", op="react", key=hit["key"])
    await poll_until_async(lambda: answer("d3") is not None, timeout_s=10)
    # Names only, the nearest first: through the forwardRef, past the provider and the
    # minified name.
    assert answer("d3") == {"components": ["SaveButton", "Toolbar"]}
    assert await _evaluate_in(real_chrome, tab_id, probe) == "boolean undefined"

    async def components_at(x: int, y: int, request: str) -> object:
        viewer.say(type="design", id=f"{request}-hit", op="hit_test", x=x, y=y)
        await poll_until_async(lambda: answer(f"{request}-hit") is not None, timeout_s=10)
        hit = answer(f"{request}-hit")
        assert isinstance(hit, dict)
        viewer.say(type="design", id=request, op="react", key=hit["key"])
        await poll_until_async(
            lambda: any(message["id"] == request for message in viewer.of_type("design_result")),
            timeout_s=10,
        )
        return answer(request)

    # A production build's mangled names aren't components the agent could look for.
    assert await components_at(150, 225, "d4") is None
    # Inside an open shadow root, the element picked, not the host it's retargeted to.
    assert await components_at(150, 325, "d5") == {"components": ["ShareButton"]}

    viewer.disconnect()
    await asyncio.wait_for(bridge, timeout=10)


async def _evaluate_in(chrome_host: ChromeBrowserHost, tab_id: str, expression: str) -> object:
    """What *expression* gives in a tab's page, run outside the runner."""
    cdp = await connect_cdp(await resolve_browser_websocket_url(chrome_host.cdp_url))
    try:
        session_id = await attach_to_tab(cdp, tab_id)
        result = await cdp.command(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            session_id=session_id,
        )
    finally:
        await cdp.close()
    return result.get("result", {}).get("value")


def _new_blank_tab(chrome_host: ChromeBrowserHost, known: set[str]) -> str | None:
    """A blank tab not among *known*: a pop-up just opened."""
    with urllib.request.urlopen(f"{chrome_host.cdp_url}/json/list") as response:
        targets = json.load(response)
    return next(
        (
            str(t["id"])
            for t in targets
            if t.get("type") == "page" and t.get("url") == "about:blank" and t["id"] not in known
        ),
        None,
    )


async def _assert_screenshots_are_css_sized(
    chrome_host: ChromeBrowserHost, act: Callable[..., Awaitable[dict[str, object]]]
) -> None:
    """A Chrome started at 2x still gives the agent a CSS-pixel-sized screenshot."""
    cdp = await connect_cdp(await resolve_browser_websocket_url(chrome_host.cdp_url))
    try:
        session_id = await attach_to_tab(cdp, _tab_id(chrome_host))
        # As a viewer does: keep the scale Chrome was started with (2x on the host).
        metrics = {"width": 640, "height": 480, "deviceScaleFactor": 0, "mobile": False}
        await cdp.command("Emulation.setDeviceMetricsOverride", metrics, session_id=session_id)
        shot = await act("browser_screenshot")
    finally:
        await cdp.close()
    png = base64.b64decode(str(shot["data_url"]).split(",", 1)[1])
    width, height = struct.unpack(">II", png[16:24])
    # The page's CSS size (less the scrollbar), not twice it.
    assert height == 480
    assert 600 <= width <= 640


def _tab_id(chrome_host: ChromeBrowserHost) -> str:
    return read_state(chrome_host.state_file).tabs["session-a"][0]


def _tab_url(chrome_host: ChromeBrowserHost) -> str:
    """The URL of session-a's first tab, from Chrome's target list."""
    with urllib.request.urlopen(f"{chrome_host.cdp_url}/json/list") as response:
        targets = json.load(response)
    tab_id = _tab_id(chrome_host)
    return next(str(t.get("url")) for t in targets if t.get("id") == tab_id)
