"""Tests for the runner's Chrome browser bridge."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from filelock import FileLock
from PIL import Image
from websockets.asyncio.server import ServerConnection, serve

from omnigent.runner import chrome_browser, chrome_browser_state
from omnigent.runner.chrome_browser import (
    WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED,
    WS_CLOSE_CHROME_BROWSER_PAGE_GONE,
    WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
    CdpConnection,
    ChromeBrowserError,
    ChromeBrowserSession,
    TabOwnership,
    bridge_chrome_browser_to_websocket,
    browser_websocket_url,
    clamp_device_scale_factor,
    clamp_viewport,
    configured_cdp_url,
    connect_cdp,
    encode_frame,
    key_event_params,
    mouse_event_params,
    navigable_url,
    resolve_browser_websocket_url,
    screencast_jpeg_quality,
    validate_cdp_url,
)
from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup, ProfileStateReader
from omnigent.runner.chrome_browser_state import (
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
    read_state,
    update_state,
    write_state,
)
from tests._helpers.chrome_browser import FakeChromeBrowserViewer as _FakeViewer
from tests._helpers.chrome_browser import decode_viewer_frame
from tests._helpers.polling import poll_until_async
from tests._helpers.proxy_env import clear_proxy_env

_PAGE = {"targetId": "page-1", "type": "page", "title": "Home", "url": "https://example.com/"}
_SECOND_PAGE = {
    "targetId": "page-2",
    "type": "page",
    "title": "Docs",
    "url": "https://example.org/",
}
_HISTORY = {
    "currentIndex": 1,
    "entries": [
        {"id": 7, "url": "https://example.com/start", "title": "Start"},
        {"id": 8, "url": "https://example.com/", "title": "Home"},
    ],
}


_DISCONNECT = "\0disconnect"


class _FakeChrome:
    """A DevTools transport that answers commands and lets a test emit events."""

    def __init__(
        self, targets: list[dict[str, Any]] | None = None, *, created_id: str = "created-1"
    ) -> None:
        self.targets = [_PAGE] if targets is None else targets
        self.created_id = created_id
        self.commands: list[dict[str, Any]] = []
        self.refused: set[str] = set()
        # Tabs that answer Target.attachToTarget the way a policy-blocked page does.
        self.refused_targets: set[str] = set()
        # Commands that never get a reply, like a navigation to a slow page.
        self.unanswered: set[str] = set()
        # Commands Chrome carries out but whose reply never arrives.
        self.lost_replies: set[str] = set()
        # Tabs Target.closeTarget closed; attaching to one fails as it does in Chrome.
        self.closed: set[str] = set()
        # Events Chrome sends just before replying to a command, by method.
        self.events_before_reply: dict[str, list[dict[str, Any]]] = {}
        # Commands whose replies wait for release_held().
        self.held: set[str] = set()
        self._held_replies: list[tuple[dict[str, Any], dict[str, Any]]] = []
        # Commands Chrome carried out, whether or not their reply has arrived.
        self.accepted_commands: list[dict[str, Any]] = []
        # What Chrome holds per session: the emulated page size and the running screencast.
        self.page_sizes: dict[str, tuple[int, int] | None] = {}
        self.screencasts: dict[str, dict[str, Any] | None] = {}
        # The page size each session's running screencast started at; it keeps that size.
        self.screencast_page_sizes: dict[str, tuple[int, int] | None] = {}
        self.session_targets: dict[str, str] = {}
        self.detached: set[str] = set()
        self._attached = 0
        self.history: dict[str, Any] = _HISTORY
        # Answers Runtime.evaluate with its params' result, like a page running the expression.
        self.evaluate: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self._worlds = 0
        self._outbox: asyncio.Queue[str] = asyncio.Queue()

    def _result(self, method: str) -> dict[str, Any]:
        if method == "Page.createIsolatedWorld":
            self._worlds += 1
            return {"executionContextId": 100 + self._worlds}
        if method == "Target.getTargets":
            return {"targetInfos": self.targets}
        if method == "Target.createTarget":
            return {"targetId": self.created_id}
        if method == "Target.attachToTarget":
            self._attached += 1
            return {"sessionId": f"session-{self._attached}"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main-frame"}}}
        if method == "Page.getNavigationHistory":
            return self.history
        return {}

    async def send(self, message: str) -> None:
        command = json.loads(message)
        self.commands.append(command)
        if command["method"] in self.unanswered:
            return
        if command["method"] in self.lost_replies:
            self._accept(command, self._result(command["method"]))
            return
        reply: dict[str, Any] = {"id": command["id"]}
        if command["method"] in self.refused:
            reply["error"] = {"message": "Not attached to an active page"}
        elif (
            command["method"] == "Target.attachToTarget"
            and command["params"]["targetId"] in self.refused_targets
        ):
            reply["error"] = {"message": "Not allowed"}
        elif (
            command["method"] == "Target.attachToTarget"
            and command["params"]["targetId"] in self.closed
        ):
            reply["error"] = {"message": "No target with given id found"}
        else:
            if command["method"] == "Target.closeTarget":
                self.closed.add(command["params"]["targetId"])
            answer = (
                self.evaluate(command["params"])
                if command["method"] == "Runtime.evaluate" and self.evaluate is not None
                else self._result(command["method"])
            )
            # An evaluation Chrome refuses, as in a context that's gone, answers with its error.
            if "error" in answer:
                reply["error"] = answer["error"]
            else:
                reply["result"] = answer
        # Chrome acts on a command when it gets it; only its reply may be late.
        if "result" in reply:
            self._accept(command, reply["result"])
        for event in self.events_before_reply.pop(command["method"], []):
            self._outbox.put_nowait(json.dumps(event))
        if command["method"] in self.held:
            self._held_replies.append((command, reply))
            return
        self._outbox.put_nowait(json.dumps(reply))

    def _accept(self, command: dict[str, Any], result: dict[str, Any]) -> None:
        self.accepted_commands.append(command)
        method = command["method"]
        params = command.get("params", {})
        session_id = command.get("sessionId", "")
        if method == "Target.attachToTarget":
            self.session_targets[result["sessionId"]] = params["targetId"]
        elif method == "Target.detachFromTarget":
            self.detached.add(params["sessionId"])
        elif method == "Emulation.setDeviceMetricsOverride":
            self.page_sizes[session_id] = (params["width"], params["height"])
        elif method == "Page.startScreencast":
            self.screencasts[session_id] = params
            self.screencast_page_sizes[session_id] = self.page_sizes.get(session_id)
        elif method == "Page.stopScreencast":
            self.screencasts[session_id] = None

    def accepted(self, method: str) -> list[dict[str, Any]]:
        return [c.get("params", {}) for c in self.accepted_commands if c["method"] == method]

    def navigate(self, session_id: str = "session-1") -> None:
        """A main-frame navigation; its new renderer has lost the emulated page size."""
        self.page_sizes[session_id] = None
        self.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}}, session_id=session_id)

    def shown_session(self, target_id: str) -> str:
        """The live session showing *target_id*, the one attached last."""
        return [
            session
            for session, target in self.session_targets.items()
            if target == target_id and session not in self.detached
        ][-1]

    @property
    def held_reply_count(self) -> int:
        return len(self._held_replies)

    def release_held(self, method: str | None = None) -> None:
        """Send the held replies, or only *method*'s, and stop holding them."""
        self.held = set() if method is None else self.held - {method}
        kept = []
        for command, reply in self._held_replies:
            if method is None or command["method"] == method:
                self._outbox.put_nowait(json.dumps(reply))
            else:
                kept.append((command, reply))
        self._held_replies = kept

    async def recv(self) -> str:
        message = await self._outbox.get()
        if message == _DISCONNECT:
            raise ConnectionError("Chrome went away")
        return message

    async def close(self) -> None:
        return None

    def emit(
        self,
        method: str,
        params: dict[str, Any],
        *,
        in_page: bool = True,
        session_id: str = "session-1",
    ) -> None:
        event: dict[str, Any] = {"method": method, "params": params}
        if in_page:
            event["sessionId"] = session_id
        self._outbox.put_nowait(json.dumps(event))

    def disconnect(self) -> None:
        self._outbox.put_nowait(_DISCONNECT)

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [c.get("params", {}) for c in self.commands if c["method"] == method]


@pytest.fixture(autouse=True)
def _no_tab_shown_before(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each test's sessions start with no tab shown on an earlier connection.
    monkeypatch.setattr(chrome_browser, "_last_shown_tabs", {})


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


class _RetryClock:
    """Stands in for the runner's wait before a retry; the test decides when it has passed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._waiting: list[asyncio.Future[None]] = []
        monkeypatch.setattr(chrome_browser, "_wait_before_retry", self._wait)

    async def _wait(self, _attempt: int) -> None:
        waiting = asyncio.get_running_loop().create_future()
        self._waiting.append(waiting)
        await waiting

    async def advance(self) -> None:
        """Let every waiting retry run, and settle."""
        # A retry the runner just started registers its wait on a later loop turn.
        await poll_until_async(lambda: bool(self._waiting), timeout_s=2)
        waiting, self._waiting = self._waiting, []
        for future in waiting:
            if not future.done():
                future.set_result(None)
        await _settle()


async def _start(
    chrome: _FakeChrome,
    *,
    read_only: bool = False,
    ownership: TabOwnership | None = None,
    profile_setup: ChromeBrowserProfileSetup | None = None,
    state_file: Path | None = None,
    viewer: _FakeViewer | None = None,
    grant_loopback: bool = False,
) -> tuple[_FakeViewer, asyncio.Task[None]]:
    viewer = viewer or _FakeViewer()
    cdp = CdpConnection(chrome)
    session = ChromeBrowserSession(
        viewer,
        cdp,
        read_only=read_only,
        ownership=ownership,
        profile_setup=profile_setup,
        profile_state=ProfileStateReader(state_file),
        grant_loopback=grant_loopback,
    )

    async def run_then_close() -> None:
        try:
            await session.run()
        finally:
            await cdp.close()

    task = asyncio.create_task(run_then_close())
    await _settle()
    return viewer, task


async def _finish(viewer: _FakeViewer, task: asyncio.Task[None]) -> None:
    viewer.disconnect()
    await asyncio.wait_for(task, timeout=2)


def _screencast_frame(jpeg: bytes = b"jpeg") -> dict[str, Any]:
    return {
        "data": base64.b64encode(jpeg).decode(),
        "sessionId": 3,
        "metadata": {"deviceWidth": 1280, "deviceHeight": 800},
    }


def test_configured_cdp_url_ignores_blank_values() -> None:
    assert configured_cdp_url({}) is None
    assert configured_cdp_url({"OMNIGENT_CHROME_BROWSER_CDP_URL": "  "}) is None
    assert (
        configured_cdp_url({"OMNIGENT_CHROME_BROWSER_CDP_URL": " http://127.0.0.1:9222 "})
        == "http://127.0.0.1:9222"
    )


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:9222", "http://localhost:9222/", "ws://[::1]:9222/devtools/browser/abc"],
)
def test_validate_cdp_url_accepts_loopback(url: str) -> None:
    assert validate_cdp_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.10:9222",
        "http://browser.example.com:9222",
        "https://127.0.0.1:9222",
        "http://user:secret@127.0.0.1:9222",
        "file:///tmp/socket",
    ],
)
def test_validate_cdp_url_rejects_everything_else(url: str) -> None:
    with pytest.raises(ChromeBrowserError) as rejected:
        validate_cdp_url(url)
    assert rejected.value.close_code == WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED


def test_browser_websocket_url_keeps_the_configured_address() -> None:
    assert (
        browser_websocket_url(
            "http://127.0.0.1:40123", "ws://127.0.0.1:9222/devtools/browser/abc-123"
        )
        == "ws://127.0.0.1:40123/devtools/browser/abc-123"
    )


async def test_resolve_browser_websocket_url_asks_chrome() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://127.0.0.1:40123/json/version"
        return httpx.Response(
            200, json={"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resolved = await resolve_browser_websocket_url(
            "http://127.0.0.1:40123", http_client=client
        )

    assert resolved == "ws://127.0.0.1:40123/devtools/browser/abc"


async def test_resolve_browser_websocket_url_reports_an_unreachable_chrome() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        with pytest.raises(ChromeBrowserError) as unreachable:
            await resolve_browser_websocket_url("http://127.0.0.1:40123", http_client=client)

    assert unreachable.value.close_code == WS_CLOSE_CHROME_BROWSER_UNREACHABLE


async def test_connect_cdp_ignores_the_proxy_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The DevTools socket is dialed directly even when a proxy is configured."""
    clear_proxy_env(monkeypatch)
    # Port 9: nothing listens, so a proxied dial fails.
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")

    async def handle(websocket: ServerConnection) -> None:
        async for raw in websocket:
            await websocket.send(json.dumps({"id": json.loads(raw)["id"], "result": {}}))

    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cdp = await connect_cdp(f"ws://127.0.0.1:{port}/devtools/browser/test")
        try:
            assert await cdp.command("Browser.getVersion") == {}
        finally:
            await cdp.close()


def test_encode_frame_round_trips() -> None:
    header, jpeg = decode_viewer_frame(encode_frame(5, 1280, 800, b"\xff\xd8image"))
    assert header == {"seq": 5, "width": 1280, "height": 800}
    assert jpeg == b"\xff\xd8image"


def test_mouse_event_params_translates_each_event() -> None:
    assert mouse_event_params(
        {"event": "down", "x": 10, "y": 20.5, "button": "left", "buttons": 1, "click_count": 2}
    ) == {
        "type": "mousePressed",
        "x": 10.0,
        "y": 20.5,
        "button": "left",
        "buttons": 1,
        "modifiers": 0,
        "clickCount": 2,
    }
    wheel = mouse_event_params({"event": "wheel", "x": 1, "y": 2, "delta_y": 120, "modifiers": 8})
    assert wheel is not None
    assert (wheel["type"], wheel["deltaX"], wheel["deltaY"], wheel["modifiers"]) == (
        "mouseWheel",
        0.0,
        120.0,
        8,
    )


@pytest.mark.parametrize(
    "message",
    [
        {"event": "drag", "x": 1, "y": 2},
        {"event": "move", "x": "1", "y": 2},
        {"event": "move", "x": float("nan"), "y": 2},
        {"event": "move", "x": 1e9, "y": 2},
        {"event": "down", "x": 1, "y": 2, "button": "fourth"},
    ],
)
def test_mouse_event_params_rejects_malformed_messages(message: dict[str, Any]) -> None:
    assert mouse_event_params(message) is None


def test_key_event_params_only_inserts_text_on_a_press_that_carries_it() -> None:
    typed = key_event_params(
        {"event": "down", "key": "a", "code": "KeyA", "text": "a", "key_code": 65}
    )
    assert typed == {
        "type": "keyDown",
        "key": "a",
        "code": "KeyA",
        "windowsVirtualKeyCode": 65,
        "modifiers": 0,
        "text": "a",
    }
    arrow = key_event_params({"event": "down", "key": "ArrowDown", "code": "ArrowDown"})
    assert arrow is not None and arrow["type"] == "rawKeyDown" and "text" not in arrow
    released = key_event_params({"event": "up", "key": "a", "text": "a"})
    assert released is not None and released["type"] == "keyUp" and "text" not in released
    assert key_event_params({"event": "press", "key": "a"}) is None


def test_clamp_viewport_bounds_the_size() -> None:
    assert clamp_viewport(1280.4, 800) == (1280, 800)
    assert clamp_viewport(10, 99999) == (200, 2160)
    assert clamp_viewport("wide", 800) is None


@pytest.mark.parametrize(
    ("value", "viewport", "expected"),
    [
        (2, (1000, 700), 2.0),
        (1.25, (1000, 700), 1.25),
        (3, (1000, 700), 2.0),
        (0.5, (1000, 700), 1.0),
        # Viewers that send no density, or a malformed one, get uncapped frames.
        (None, (1000, 700), None),
        ("2", (1000, 700), None),
        (-2, (1000, 700), None),
        # A pane this large would exceed a 4K screen's pixels at 2x.
        (2, (2560, 1440), 1.5),
        (2, (3840, 2160), 1.0),
        # Rounded down, so the frame stays within the budget.
        (2, (2500, 1500), 1.48),
    ],
)
def test_clamp_device_scale_factor_bounds_the_frame_pixels(
    value: object, viewport: tuple[int, int], expected: float | None
) -> None:
    assert clamp_device_scale_factor(value, viewport) == expected


def test_denser_frames_are_compressed_harder() -> None:
    assert [screencast_jpeg_quality(scale) for scale in (0.5, 1, 1.5, 2, 3)] == [
        70,
        70,
        60,
        50,
        50,
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://example.com/a?b=1", "https://example.com/a?b=1"),
        ("http://localhost:5173/", "http://localhost:5173/"),
        ("file:///etc/hosts", None),
        ("javascript:alert(1)", None),
        ("chrome://settings", None),
        ("example.com", None),
        (42, None),
    ],
)
def test_navigable_url_allows_only_web_addresses(value: object, expected: str | None) -> None:
    assert navigable_url(value) == expected


async def test_session_attaches_to_the_first_page_and_reports_its_state() -> None:
    chrome = _FakeChrome(
        targets=[{"targetId": "tools", "type": "page", "url": "devtools://devtools/x"}, _PAGE]
    )
    viewer, task = await _start(chrome)

    assert viewer.of_type("ready") == [
        {
            "type": "ready",
            "read_only": False,
            "tab_controls": True,
            "tab_requests": True,
            "design_ops": ["hit_test", "react"],
            "opened_requests": {},
            "failed_requests": [],
        }
    ]
    assert chrome.sent("Target.attachToTarget") == [{"targetId": "page-1", "flatten": True}]
    assert chrome.sent("Page.startScreencast")[0]["format"] == "jpeg"
    state = viewer.of_type("state")[-1]
    assert (state["url"], state["title"]) == ("https://example.com/", "Home")
    assert (state["can_go_back"], state["can_go_forward"]) == (True, False)
    assert state["tabs"] == [{"id": "page-1", "title": "Home", "url": "https://example.com/"}]
    await _finish(viewer, task)


async def test_session_opens_a_blank_page_when_chrome_has_none() -> None:
    chrome = _FakeChrome(targets=[])
    viewer, task = await _start(chrome)

    assert chrome.sent("Target.createTarget") == [{"url": "about:blank"}]
    assert chrome.sent("Target.attachToTarget") == [{"targetId": "created-1", "flatten": True}]
    await _finish(viewer, task)


_EXTENSION_NEW_TAB = {
    "targetId": "new-tab",
    "type": "page",
    "title": "New Tab",
    "url": "chrome://newtab/",
}


def _attached_targets(chrome: _FakeChrome) -> list[str]:
    return [call["targetId"] for call in chrome.sent("Target.attachToTarget")]


async def test_a_tab_chrome_refuses_is_skipped_and_left_out_of_the_picker() -> None:
    chrome = _FakeChrome(targets=[_EXTENSION_NEW_TAB, _PAGE])
    chrome.refused_targets = {"new-tab"}
    viewer, task = await _start(chrome)

    assert _attached_targets(chrome) == ["new-tab", "page-1"]
    state = viewer.of_type("state")[-1]
    assert state["tab_id"] == "page-1"
    assert [tab["id"] for tab in state["tabs"]] == ["page-1"]
    await _finish(viewer, task)


async def test_only_refused_tabs_open_a_blank_page() -> None:
    chrome = _FakeChrome(targets=[_EXTENSION_NEW_TAB])
    chrome.refused_targets = {"new-tab"}
    viewer, task = await _start(chrome)
    await poll_until_async(lambda: viewer.of_type("state"), timeout_s=2)

    assert chrome.sent("Target.createTarget") == [{"url": "about:blank"}]
    assert _attached_targets(chrome) == ["new-tab", "created-1"]
    assert viewer.of_type("state")[-1]["tab_id"] == "created-1"
    await _finish(viewer, task)


async def test_a_browser_that_refuses_every_tab_never_says_ready() -> None:
    chrome = _FakeChrome(targets=[_EXTENSION_NEW_TAB])
    chrome.refused_targets = {"new-tab", "created-1"}
    viewer, task = await _start(chrome)

    with pytest.raises(ChromeBrowserError) as refused:
        await asyncio.wait_for(task, timeout=2)

    assert refused.value.close_code == WS_CLOSE_CHROME_BROWSER_UNREACHABLE
    # The pane resets its redial backoff on ready, so a failing attach must not send it.
    assert viewer.of_type("ready") == []


async def test_a_refused_tab_returns_once_it_shows_another_page() -> None:
    chrome = _FakeChrome(targets=[_EXTENSION_NEW_TAB, _PAGE])
    chrome.refused_targets = {"new-tab"}
    viewer, task = await _start(chrome)

    # Still on the refused page: it stays hidden.
    chrome.emit("Target.targetInfoChanged", {"targetInfo": _EXTENSION_NEW_TAB}, in_page=False)
    await _settle()
    assert [tab["id"] for tab in viewer.of_type("state")[-1]["tabs"]] == ["page-1"]

    navigated = {**_EXTENSION_NEW_TAB, "title": "Docs", "url": "https://example.org/"}
    chrome.emit("Target.targetInfoChanged", {"targetInfo": navigated}, in_page=False)
    await _settle()
    assert [tab["id"] for tab in viewer.of_type("state")[-1]["tabs"]] == ["page-1", "new-tab"]

    chrome.refused_targets = set()
    viewer.say(type="select_tab", id="new-tab")
    await _settle()
    assert _attached_targets(chrome) == ["new-tab", "page-1", "new-tab"]
    assert viewer.of_type("state")[-1]["tab_id"] == "new-tab"
    await _finish(viewer, task)


async def test_state_says_whether_a_page_opened_the_shown_tab() -> None:
    # A page's window.open("") pop-up stays at about:blank, whatever it writes into it.
    pop_up = {"targetId": "pop-up", "type": "page", "url": "about:blank", "openerId": "page-1"}
    chrome = _FakeChrome(targets=[_PAGE, pop_up])
    viewer, task = await _start(chrome)
    assert viewer.of_type("state")[-1]["opened_by_page"] is False

    viewer.say(type="select_tab", id="pop-up")
    await poll_until_async(lambda: viewer.of_type("state")[-1]["tab_id"] == "pop-up", timeout_s=5)

    assert viewer.of_type("state")[-1]["opened_by_page"] is True
    await _finish(viewer, task)


async def test_selecting_a_tab_chrome_refuses_keeps_the_current_one() -> None:
    other = {"targetId": "page-2", "type": "page", "title": "Docs", "url": "https://example.org/"}
    chrome = _FakeChrome(targets=[_PAGE, other])
    viewer, task = await _start(chrome)

    chrome.refused_targets = {"page-2"}
    viewer.say(type="select_tab", id="page-2")
    await _settle()

    assert not task.done()
    assert chrome.sent("Target.detachFromTarget") == []
    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": "Chrome doesn't allow showing that tab.",
            "failed_tab_action": "select_tab",
            "tab_id": "page-2",
        }
    ]
    state = viewer.of_type("state")[-1]
    assert state["tab_id"] == "page-1"
    assert [tab["id"] for tab in state["tabs"]] == ["page-1"]
    await _finish(viewer, task)


async def test_a_tab_that_fails_to_set_up_leaves_the_current_one_streaming() -> None:
    other = {"targetId": "page-2", "type": "page", "title": "Docs", "url": "https://example.org/"}
    chrome = _FakeChrome(targets=[_PAGE, other])
    viewer, task = await _start(chrome)

    chrome.refused = {"Page.startScreencast"}
    viewer.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=2)
    chrome.emit("Page.screencastFrame", _screencast_frame(), session_id="session-1")
    await poll_until_async(lambda: viewer.frames, timeout_s=2)

    assert not task.done()
    # Only the new tab's session is let go; the current one keeps streaming.
    assert chrome.sent("Target.detachFromTarget") == [{"sessionId": "session-2"}]
    assert chrome.sent("Target.activateTarget")[-1] == {"targetId": "page-1"}
    assert viewer.of_type("state")[-1]["tab_id"] == "page-1"
    await _finish(viewer, task)


async def test_another_attach_failure_is_not_treated_as_a_refusal() -> None:
    other = {"targetId": "page-2", "type": "page", "title": "Docs", "url": "https://example.org/"}
    chrome = _FakeChrome(targets=[_PAGE, other])
    viewer, task = await _start(chrome)

    # E.g. the tab closed between listing and attaching.
    chrome.refused = {"Target.attachToTarget"}
    viewer.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=2)

    assert not task.done()
    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": "The browser didn't accept that. Try again.",
            "failed_tab_action": "select_tab",
            "tab_id": "page-2",
        }
    ]
    assert [tab["id"] for tab in viewer.of_type("state")[-1]["tabs"]] == ["page-1", "page-2"]
    await _finish(viewer, task)


async def test_resizing_restarts_the_screencast_at_the_new_size() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    assert len(chrome.sent("Page.startScreencast")) == 1

    viewer.say(type="resize", width=900, height=600)
    await _settle()
    # The same size again changes nothing.
    viewer.say(type="resize", width=900, height=600)
    await _settle()

    methods = [command["method"] for command in chrome.commands]
    resize_at = methods.index("Emulation.setDeviceMetricsOverride")
    assert methods[resize_at:] == [
        "Emulation.setDeviceMetricsOverride",
        "Page.stopScreencast",
        "Page.startScreencast",
    ]
    await _finish(viewer, task)


async def test_a_viewer_caps_frames_at_its_pixel_density() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    viewer.say(type="resize", width=900, height=600, device_scale_factor=2)
    await _settle()
    # Only the density changes, which also needs the screencast restarted.
    viewer.say(type="resize", width=900, height=600, device_scale_factor=1)
    await _settle()

    screencasts = chrome.sent("Page.startScreencast")[1:]
    assert [
        (screencast["maxWidth"], screencast["maxHeight"], screencast["quality"])
        for screencast in screencasts
    ] == [(1800, 1200, 50), (900, 600, 70)]
    # Chrome keeps its own scale, so viewers of one page don't flip its devicePixelRatio.
    assert {
        override["deviceScaleFactor"]
        for override in chrome.sent("Emulation.setDeviceMetricsOverride")
    } == {0}
    await _finish(viewer, task)


async def test_jpeg_quality_follows_the_density_chrome_actually_sends() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    assert chrome.sent("Page.startScreencast")[-1]["quality"] == 50

    # A Chrome not launched at 2x sends one pixel per CSS pixel whatever the cap.
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
    await _settle()
    # A frame of the corrected screencast keeps it.
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
    await _settle()
    # A resize at the same density starts at the density measured, not the one asked for.
    viewer.say(type="resize", width=1000, height=700, device_scale_factor=2)
    await _settle()

    assert [screencast["quality"] for screencast in chrome.sent("Page.startScreencast")] == [
        70,
        50,
        70,
        70,
    ]
    await _finish(viewer, task)


async def test_returning_to_the_applied_size_after_a_refused_resize_keeps_it() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    chrome.refused = {"Emulation.setDeviceMetricsOverride"}
    viewer.say(type="resize", width=900, height=600, device_scale_factor=2)
    await _settle()
    chrome.refused = set()

    # Back to the size Chrome already has: nothing to apply, and it stays the size.
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()

    assert chrome.accepted("Emulation.setDeviceMetricsOverride")[-1]["width"] == 1280
    screencast = chrome.accepted("Page.startScreencast")[-1]
    assert (screencast["maxWidth"], screencast["maxHeight"]) == (2560, 1600)
    await _finish(viewer, task)


async def test_the_old_tabs_late_screencast_start_doesnt_stop_measuring_the_new_tab() -> None:
    other = {"targetId": "page-2", "type": "page", "title": "Docs", "url": "https://example.org/"}
    chrome = _FakeChrome(targets=[_PAGE, other])
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()

    # A 1x frame restarts the old tab's screencast; the viewer switches tabs meanwhile.
    chrome.held = {"Page.startScreencast"}
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
    await _settle()
    viewer.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: chrome.held_reply_count == 1, timeout_s=2)
    await _settle()
    # The new tab's setup waits for the old tab's restart to finish instead of racing it.
    assert chrome.held_reply_count == 1
    assert _attached_targets(chrome)[-1] == "page-2"
    chrome.release_held()
    await _settle()
    assert viewer.of_type("state")[-1]["tab_id"] == "page-2"
    starts_before = len(chrome.sent("Page.startScreencast"))

    # The new tab's frames are still measured, so a 2x frame corrects the quality.
    chrome.emit(
        "Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)), session_id="session-2"
    )
    await _settle()

    new_starts = chrome.sent("Page.startScreencast")[starts_before:]
    assert [screencast["quality"] for screencast in new_starts] == [50]
    running = chrome.screencasts["session-2"]
    assert running is not None and running["quality"] == 50
    await _finish(viewer, task)


@pytest.mark.parametrize("recovery", ["retry", "same resize"])
async def test_a_page_size_refused_after_a_navigation_is_applied_again(
    recovery: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _RetryClock(monkeypatch)
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    # The new renderer has lost the page size, and Chrome refuses it again for now.
    chrome.refused = {"Emulation.setDeviceMetricsOverride"}
    chrome.navigate()
    await _settle()
    assert chrome.page_sizes["session-1"] is None
    chrome.refused = set()
    if recovery == "same resize":
        viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
        await _settle()
    else:
        await clock.advance()

    assert chrome.page_sizes["session-1"] == (1280, 800)
    await _finish(viewer, task)


async def test_a_screencast_started_across_a_navigation_restarts_at_the_page_size() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    # A resize restarts the screencast; a navigation lands between its stop and its start,
    # so the start reaches a new renderer that may not have the page size yet.
    chrome.held = {"Page.stopScreencast"}
    viewer.say(type="resize", width=900, height=600, device_scale_factor=2)
    await _settle()
    chrome.page_sizes["session-1"] = None
    chrome.release_held()
    chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()

    assert chrome.page_sizes["session-1"] == (900, 600)
    # The screencast running now started once the new renderer had the size.
    assert chrome.screencast_page_sizes["session-1"] == (900, 600)
    await _finish(viewer, task)


async def test_a_resize_during_a_held_page_size_restarts_at_the_new_size() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800)
    await _settle()

    # A navigation re-applies the page size; Chrome's reply is held up.
    chrome.held = {"Emulation.setDeviceMetricsOverride"}
    chrome.navigate()
    await _settle()
    # Meanwhile the viewer resizes; only the page size differs, as it sends no density.
    viewer.say(type="resize", width=900, height=600)
    await _settle()
    chrome.release_held()
    await _settle()

    assert chrome.page_sizes["session-1"] == (900, 600)
    # The screencast keeps the page size it started at, so it started after the resize.
    assert chrome.screencast_page_sizes["session-1"] == (900, 600)
    await _finish(viewer, task)


@pytest.mark.parametrize("failure", ["refused start", "stop reply lost"])
async def test_returning_to_the_old_settings_after_a_failed_restart_restarts_the_stream(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.05)
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    if failure == "refused start":
        # The stop succeeds but Chrome refuses the start.
        chrome.refused = {"Page.startScreencast"}
    else:
        # Chrome stops the screencast, but its reply never arrives.
        chrome.lost_replies = {"Page.stopScreencast"}
    viewer.say(type="resize", width=900, height=600, device_scale_factor=2)
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=2)
    # Either way nothing is streaming.
    assert chrome.screencasts["session-1"] is None
    chrome.refused = set()
    chrome.lost_replies = set()
    # Back to the settings the stopped screencast had.
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    assert chrome.screencasts["session-1"] is not None
    assert chrome.screencasts["session-1"]["maxWidth"] == 2560
    await _finish(viewer, task)


async def test_the_stream_gives_up_after_its_retries_and_tells_the_viewer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = _RetryClock(monkeypatch)
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    chrome.refused = {"Page.startScreencast"}
    with caplog.at_level(logging.WARNING, logger=chrome_browser.__name__):
        # A 1x frame restarts the screencast, and Chrome keeps refusing to start it.
        chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
        await _settle()
        for _retry in range(chrome_browser._RECONCILE_RETRIES):
            await clock.advance()
    assert any("Reload" in notice["message"] for notice in viewer.of_type("notice"))

    assert "giving up" in caplog.text
    # The first attempt, then each retry.
    refused_starts = len(chrome.sent("Page.startScreencast")) - len(
        chrome.accepted("Page.startScreencast")
    )
    assert refused_starts == 1 + chrome_browser._RECONCILE_RETRIES
    await _finish(viewer, task)


async def test_frames_queued_behind_a_busy_event_pump_dont_set_the_quality() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()

    # Events back up while the event pump waits on Chrome.
    chrome.held = {"Page.getNavigationHistory"}
    chrome.emit("Target.targetInfoChanged", {"targetInfo": _PAGE}, in_page=False)
    await _settle()
    # A resize restarts the screencast; its start marker queues behind the backlog.
    viewer.say(type="resize", width=1100, height=700, device_scale_factor=2)
    await _settle()
    # Another restarts it again, and an old 1x frame arrives just before Chrome replies.
    chrome.events_before_reply["Page.startScreencast"] = [
        {
            "method": "Page.screencastFrame",
            "params": _screencast_frame(_jpeg(1280, 800)),
            "sessionId": "session-1",
        }
    ]
    viewer.say(type="resize", width=1000, height=700, device_scale_factor=2)
    await _settle()
    starts_after_resize = len(chrome.sent("Page.startScreencast"))
    chrome.release_held()
    await _settle()

    # The old frame sits between the two start markers, so neither lets it be measured.
    new_starts = chrome.sent("Page.startScreencast")[starts_after_resize - 1 :]
    assert [(screencast["maxWidth"], screencast["quality"]) for screencast in new_starts] == [
        (2000, 50)
    ]
    running = chrome.screencasts["session-1"]
    assert running is not None and (running["maxWidth"], running["quality"]) == (2000, 50)
    await _finish(viewer, task)


@pytest.mark.parametrize("failure", ["refused", "reply lost"])
async def test_a_quality_restart_that_fails_is_retried(
    failure: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.05)
    clock = _RetryClock(monkeypatch)
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    # A 1x frame restarts the screencast; the stop succeeds but the start fails: Chrome
    # refuses it, or starts the screencast and its reply never arrives.
    if failure == "refused":
        chrome.refused = {"Page.startScreencast"}
    else:
        chrome.lost_replies = {"Page.startScreencast"}
    with caplog.at_level(logging.WARNING, logger=chrome_browser.__name__):
        chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
        await poll_until_async(lambda: "retrying" in caplog.text, timeout_s=2)
        # The first retry fails the same way, and the retries carry on.
        await clock.advance()
        await poll_until_async(lambda: "retry 1 failed" in caplog.text, timeout_s=2)
        chrome.refused = set()
        chrome.lost_replies = set()
        # Only the background retry recovers it; the viewer doesn't resize.
        await clock.advance()
    screencast = chrome.screencasts["session-1"]
    assert screencast is not None and screencast["quality"] == 70
    # The stream runs again.
    frames_before = len(viewer.frames)
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
    await _settle()
    assert len(viewer.frames) == frames_before + 1
    # And the runner knows what is running: its frames are measured again, so a 2x frame
    # corrects the quality.
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()
    screencast = chrome.screencasts["session-1"]
    assert screencast is not None and screencast["quality"] == 50
    await _finish(viewer, task)


async def test_a_navigation_restarts_the_screencast_exactly_once() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    for navigation in range(2):
        commands_before = len(chrome.commands)
        chrome.navigate()
        await _settle()
        methods = [command["method"] for command in chrome.commands[commands_before:]]
        assert [
            method
            for method in methods
            if method
            in {
                "Emulation.setDeviceMetricsOverride",
                "Page.stopScreencast",
                "Page.startScreencast",
            }
        ] == [
            "Emulation.setDeviceMetricsOverride",
            "Page.stopScreencast",
            "Page.startScreencast",
        ], f"navigation {navigation + 1}"
    assert chrome.screencast_page_sizes["session-1"] == (1280, 800)
    await _finish(viewer, task)


async def test_retries_alone_recover_a_navigation_chrome_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _RetryClock(monkeypatch)
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    # The new renderer refuses both its page size and, later, the screencast's start.
    chrome.refused = {"Emulation.setDeviceMetricsOverride"}
    chrome.navigate()
    await _settle()
    chrome.refused = {"Page.startScreencast"}
    await clock.advance()
    chrome.refused = set()
    await clock.advance()

    # No viewer message was needed: Chrome has the size and a screencast started at it.
    assert chrome.page_sizes["session-1"] == (1280, 800)
    screencast = chrome.screencasts["session-1"]
    assert screencast is not None and screencast["maxWidth"] == 2560
    assert chrome.screencast_page_sizes["session-1"] == (1280, 800)
    await _finish(viewer, task)


async def test_a_tab_switch_chrome_refused_recovers_on_the_next_switch() -> None:
    other = {"targetId": "page-2", "type": "page", "title": "Docs", "url": "https://example.org/"}
    chrome = _FakeChrome(targets=[_PAGE, other])
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=900, height=600, device_scale_factor=2)
    await _settle()

    # Chrome refuses the new tab's page size, so the switch fails and page-1 stays shown.
    chrome.refused = {"Emulation.setDeviceMetricsOverride"}
    viewer.say(type="select_tab", id="page-2")
    await _settle()
    assert viewer.of_type("state")[-1]["tab_id"] == "page-1"
    screencast = chrome.screencasts["session-1"]
    assert screencast is not None and screencast["maxWidth"] == 1800

    chrome.refused = set()
    viewer.say(type="select_tab", id="page-2")
    await _settle()

    assert viewer.of_type("state")[-1]["tab_id"] == "page-2"
    session = chrome.shown_session("page-2")
    assert chrome.page_sizes[session] == (900, 600)
    screencast = chrome.screencasts[session]
    assert screencast is not None and screencast["maxWidth"] == 1800
    assert chrome.screencast_page_sizes[session] == (900, 600)
    await _finish(viewer, task)


async def test_a_restart_finishing_late_doesnt_hide_a_newer_refused_resize() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()

    # A 1x frame restarts the screencast for its quality; the reply to its start is held up.
    chrome.held = {"Page.startScreencast"}
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
    await _settle()
    # Meanwhile the viewer resizes, and Chrome refuses the new page size.
    chrome.refused = {"Emulation.setDeviceMetricsOverride"}
    viewer.say(type="resize", width=900, height=600, device_scale_factor=1)
    await _settle()
    # The older start finishes, then the resize's page size is refused.
    chrome.release_held()
    await _settle()
    chrome.refused = set()
    assert chrome.accepted("Page.startScreencast")[-1]["maxWidth"] == 2560

    chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()

    assert chrome.accepted("Emulation.setDeviceMetricsOverride")[-1]["width"] == 900
    screencast = chrome.accepted("Page.startScreencast")[-1]
    assert (screencast["maxWidth"], screencast["maxHeight"]) == (900, 600)
    # Chrome has the new size, and the running screencast started at it.
    assert chrome.page_sizes["session-1"] == (900, 600)
    assert chrome.screencast_page_sizes["session-1"] == (900, 600)
    await _finish(viewer, task)


async def test_a_frame_arriving_while_the_screencast_stops_doesnt_set_the_quality() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()
    starts_before = len(chrome.sent("Page.startScreencast"))

    # The viewer moves to a 1x screen; a 2x frame arrives while the old screencast stops.
    chrome.held = {"Page.stopScreencast"}
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=1)
    await _settle()
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()
    chrome.release_held()
    await _settle()
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
    await _settle()

    # One replacement screencast, at 1x quality from the start, and no correction after.
    assert [
        (screencast["maxWidth"], screencast["quality"])
        for screencast in chrome.sent("Page.startScreencast")[starts_before:]
    ] == [(1280, 70)]
    await _finish(viewer, task)


async def test_overlapping_restarts_run_one_after_the_other() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    restarts_from = len(chrome.commands)

    # A 1x frame restarts the screencast for its quality; its stop is held up.
    chrome.held = {"Page.stopScreencast"}
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(1280, 800)))
    await _settle()
    # The viewer's resize restarts it too, while the first restart is still waiting.
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=1)
    await _settle()
    chrome.release_held()
    await _settle()

    restarts = [
        command
        for command in chrome.commands[restarts_from:]
        if command["method"] in {"Page.stopScreencast", "Page.startScreencast"}
    ]
    # Whole stop/start pairs, never interleaved; restarts may be merged into fewer pairs.
    methods = [command["method"] for command in restarts]
    assert methods and len(methods) % 2 == 0
    assert set(methods[0::2]) == {"Page.stopScreencast"}
    assert set(methods[1::2]) == {"Page.startScreencast"}
    last = restarts[-1]["params"]
    assert (last["maxWidth"], last["maxHeight"], last["quality"]) == (1280, 800, 70)
    await _finish(viewer, task)


async def test_a_screencast_refused_mid_navigation_starts_once_the_page_arrives() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    # Chrome refuses commands while a navigation replaces the page.
    chrome.refused = {"Page.startScreencast"}
    viewer.say(type="resize", width=900, height=600, device_scale_factor=2)
    await _settle()
    chrome.refused = set()
    chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()

    methods = [command["method"] for command in chrome.commands]
    assert methods[-4:] == [
        "Emulation.setDeviceMetricsOverride",
        "Page.stopScreencast",
        "Page.startScreencast",
        "Page.getNavigationHistory",
    ]
    assert chrome.accepted("Page.startScreencast")[-1]["maxWidth"] == 1800
    frames_before = len(viewer.frames)
    chrome.emit("Page.screencastFrame", _screencast_frame())
    await _settle()
    assert len(viewer.frames) == frames_before + 1
    await _finish(viewer, task)


@pytest.mark.parametrize("recovery", ["same resize", "navigation"])
async def test_a_refused_resize_keeps_its_frame_settings_until_they_apply(recovery: str) -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()

    chrome.refused = {"Emulation.setDeviceMetricsOverride"}
    viewer.say(type="resize", width=900, height=600, device_scale_factor=1)
    await _settle()
    assert chrome.accepted("Page.startScreencast")[-1]["maxWidth"] == 2560
    chrome.refused = set()
    if recovery == "same resize":
        viewer.say(type="resize", width=900, height=600, device_scale_factor=1)
    else:
        chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()

    assert chrome.accepted("Emulation.setDeviceMetricsOverride")[-1]["width"] == 900
    screencast = chrome.accepted("Page.startScreencast")[-1]
    assert (screencast["maxWidth"], screencast["maxHeight"], screencast["quality"]) == (
        900,
        600,
        70,
    )
    # Frames are measured again once the new screencast runs.
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()
    assert chrome.accepted("Page.startScreencast")[-1]["quality"] == 50
    await _finish(viewer, task)


async def test_frames_of_a_replaced_screencast_dont_set_the_quality() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    # A 1x frame from the screencast being replaced is still on its way.
    stale_frame = {
        "method": "Page.screencastFrame",
        "params": _screencast_frame(_jpeg(1280, 800)),
        "sessionId": "session-1",
    }
    chrome.events_before_reply["Page.startScreencast"] = [stale_frame]

    viewer.say(type="resize", width=1280, height=800, device_scale_factor=2)
    await _settle()
    chrome.emit("Page.screencastFrame", _screencast_frame(_jpeg(2560, 1600)))
    await _settle()

    assert [screencast["quality"] for screencast in chrome.sent("Page.startScreencast")] == [
        70,
        50,
    ]
    await _finish(viewer, task)


def _jpeg(width: int, height: int) -> bytes:
    image = io.BytesIO()
    Image.new("RGB", (width, height)).save(image, "JPEG")
    return image.getvalue()


async def test_frames_wait_for_acknowledgement_and_the_newest_replaces_the_backlog() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    for jpeg in (b"one", b"two", b"three", b"four"):
        chrome.emit("Page.screencastFrame", _screencast_frame(jpeg))
    await _settle()

    # Chrome is acknowledged for every frame; the viewer holds two unacknowledged.
    assert len(chrome.sent("Page.screencastFrameAck")) == 4
    assert [decode_viewer_frame(frame)[1] for frame in viewer.frames] == [b"one", b"two"]

    viewer.say(type="frame_ack", seq=1)
    await _settle()
    header, jpeg = decode_viewer_frame(viewer.frames[-1])
    assert (header["seq"], header["width"], header["height"], jpeg) == (4, 1280, 800, b"four")
    assert len(viewer.frames) == 3
    await _finish(viewer, task)


async def test_a_frame_sent_after_an_ack_timeout_drops_the_older_queued_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chrome_browser, "_FRAME_ACK_TIMEOUT_S", 0.05)
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    for jpeg in (b"one", b"two", b"three"):
        chrome.emit("Page.screencastFrame", _screencast_frame(jpeg))
    await poll_until_async(lambda: len(viewer.frames) == 2, timeout_s=2)
    # The acks never come, so the next frame goes out once they time out.
    await asyncio.sleep(0.06)
    chrome.emit("Page.screencastFrame", _screencast_frame(b"four"))
    await poll_until_async(lambda: len(viewer.frames) == 3, timeout_s=2)
    viewer.say(type="frame_ack", seq=4)
    await _settle()

    assert [decode_viewer_frame(frame)[1] for frame in viewer.frames] == [b"one", b"two", b"four"]
    await _finish(viewer, task)


async def test_viewer_input_and_navigation_reach_chrome() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    viewer.say(type="resize", width=900, height=600)
    viewer.say(type="mouse", event="move", x=5, y=6)
    viewer.say(type="key", event="down", key="Enter", code="Enter", key_code=13)
    viewer.say(type="text", text="pasted")
    viewer.say(type="navigate", url="https://example.org/docs")
    viewer.say(type="back")
    viewer.say(type="reload")
    await _settle()

    assert chrome.sent("Emulation.setDeviceMetricsOverride") == [
        {"width": 900, "height": 600, "deviceScaleFactor": 0, "mobile": False}
    ]
    assert "maxWidth" not in chrome.sent("Page.startScreencast")[-1]
    assert chrome.sent("Input.dispatchMouseEvent")[0]["type"] == "mouseMoved"
    assert chrome.sent("Input.dispatchKeyEvent")[0]["type"] == "rawKeyDown"
    assert chrome.sent("Input.insertText") == [{"text": "pasted"}]
    assert chrome.sent("Page.navigate") == [{"url": "https://example.org/docs"}]
    assert chrome.sent("Page.navigateToHistoryEntry") == [{"entryId": 7}]
    assert len(chrome.sent("Page.reload")) == 1
    await _finish(viewer, task)


async def test_viewer_input_waits_out_an_agent_action_in_its_tab() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    with chrome_browser.agent_driving_tab("page-1"):
        viewer.say(type="mouse", event="move", x=5, y=6)
        viewer.say(type="mouse", event="down", x=5, y=6, button="left")
        viewer.say(type="text", text="pasted")
        viewer.say(type="navigate", url="https://example.org/docs")
        viewer.say(type="resize", width=900, height=600)
        await _settle()
    viewer.say(type="text", text="after")
    await _settle()

    assert chrome.sent("Input.dispatchMouseEvent") == []
    assert chrome.sent("Page.navigate") == []
    assert chrome.sent("Input.insertText") == [{"text": "after"}]
    # Resizing the pane isn't input to the page.
    assert len(chrome.sent("Emulation.setDeviceMetricsOverride")) == 1
    # One notice, however much input was dropped.
    assert [n["message"] for n in viewer.of_type("notice")] == [
        "The agent is using this tab; your input was ignored."
    ]
    await _finish(viewer, task)


async def test_an_agent_action_releases_what_the_viewer_holds_in_its_tab(
    tmp_path: Path,
) -> None:
    chrome = _FakeChrome(targets=[_PAGE])
    viewer, task = await _start_owned(chrome, tmp_path / "state.json", "session-a")
    viewer.say(type="key", event="down", key="Shift", code="ShiftLeft", key_code=16)
    viewer.say(type="mouse", event="down", x=5, y=6, button="left", buttons=1)
    await _settle()

    with chrome_browser.agent_driving_tab("page-1"):
        await chrome_browser.release_viewer_input("page-1")
        # The user's own release arrives while the agent drives: already released.
        viewer.say(type="key", event="up", key="Shift", code="ShiftLeft", key_code=16)
        await _settle()

    keys = [(k["type"], k["key"]) for k in chrome.sent("Input.dispatchKeyEvent")]
    assert keys == [("rawKeyDown", "Shift"), ("keyUp", "Shift")]
    mice = [(m["type"], m["button"]) for m in chrome.sent("Input.dispatchMouseEvent")]
    assert mice == [("mousePressed", "left"), ("mouseReleased", "left")]
    # Released once: a second takeover has nothing left to release.
    await chrome_browser.release_viewer_input("page-1")
    assert len(chrome.sent("Input.dispatchKeyEvent")) == 2
    await _finish(viewer, task)


@pytest.mark.parametrize("first_to_leave", ["a", "b"])
async def test_with_two_viewers_the_shown_tab_follows_the_one_that_remains(
    tmp_path: Path, first_to_leave: str
) -> None:
    state_file = tmp_path / "state.json"
    write_state(state_file, ChromeBrowserState(tabs={"session-a": ["page-1", "page-2"]}))
    first, first_task = await _start_owned(
        _FakeChrome(targets=[_PAGE, _SECOND_PAGE]), state_file, "session-a"
    )
    second_chrome = _FakeChrome(targets=[_PAGE, _SECOND_PAGE])
    second, second_task = await _start_owned(second_chrome, state_file, "session-a")
    second.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: chrome_browser.shown_tab("session-a") == "page-2", timeout_s=5)

    leaving, staying = (first, second) if first_to_leave == "a" else (second, first)
    tasks = {first: first_task, second: second_task}
    await _finish(leaving, tasks[leaving])

    # The agent goes on following the viewer that remains.
    expected = "page-2" if staying is second else "page-1"
    assert chrome_browser.shown_tab("session-a") == expected
    await _finish(staying, tasks[staying])
    assert chrome_browser.shown_tab("session-a") is None


async def test_a_reconnect_shows_the_tab_the_session_showed_last(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    write_state(state_file, ChromeBrowserState(tabs={"session-a": ["page-1", "page-2"]}))
    viewer, task = await _start_owned(
        _FakeChrome(targets=[_PAGE, _SECOND_PAGE]), state_file, "session-a"
    )
    viewer.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: viewer.of_type("state")[-1]["tab_id"] == "page-2", timeout_s=5)
    await _finish(viewer, task)

    # The pane comes back, as after being hidden: the stream is on page-2, not the first tab.
    again = _FakeChrome(targets=[_PAGE, _SECOND_PAGE])
    viewer, task = await _start_owned(again, state_file, "session-a")
    assert _attached_targets(again) == ["page-2"]
    assert viewer.of_type("state")[-1]["tab_id"] == "page-2"
    await _finish(viewer, task)


async def test_navigation_to_a_non_web_address_is_refused_with_a_notice() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    viewer.say(type="navigate", url="file:///etc/hosts")
    await _settle()

    assert chrome.sent("Page.navigate") == []
    assert viewer.of_type("notice") == [
        {"type": "notice", "message": "Only http and https addresses can be opened."}
    ]
    await _finish(viewer, task)


async def test_a_navigation_chrome_answers_late_keeps_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.01)
    chrome.unanswered = {"Page.navigate"}
    viewer.say(type="navigate", url="https://example.org/")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=2)

    assert not task.done()
    assert viewer.of_type("notice") == [
        {"type": "notice", "message": "The browser is taking a while to respond."}
    ]
    await _finish(viewer, task)


async def test_a_command_chrome_refuses_is_reported_without_ending_the_session() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    chrome.refused = {"Page.navigate", "Page.getNavigationHistory"}
    viewer.say(type="navigate", url="https://example.org/")
    chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()

    assert not task.done()
    assert viewer.of_type("notice") == [
        {"type": "notice", "message": "The browser didn't accept that. Try again."}
    ]
    chrome.refused = set()
    viewer.say(type="reload")
    await _settle()
    assert len(chrome.sent("Page.reload")) == 1
    await _finish(viewer, task)


async def test_read_only_viewer_gets_frames_but_cannot_drive() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome, read_only=True)

    viewer.say(type="mouse", event="down", x=5, y=6, button="left")
    viewer.say(type="navigate", url="https://example.org/")
    viewer.say(type="resize", width=900, height=600)
    viewer.say(type="new_tab")
    viewer.say(type="close_tab", id="page-1")
    viewer.say(type="design", id="d1", op="hit_test", x=5, y=6)
    chrome.emit("Page.screencastFrame", _screencast_frame())
    await _settle()
    # Its density caps its own frames, without resizing the page.
    viewer.say(type="resize", width=900, height=600, device_scale_factor=1)
    await _settle()

    assert viewer.of_type("ready") == [
        {
            "type": "ready",
            "read_only": True,
            "tab_controls": True,
            "tab_requests": True,
            "opened_requests": {},
            "failed_requests": [],
        }
    ]
    assert len(viewer.frames) == 1
    assert viewer.of_type("design_result") == []
    for method in (
        "Page.createIsolatedWorld",
        "Input.dispatchMouseEvent",
        "Page.navigate",
        "Emulation.setDeviceMetricsOverride",
        "Target.createTarget",
        "Target.closeTarget",
    ):
        assert chrome.sent(method) == []
    screencast = chrome.sent("Page.startScreencast")[-1]
    assert (screencast["maxWidth"], screencast["maxHeight"]) == (900, 600)
    await _finish(viewer, task)


async def test_selecting_another_tab_moves_the_stream_to_it() -> None:
    other = {"targetId": "page-2", "type": "page", "title": "Docs", "url": "https://example.org/"}
    chrome = _FakeChrome(targets=[_PAGE, other])
    viewer, task = await _start(chrome)

    viewer.say(type="select_tab", id="page-2")
    viewer.say(type="select_tab", id="unknown")
    await _settle()

    assert [call["targetId"] for call in chrome.sent("Target.attachToTarget")] == [
        "page-1",
        "page-2",
    ]
    assert chrome.sent("Target.activateTarget")[-1] == {"targetId": "page-2"}
    assert viewer.of_type("state")[-1]["tab_id"] == "page-2"
    await _finish(viewer, task)


async def test_a_new_tab_opens_blank_or_at_its_address_and_is_shown() -> None:
    chrome = _FakeChrome(created_id="page-2")
    viewer, task = await _start(chrome)

    # A request id the runner can't use is left out, as from a viewer that sends none.
    viewer.say(type="new_tab", request_id="not an id!")
    await _settle()
    state = viewer.of_type("state")[-1]
    assert chrome.sent("Target.createTarget") == [{"url": "about:blank"}]
    assert state["opened_requests"] == {}
    assert state["tab_id"] == "page-2"
    assert [tab["id"] for tab in state["tabs"]] == ["page-1", "page-2"]

    chrome.created_id = "page-3"
    viewer.say(type="new_tab", url="https://example.org/docs")
    viewer.say(type="new_tab", url="file:///etc/hosts")
    await _settle()
    # Opened blank and then navigated, once shown.
    assert chrome.sent("Target.createTarget")[1:] == [{"url": "about:blank"}]
    assert chrome.sent("Page.navigate") == [{"url": "https://example.org/docs"}]
    assert viewer.of_type("state")[-1]["tab_id"] == "page-3"
    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": "Only http and https addresses can be opened.",
            "failed_tab_action": "new_tab",
        }
    ]
    await _finish(viewer, task)


async def test_a_requested_tab_opens_once_and_says_how_it_went() -> None:
    chrome = _FakeChrome(created_id="page-2")
    viewer, task = await _start(chrome)

    viewer.say(type="new_tab", request_id="r1")
    await _settle()
    assert viewer.of_type("state")[-1]["opened_requests"] == {"r1": "page-2"}

    # Asked again, as after a lost connection: answered again, with no second tab.
    viewer.say(type="new_tab", request_id="r1")
    viewer.say(type="new_tab", url="file:///etc/hosts", request_id="r2")
    await _settle()
    assert chrome.sent("Target.createTarget") == [{"url": "about:blank"}]
    state = viewer.of_type("state")[-1]
    assert state["opened_requests"] == {"r1": "page-2"}
    assert state["failed_requests"] == ["r2"]
    await _finish(viewer, task)


class _LeavingViewer(_FakeViewer):
    """A viewer whose connection is gone from the moment *gone* is set."""

    gone = False

    async def send_text(self, data: str) -> None:
        if self.gone:
            raise ConnectionError("the viewer left")
        await super().send_text(data)


def _session_of(chrome: _FakeChrome, target_id: str) -> str:
    """The DevTools session the bridge got when it last attached to *target_id*."""
    attached = _attached_targets(chrome)
    return f"session-{len(attached) - attached[::-1].index(target_id)}"


async def test_a_tab_closed_elsewhere_mid_new_tab_leaves_the_page_to_the_new_tab() -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE], created_id="new-1")
    viewer, task = await _start(chrome)
    # The new tab's setup waits, so an event can come mid new_tab.
    asked = len(chrome.sent("Page.getFrameTree"))
    chrome.held = {"Page.getFrameTree"}
    viewer.say(type="new_tab", url="https://example.org/docs", request_id="r1")
    await poll_until_async(lambda: len(chrome.sent("Page.getFrameTree")) > asked, timeout_s=5)

    # An agent closes the tab on screen meanwhile.
    chrome.emit("Target.targetDestroyed", {"targetId": "page-1"}, in_page=False)
    await _settle()
    chrome.release_held()

    await poll_until_async(lambda: chrome.sent("Page.navigate"), timeout_s=5)
    await poll_until_async(lambda: viewer.of_type("state")[-1]["tab_id"] == "new-1", timeout_s=5)
    # The page loaded in the new tab, which the answer names, and the stream stays there.
    navigations = [c for c in chrome.commands if c["method"] == "Page.navigate"]
    assert [(c["params"]["url"], c.get("sessionId")) for c in navigations] == [
        ("https://example.org/docs", _session_of(chrome, "new-1"))
    ]
    assert viewer.of_type("state")[-1]["opened_requests"] == {"r1": "new-1"}
    assert _attached_targets(chrome) == ["page-1", "new-1"]
    await _finish(viewer, task)


async def test_a_new_tab_cut_short_before_it_is_shown_is_closed() -> None:
    chrome = _FakeChrome(created_id="new-1")
    viewer, task = await _start(chrome)
    asked = len(chrome.sent("Page.getFrameTree"))
    chrome.held = {"Page.getFrameTree"}
    viewer.say(type="new_tab", url="https://example.org/docs", request_id="r1")
    # Still being set up, so the stream hasn't moved to it, when the connection goes.
    await poll_until_async(lambda: len(chrome.sent("Page.getFrameTree")) > asked, timeout_s=5)

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    # No stray blank tab is left open.
    assert chrome.sent("Target.closeTarget") == [{"targetId": "new-1"}]
    assert chrome.sent("Page.navigate") == []


async def test_a_requested_tab_that_fails_says_so_in_a_state_soon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chrome_browser, "_OWNERSHIP_SYNC_S", 0.05)
    chrome = _FakeChrome(created_id="broken")
    viewer, task = await _start(chrome)
    chrome.refused = {"Page.startScreencast"}

    viewer.say(type="new_tab", request_id="r1")

    # No page event comes; the answer still goes out with a state.
    await poll_until_async(
        lambda: any(state["failed_requests"] == ["r1"] for state in viewer.of_type("state")),
        timeout_s=5,
    )
    assert chrome.sent("Target.closeTarget") == [{"targetId": "broken"}]
    await _finish(viewer, task)


@pytest.mark.parametrize("chrome_closes", [True, False], ids=["closed", "refused"])
async def test_closing_the_last_tab_reports_its_stand_in_only_once_chrome_answers(
    chrome_closes: bool,
) -> None:
    chrome = _FakeChrome(targets=[_PAGE], created_id="new-1")
    viewer, task = await _start(chrome)
    states = len(viewer.of_type("state"))
    blank = {"targetId": "new-1", "type": "page", "url": "about:blank", "title": ""}
    chrome.events_before_reply = {
        "Target.createTarget": [
            {"method": "Target.targetCreated", "params": {"targetInfo": blank}}
        ]
    }
    chrome.held = {"Target.closeTarget"}
    if not chrome_closes:
        chrome.refused = {"Target.closeTarget"}

    viewer.say(type="close_tab", id="page-1")
    # The stream is on its blank stand-in, and Chrome hasn't answered the close yet.
    await poll_until_async(lambda: chrome.held_reply_count == 1, timeout_s=5)
    await _settle()
    assert _attached_targets(chrome)[-1] == "new-1"
    assert len(viewer.of_type("state")) == states

    chrome.release_held()
    await poll_until_async(lambda: len(viewer.of_type("state")) > states, timeout_s=5)
    state = viewer.of_type("state")[-1]
    assert state["tab_id"] == "new-1"
    listed = [tab["id"] for tab in state["tabs"]]
    if chrome_closes:
        assert listed == ["new-1"]
    else:
        # Refused: the tab is back on the list, and the viewer hears which close failed.
        assert listed == ["page-1", "new-1"]
        assert viewer.of_type("notice")[-1]["failed_tab_action"] == "close_tab"
        assert viewer.of_type("notice")[-1]["tab_id"] == "page-1"
    await _finish(viewer, task)


async def test_a_state_report_already_waiting_doesnt_settle_a_close_of_the_last_tab() -> None:
    chrome = _FakeChrome(targets=[_PAGE], created_id="new-1")
    viewer, task = await _start(chrome)
    await _settle()
    states = len(viewer.of_type("state"))
    # A page event's report is waiting for Chrome's history when the close begins.
    asked = len(chrome.sent("Page.getNavigationHistory"))
    chrome.held = {"Page.getNavigationHistory"}
    chrome.navigate()
    await poll_until_async(
        lambda: len(chrome.sent("Page.getNavigationHistory")) > asked, timeout_s=5
    )
    chrome.held = {"Page.getNavigationHistory", "Target.closeTarget"}
    chrome.refused = {"Target.closeTarget"}
    viewer.say(type="close_tab", id="page-1")
    await poll_until_async(lambda: chrome.held_reply_count == 2, timeout_s=5)
    assert _attached_targets(chrome)[-1] == "new-1"

    # The waiting report's history arrives while Chrome hasn't answered the close.
    chrome.release_held("Page.getNavigationHistory")
    await _settle()
    assert len(viewer.of_type("state")) == states

    # Chrome refuses the close: the one state then says so, with the tab still listed.
    chrome.release_held()
    await poll_until_async(lambda: len(viewer.of_type("state")) > states, timeout_s=5)
    assert [tab["id"] for tab in viewer.of_type("state")[-1]["tabs"]] == ["page-1", "new-1"]
    await _finish(viewer, task)


async def test_a_connection_full_of_answers_fails_the_next_request_and_ends() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    # Each fails at once, as no tab opens for a non-web address.
    for index in range(chrome_browser._MAX_REQUEST_ANSWERS):
        viewer.say(type="new_tab", url="file:///x", request_id=f"r{index}")
    await poll_until_async(
        lambda: (
            len(viewer.of_type("state")[-1]["failed_requests"])
            == chrome_browser._MAX_REQUEST_ANSWERS
        ),
        timeout_s=10,
    )
    # One asked again still has its answer, and opens nothing.
    viewer.say(type="new_tab", request_id="r0")
    await _settle()
    assert not task.done()

    # A new one fails, rather than an old answer being forgotten, and the connection ends.
    viewer.say(type="new_tab", request_id="one-more")
    with pytest.raises(ChromeBrowserError) as ended:
        await asyncio.wait_for(task, timeout=5)
    assert ended.value.close_code == chrome_browser.WS_CLOSE_CHROME_BROWSER_REQUESTS_FULL
    assert "one-more" in viewer.of_type("state")[-1]["failed_requests"]
    assert chrome.sent("Target.createTarget") == []


async def test_the_stream_moves_to_a_neighbor_when_its_tab_is_closed_elsewhere() -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE, _THIRD_PAGE])
    viewer, task = await _start(chrome)
    viewer.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: _attached_targets(chrome)[-1] == "page-2", timeout_s=5)

    # Another viewer of the session closed it.
    chrome.emit("Target.targetDestroyed", {"targetId": "page-2"}, in_page=False)

    # The tab before it, as a close from here would show, with no reconnect.
    await poll_until_async(lambda: viewer.of_type("state")[-1]["tab_id"] == "page-1", timeout_s=5)
    assert not task.done()
    assert [tab["id"] for tab in viewer.of_type("state")[-1]["tabs"]] == ["page-1", "page-3"]
    await _finish(viewer, task)


@pytest.mark.parametrize("when", ["attaching", "switching"])
async def test_a_state_report_that_timed_out_goes_out_later(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.2)
    monkeypatch.setattr(chrome_browser, "_OWNERSHIP_SYNC_S", 0.05)
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE])
    if when == "attaching":
        chrome.unanswered = {"Page.getNavigationHistory"}
    viewer, task = await _start(chrome)
    if when == "attaching":
        await poll_until_async(lambda: viewer.of_type("ready"), timeout_s=5)
        assert viewer.of_type("state") == []
        shown = "page-1"
    else:
        asked = len(chrome.sent("Page.getNavigationHistory"))
        chrome.unanswered = {"Page.getNavigationHistory"}
        viewer.say(type="select_tab", id="page-2")
        # Its report is asked for, and never answered.
        await poll_until_async(
            lambda: len(chrome.sent("Page.getNavigationHistory")) > asked, timeout_s=5
        )
        assert _attached_targets(chrome)[-1] == "page-2"
        shown = "page-2"
    chrome.unanswered = set()

    # No page event comes to send it; the viewer still hears which tab is shown.
    await poll_until_async(
        lambda: bool(viewer.of_type("state")) and viewer.of_type("state")[-1]["tab_id"] == shown,
        timeout_s=5,
    )
    await _finish(viewer, task)


@pytest.mark.parametrize("action", ["new_tab", "close_background", "select_tab", "close_shown"])
async def test_an_action_that_took_effect_reports_no_failure_when_its_report_is_slow(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.2)
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE, _THIRD_PAGE], created_id="new-1")
    viewer, task = await _start(chrome)
    viewer.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: _attached_targets(chrome)[-1] == "page-2", timeout_s=5)
    await _settle()
    # Each action takes effect; only the state report after it never comes back.
    chrome.unanswered = {"Page.getNavigationHistory"}

    if action == "new_tab":
        viewer.say(type="new_tab")
        done = lambda: _attached_targets(chrome)[-1] == "new-1"  # noqa: E731
    elif action == "close_background":
        viewer.say(type="close_tab", id="page-3")
        done = lambda: chrome.sent("Target.closeTarget")  # noqa: E731
    elif action == "select_tab":
        viewer.say(type="select_tab", id="page-3")
        done = lambda: _attached_targets(chrome)[-1] == "page-3"  # noqa: E731
    else:
        viewer.say(type="close_tab", id="page-2")
        done = lambda: chrome.sent("Target.closeTarget")  # noqa: E731
    await poll_until_async(done, timeout_s=5)
    # Viewer messages are handled one at a time, and this one's notice needs no Chrome reply,
    # so once it comes the action before it has finished, slow report and all.
    viewer.say(type="new_tab", url="file:///etc/hosts")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=5)
    chrome.emit(
        "Page.screencastFrame", _screencast_frame(), session_id=f"session-{chrome._attached}"
    )
    await poll_until_async(lambda: viewer.frames, timeout_s=5)

    assert not task.done()
    assert [notice["message"] for notice in viewer.of_type("notice")] == [
        "Only http and https addresses can be opened."
    ]
    if action == "new_tab":
        # Kept open: the stream shows it.
        assert chrome.sent("Target.closeTarget") == []
    if action == "close_shown":
        # The tab before it took the stream, and nothing after it or new was tried.
        assert _attached_targets(chrome) == ["page-1", "page-2", "page-1"]
        assert chrome.sent("Target.createTarget") == []
        assert chrome.sent("Target.closeTarget") == [{"targetId": "page-2"}]
    await _finish(viewer, task)


async def test_a_new_tab_whose_page_fails_to_load_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.2)
    chrome = _FakeChrome(created_id="page-2")
    viewer, task = await _start(chrome)
    chrome.unanswered = {"Page.navigate"}

    viewer.say(type="new_tab", url="https://example.org/slow")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=5)

    # Opened and shown: only its page is slow, so the notice doesn't say the tab failed.
    assert viewer.of_type("notice") == [
        {"type": "notice", "message": "The browser is taking a while to respond."}
    ]
    assert viewer.of_type("state")[-1]["tab_id"] == "page-2"
    assert chrome.sent("Target.closeTarget") == []
    await _finish(viewer, task)


async def test_a_new_tab_that_fails_to_set_up_is_closed_again() -> None:
    chrome = _FakeChrome(created_id="broken")
    viewer, task = await _start(chrome)
    chrome.refused = {"Page.startScreencast"}

    viewer.say(type="new_tab")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=5)

    assert chrome.sent("Target.closeTarget") == [{"targetId": "broken"}]
    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": "The browser didn't accept that. Try again.",
            "failed_tab_action": "new_tab",
        }
    ]
    assert not task.done()
    await _finish(viewer, task)


async def test_a_new_tab_chrome_will_not_show_is_closed_again() -> None:
    chrome = _FakeChrome(created_id="blocked")
    chrome.refused_targets = {"blocked"}
    viewer, task = await _start(chrome)

    viewer.say(type="new_tab", url="https://example.org/")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=5)

    assert chrome.sent("Target.closeTarget") == [{"targetId": "blocked"}]
    assert chrome.sent("Page.navigate") == []
    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": "Chrome doesn't allow showing that tab.",
            "failed_tab_action": "new_tab",
        }
    ]
    assert viewer.of_type("state")[-1]["tab_id"] == "page-1"
    await _finish(viewer, task)


async def test_closing_a_background_tab_leaves_the_shown_one() -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE])
    viewer, task = await _start(chrome)

    viewer.say(type="close_tab", id="page-2")
    # A tab being closed can't be picked or closed again, and an unknown one isn't closed.
    viewer.say(type="select_tab", id="page-2")
    viewer.say(type="close_tab", id="page-2")
    viewer.say(type="close_tab", id="unknown")
    await poll_until_async(lambda: chrome.sent("Target.closeTarget"), timeout_s=5)
    await _settle()

    assert chrome.sent("Target.closeTarget") == [{"targetId": "page-2"}]
    assert _attached_targets(chrome) == ["page-1"]
    assert _picker(viewer) == ["page-1"]
    chrome.emit("Target.targetDestroyed", {"targetId": "page-2"}, in_page=False)
    await _settle()
    assert not task.done()
    assert _picker(viewer) == ["page-1"]
    await _finish(viewer, task)


@pytest.mark.parametrize(
    ("closing", "shown_next"), [("page-1", "page-2"), ("page-2", "page-1")], ids=["first", "last"]
)
async def test_closing_the_first_or_last_shown_tab_shows_its_only_neighbor(
    closing: str, shown_next: str
) -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE])
    viewer, task = await _start(chrome)
    if closing != "page-1":
        viewer.say(type="select_tab", id=closing)
        await _settle()

    viewer.say(type="close_tab", id=closing)
    await _settle()
    chrome.emit("Target.targetDestroyed", {"targetId": closing}, in_page=False)
    await _settle()

    assert chrome.sent("Target.closeTarget") == [{"targetId": closing}]
    assert _attached_targets(chrome)[-1] == shown_next
    assert not task.done()
    assert viewer.of_type("state")[-1]["tab_id"] == shown_next
    assert _picker(viewer) == [shown_next]
    await _finish(viewer, task)


_THIRD_PAGE = {
    "targetId": "page-3",
    "type": "page",
    "title": "Notes",
    "url": "https://example.net/",
}


async def test_closing_every_tab_at_once_ends_on_one_new_blank_tab() -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE, _THIRD_PAGE], created_id="blank")
    viewer, task = await _start(chrome)

    # Close all tabs: Chrome reports none of them gone before the last close arrives.
    for tab_id in ("page-1", "page-2", "page-3"):
        viewer.say(type="close_tab", id=tab_id)
    await poll_until_async(lambda: len(chrome.sent("Target.closeTarget")) == 3, timeout_s=5)
    await _settle()

    assert viewer.of_type("notice") == []
    assert not task.done()
    assert chrome.sent("Target.createTarget") == [{"url": "about:blank"}]
    # Each close moves on to the next tab, and the last to a new one: none to a tab being closed.
    assert _attached_targets(chrome) == ["page-1", "page-2", "page-3", "blank"]
    assert viewer.of_type("state")[-1]["tab_id"] == "blank"
    assert _picker(viewer) == ["blank"]
    for tab_id in ("page-1", "page-2", "page-3"):
        chrome.emit("Target.targetDestroyed", {"targetId": tab_id}, in_page=False)
    await _settle()
    assert not task.done()
    assert _picker(viewer) == ["blank"]
    await _finish(viewer, task)


async def test_closing_the_shown_tab_skips_neighbors_chrome_will_not_show() -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE, _THIRD_PAGE], created_id="blank")
    viewer, task = await _start(chrome)
    # page-2 is policy-blocked; page-3 closed elsewhere before Chrome said so.
    chrome.refused_targets = {"page-2"}
    chrome.closed.add("page-3")

    viewer.say(type="close_tab", id="page-1")
    await poll_until_async(lambda: chrome.sent("Target.closeTarget"), timeout_s=5)
    await _settle()

    assert _attached_targets(chrome) == ["page-1", "page-2", "page-3", "blank"]
    assert chrome.sent("Target.closeTarget") == [{"targetId": "page-1"}]
    assert viewer.of_type("notice") == []
    assert viewer.of_type("state")[-1]["tab_id"] == "blank"
    await _finish(viewer, task)


async def test_a_close_chrome_cannot_finish_leaves_the_tab_listed() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    # The shown tab is the only one, and Chrome won't open a replacement.
    chrome.refused = {"Target.createTarget"}

    viewer.say(type="close_tab", id="page-1")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=5)

    assert chrome.sent("Target.closeTarget") == []
    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": "The browser didn't accept that. Try again.",
            "failed_tab_action": "close_tab",
            "tab_id": "page-1",
        }
    ]
    assert viewer.of_type("state")[-1]["tab_id"] == "page-1"
    assert _picker(viewer) == ["page-1"]

    # A refused close of a background tab puts it back too.
    chrome.refused = {"Target.closeTarget"}
    chrome.targets.append(_OTHER_PAGE)
    chrome.emit("Target.targetCreated", {"targetInfo": _OTHER_PAGE}, in_page=False)
    await poll_until_async(lambda: _picker(viewer) == ["page-1", "page-2"], timeout_s=5)
    viewer.say(type="close_tab", id="page-2")
    await poll_until_async(lambda: len(viewer.of_type("notice")) == 2, timeout_s=5)
    assert _picker(viewer) == ["page-1", "page-2"]
    assert not task.done()
    await _finish(viewer, task)


async def test_a_close_chrome_never_answers_leaves_the_tab_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.2)
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE])
    viewer, task = await _start(chrome)
    chrome.unanswered = {"Target.closeTarget"}

    viewer.say(type="close_tab", id="page-2")
    await poll_until_async(lambda: viewer.of_type("notice"), timeout_s=5)

    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": "The browser is taking a while to respond.",
            "failed_tab_action": "close_tab",
            "tab_id": "page-2",
        }
    ]
    assert _picker(viewer) == ["page-1", "page-2"]
    assert not task.done()
    await _finish(viewer, task)


async def test_closing_the_shown_tab_shows_the_one_before_it_first() -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE, _THIRD_PAGE])
    viewer, task = await _start(chrome)
    viewer.say(type="select_tab", id="page-2")
    await _settle()

    viewer.say(type="close_tab", id="page-2")
    await poll_until_async(lambda: chrome.sent("Target.closeTarget"), timeout_s=5)
    await _settle()

    # As the workspace's Browser pages do.
    assert _attached_targets(chrome)[-1] == "page-1"
    assert viewer.of_type("state")[-1]["tab_id"] == "page-1"
    await _finish(viewer, task)


async def test_confirm_dialogs_are_dismissed_and_reported() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)

    chrome.emit("Page.javascriptDialogOpening", {"type": "confirm", "message": "Delete?"})
    chrome.emit("Page.javascriptDialogOpening", {"type": "alert", "message": "Saved"})
    await _settle()

    assert chrome.sent("Page.handleJavaScriptDialog") == [{"accept": False}, {"accept": True}]
    assert [notice["message"] for notice in viewer.of_type("notice")] == [
        "The page opened a dialog (confirm), which was dismissed.",
        "The page opened a dialog (alert), which was accepted.",
    ]
    await _finish(viewer, task)


async def test_only_an_okta_verify_link_goes_to_the_viewer_and_not_too_often() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    link = "com-okta-authenticator:/deviceChallenge?challengeRequest=abc"

    for url in (link, link, "zoommtg://zoom.us/join", "https://example.com/next", "file:///x"):
        chrome.emit(
            "Page.frameRequestedNavigation", {"url": url, "reason": "initialFrameNavigation"}
        )
    await _settle()

    # The page asked twice in a row: the viewer hears it once. Other schemes stay Chrome's.
    assert viewer.of_type("okta_verify") == [{"type": "okta_verify", "url": link}]
    await _finish(viewer, task)


async def test_a_loopback_grant_that_times_out_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.05)
    monkeypatch.setattr(chrome_browser, "LOOPBACK_RENEW_S", 0.01)
    chrome = _FakeChrome()
    # Chrome doesn't answer the first grants, then recovers.
    chrome.unanswered.add("Browser.setPermission")
    viewer, task = await _start(chrome, grant_loopback=True)
    await poll_until_async(lambda: len(chrome.sent("Browser.setPermission")) >= 2, timeout_s=5)
    chrome.unanswered.discard("Browser.setPermission")

    await poll_until_async(lambda: chrome.accepted("Browser.setPermission"), timeout_s=5)
    assert chrome.accepted("Browser.setPermission")[0] == {
        "permission": {"name": "loopback-network"},
        "setting": "granted",
    }
    await _finish(viewer, task)


async def test_a_view_only_viewer_never_gets_an_app_link() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome, read_only=True)
    chrome.emit(
        "Page.frameRequestedNavigation", {"url": "com-okta-authenticator:/deviceChallenge?x=1"}
    )
    await _settle()
    assert viewer.of_type("okta_verify") == []
    await _finish(viewer, task)


async def test_a_managed_profile_wall_on_an_okta_page_is_told_and_then_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chrome_browser, "_SIGN_IN_WALL_POLL_S", 0.01)
    chrome = _FakeChrome()
    chrome.history = {
        "currentIndex": 0,
        "entries": [
            {"id": 1, "url": "https://example.okta.com/oauth2/v1/authorize?x", "title": ""}
        ],
    }
    shows: list[str | None] = ["managed_profile"]
    chrome.evaluate = lambda _params: {"result": {"value": shows[0]}}
    viewer, task = await _start(chrome)

    await poll_until_async(lambda: viewer.of_type("sign_in_wall"), timeout_s=5)
    shows[0] = None
    await poll_until_async(lambda: len(viewer.of_type("sign_in_wall")) == 2, timeout_s=5)

    assert [wall["reason"] for wall in viewer.of_type("sign_in_wall")] == ["managed_profile", None]
    # Only the reason comes back from the page, never its text.
    [expression] = {call["expression"] for call in chrome.sent("Runtime.evaluate")}
    assert "You must be on a Managed Chrome Profile" in expression
    assert all(call["returnByValue"] for call in chrome.sent("Runtime.evaluate"))
    await _finish(viewer, task)


async def test_pages_off_the_walls_sites_are_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chrome_browser, "_SIGN_IN_WALL_POLL_S", 0.01)
    chrome = _FakeChrome()
    viewer, task = await _start(chrome)
    await asyncio.sleep(0.1)
    assert chrome.sent("Runtime.evaluate") == []
    assert viewer.of_type("sign_in_wall") == []
    await _finish(viewer, task)


async def test_chrome_going_away_mid_stream_ends_the_session_as_unreachable() -> None:
    chrome = _FakeChrome()
    _viewer, task = await _start(chrome)

    chrome.disconnect()

    with pytest.raises(ChromeBrowserError) as ended:
        await asyncio.wait_for(task, timeout=2)
    assert ended.value.close_code == WS_CLOSE_CHROME_BROWSER_UNREACHABLE


async def test_closing_the_watched_page_ends_the_session() -> None:
    chrome = _FakeChrome()
    _viewer, task = await _start(chrome)

    chrome.emit("Target.targetDestroyed", {"targetId": "page-1"}, in_page=False)

    with pytest.raises(ChromeBrowserError) as gone:
        await asyncio.wait_for(task, timeout=2)
    assert gone.value.close_code == WS_CLOSE_CHROME_BROWSER_PAGE_GONE


async def test_bridge_closes_the_viewer_when_nothing_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OMNIGENT_CHROME_BROWSER_CDP_URL", raising=False)
    viewer = _FakeViewer()

    await bridge_chrome_browser_to_websocket(viewer, read_only=False)

    assert viewer.closed == (
        WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED,
        "no Chrome browser is configured on this host",
    )


async def test_bridge_shows_no_browser_once_the_host_turned_its_chrome_off(
    tmp_path: Path,
) -> None:
    """A runner keeps the address it started with, so the state file decides."""
    from omnigent.runner.chrome_browser_state import record_host_chrome_turned_off

    state_file = tmp_path / "state.json"
    record_host_chrome_turned_off(state_file, True)
    viewer = _FakeViewer()

    await bridge_chrome_browser_to_websocket(
        viewer,
        read_only=False,
        cdp_url="http://127.0.0.1:9",
        session_id="session-a",
        state_file=state_file,
    )

    assert viewer.closed == (
        WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED,
        "the host's Chrome browser is turned off",
    )


_OTHER_PAGE = {
    "targetId": "page-2",
    "type": "page",
    "title": "Docs",
    "url": "https://example.org/",
}


async def _start_owned(
    chrome: _FakeChrome, state_file: Path, session_id: str
) -> tuple[_FakeViewer, asyncio.Task[None]]:
    viewer, task = await _start(chrome, ownership=TabOwnership(session_id, state_file))
    await poll_until_async(lambda: viewer.of_type("state"), timeout_s=5)
    return viewer, task


def _picker(viewer: _FakeViewer) -> list[str]:
    return [tab["id"] for tab in viewer.of_type("state")[-1]["tabs"]]


@contextlib.asynccontextmanager
async def _explained_report_wait(chrome: _FakeChrome) -> AsyncIterator[None]:
    """On a timeout, say whether the bridge's tab watch ran and how long the loop froze."""
    loop = asyncio.get_running_loop()
    # Held from the start: a watch that ends during the wait leaves all_tasks().
    watches = [task for task in asyncio.all_tasks() if "_watch_owned" in repr(task.get_coro())]
    longest_gap, last_sample = 0.0, loop.time()

    async def sample_loop() -> None:
        nonlocal longest_gap, last_sample
        while True:
            await asyncio.sleep(0.01)
            now = loop.time()
            longest_gap, last_sample = max(longest_gap, now - last_sample), now

    sampler = asyncio.create_task(sample_loop())
    try:
        yield
    except AssertionError as timed_out:
        # A freeze still running when the wait gives up hasn't reached the sampler yet.
        stall = max(longest_gap, loop.time() - last_sample)
        states = [
            "running"
            if not task.done()
            else "cancelled"
            if task.cancelled()
            else repr(task.exception())
            for task in watches
        ]
        raise AssertionError(
            f"{timed_out}: {len(chrome.sent('Page.getNavigationHistory'))} history reads, "
            f"tab watches {states or 'none'}, longest event-loop stall {stall:.2f}s"
        ) from timed_out
    finally:
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)


@pytest.mark.parametrize("cause", ["watch_died", "loop_froze_at_the_end"])
async def test_a_stuck_report_wait_names_its_cause(cause: str) -> None:
    import time

    async def _watch_owned() -> None:
        await asyncio.Event().wait()

    watch = asyncio.create_task(_watch_owned())
    await asyncio.sleep(0)
    try:
        with pytest.raises(AssertionError) as failed:
            async with _explained_report_wait(_FakeChrome()):
                if cause == "watch_died":
                    watch.cancel()
                    await asyncio.gather(watch, return_exceptions=True)
                else:
                    time.sleep(0.3)  # the loop is frozen when the wait gives up
                raise AssertionError("condition not met within 5s")
    finally:
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)
    if cause == "watch_died":
        assert "tab watches ['cancelled']" in str(failed.value)
    else:
        stall = float(str(failed.value).rsplit("stall ", 1)[1].rstrip("s"))
        assert stall >= 0.3


async def test_sessions_on_one_chrome_each_get_their_own_tab_and_picker(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    first_chrome = _FakeChrome(targets=[_PAGE])
    first, first_task = await _start_owned(first_chrome, state_file, "session-a")
    # The tab no session owned goes to the first session that attaches.
    assert _attached_targets(first_chrome) == ["page-1"]

    second_chrome = _FakeChrome(targets=[_PAGE], created_id="page-b")
    second, second_task = await _start_owned(second_chrome, state_file, "session-b")
    second_chrome.emit(
        "Target.targetCreated",
        {"targetInfo": {"targetId": "page-b", "type": "page", "url": "about:blank"}},
        in_page=False,
    )
    await poll_until_async(lambda: _picker(second) == ["page-b"], timeout_s=5)

    # Its own window: Chrome paints only a window's front tab, so a shared one would freeze.
    assert second_chrome.sent("Target.createTarget") == [{"url": "about:blank", "newWindow": True}]
    assert _attached_targets(second_chrome) == ["page-b"]
    assert _picker(first) == ["page-1"]
    assert read_state(state_file).tabs == {"session-a": ["page-1"], "session-b": ["page-b"]}
    # Another session's tab can't be picked.
    second.say(type="select_tab", id="page-1")
    await _settle()
    assert _attached_targets(second_chrome) == ["page-b"]
    await _finish(first, first_task)
    await _finish(second, second_task)


async def test_a_new_tab_that_cannot_be_recorded_is_closed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "state.json"
    chrome = _FakeChrome(created_id="orphan")
    viewer, task = await _start_owned(chrome, state_file, "session-a")
    # Another writer holds the state file's lock past the wait.
    monkeypatch.setattr(chrome_browser_state, "_LOCK_TIMEOUT_S", 0.1)
    held = FileLock(str(state_file) + ".lock")
    held.acquire()
    try:
        viewer.say(type="new_tab")

        # Unrecorded, it would be no session's to close.
        await poll_until_async(lambda: chrome.sent("Target.closeTarget"), timeout_s=5)
    finally:
        held.release()
    assert chrome.sent("Target.closeTarget") == [{"targetId": "orphan"}]
    assert _attached_targets(chrome) == ["page-1"]
    assert read_state(state_file).tabs == {"session-a": ["page-1"]}
    await _finish(viewer, task)


async def test_a_new_tab_another_session_claims_first_stays_theirs(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    chrome = _FakeChrome(targets=[])
    # Another session's viewer claims the first new tab before this session records it.
    _created_tabs_claimed_by(
        chrome, state_file, "session-b", ["created-1", "created-2"], {"created-1"}
    )
    viewer, task = await _start_owned(chrome, state_file, "session-a")

    assert _attached_targets(chrome) == ["created-2"]
    assert read_state(state_file).tabs == {"session-b": ["created-1"], "session-a": ["created-2"]}
    await _finish(viewer, task)


async def test_a_pop_up_belongs_to_the_session_whose_tab_opened_it(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-b": ["page-2"]}))
    owner_chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE])
    owner, owner_task = await _start_owned(owner_chrome, state_file, "session-a")
    other_chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE])
    other, other_task = await _start_owned(other_chrome, state_file, "session-b")
    pop_up = {
        "targetId": "pop-up",
        "type": "page",
        "title": "Sign in",
        "url": "https://example.com/sign-in",
        "openerId": "page-1",
    }

    # Both sessions' bridges see Chrome announce it; only the opener's takes it.
    other_chrome.emit("Target.targetCreated", {"targetInfo": pop_up}, in_page=False)
    owner_chrome.emit("Target.targetCreated", {"targetInfo": pop_up}, in_page=False)
    await poll_until_async(lambda: _picker(owner) == ["page-1", "pop-up"], timeout_s=5)

    await _settle()
    assert _picker(other) == ["page-2"]
    assert read_state(state_file).tabs == {
        "session-a": ["page-1", "pop-up"],
        "session-b": ["page-2"],
    }

    owner_chrome.emit("Target.targetDestroyed", {"targetId": "pop-up"}, in_page=False)
    await poll_until_async(
        lambda: read_state(state_file).tabs["session-a"] == ["page-1"], timeout_s=5
    )
    await _finish(owner, owner_task)
    await _finish(other, other_task)


async def test_a_pop_up_opened_while_no_viewer_watched_still_follows_its_opener(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-a": ["page-1"]}))
    pop_up = {**_OTHER_PAGE, "openerId": "page-1"}

    viewer, task = await _start_owned(_FakeChrome(targets=[_PAGE, pop_up]), state_file, "b")

    assert read_state(state_file).tabs == {"session-a": ["page-1", "page-2"], "b": ["created-1"]}
    await _finish(viewer, task)


_NESTED_POP_UPS = [
    {"targetId": "root", "type": "page"},
    {"targetId": "pop-up", "type": "page", "openerId": "root"},
    {"targetId": "nested", "type": "page", "openerId": "pop-up"},
]


@pytest.mark.parametrize(
    "targets", [_NESTED_POP_UPS, _NESTED_POP_UPS[::-1]], ids=["parent-first", "child-first"]
)
async def test_claim_follows_nested_pop_ups_in_any_listing_order(
    tmp_path: Path, targets: list[dict[str, Any]]
) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-a": ["root"]}))

    owned = await TabOwnership("b", state_file).claim(targets)

    assert owned == set()
    assert sorted(read_state(state_file).tabs["session-a"]) == ["nested", "pop-up", "root"]


async def test_claim_records_the_runner_and_leaves_closing_tabs_alone(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.closing_tabs.append("closing"))
    targets = [
        {"targetId": "closing", "type": "page"},
        # Opened from the closing tab, so it is closed with it.
        {"targetId": "pop-up", "type": "page", "openerId": "closing"},
        {"targetId": "free", "type": "page"},
    ]

    owned = await TabOwnership("a", state_file, runner_id="runner-1").claim(targets)

    state = read_state(state_file)
    assert owned == {"free"}
    assert state.closing_tabs == ["closing", "pop-up"]
    assert state.session_runners == {"a": "runner-1"}


async def test_claim_drops_tabs_an_earlier_chrome_had(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"a": ["gone", "page-1"]}))

    owned = await TabOwnership("a", state_file).claim([_PAGE], recorded_before={"gone", "page-1"})

    assert owned == {"page-1"}
    assert read_state(state_file).tabs == {"a": ["page-1"]}


async def test_a_session_opens_and_closes_only_its_own_tabs(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-b": ["page-2"]}))
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE], created_id="page-3")
    viewer, task = await _start_owned(chrome, state_file, "session-a")

    viewer.say(type="close_tab", id="page-2")
    viewer.say(type="new_tab")
    await poll_until_async(lambda: _picker(viewer) == ["page-1", "page-3"], timeout_s=5)

    assert chrome.sent("Target.closeTarget") == []
    assert chrome.sent("Target.createTarget") == [{"url": "about:blank", "newWindow": True}]
    assert read_state(state_file).tabs == {
        "session-b": ["page-2"],
        "session-a": ["page-1", "page-3"],
    }
    viewer.say(type="close_tab", id="page-1")
    await poll_until_async(lambda: chrome.sent("Target.closeTarget"), timeout_s=5)
    assert chrome.sent("Target.closeTarget") == [{"targetId": "page-1"}]
    chrome.emit("Target.targetDestroyed", {"targetId": "page-1"}, in_page=False)
    await poll_until_async(
        lambda: read_state(state_file).tabs.get("session-a") == ["page-3"], timeout_s=5
    )
    await _finish(viewer, task)


def _created_tabs_claimed_by(
    chrome: _FakeChrome,
    state_file: Path,
    session_id: str,
    created_ids: list[str],
    claimed: set[str],
) -> None:
    """Hand out *created_ids* as new tabs; another session's viewer claims *claimed* first."""
    created = iter(created_ids)
    answer = chrome._result

    def result(method: str) -> dict[str, Any]:
        if method != "Target.createTarget":
            return answer(method)
        target_id = next(created)
        if target_id in claimed:
            update_state(
                state_file, lambda state: state.tabs.setdefault(session_id, []).append(target_id)
            )
        return {"targetId": target_id}

    chrome._result = result  # type: ignore[method-assign]


async def test_a_new_tab_another_session_claims_never_gets_the_address(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-a": ["page-1"]}))
    chrome = _FakeChrome(targets=[_PAGE])
    viewer, task = await _start_owned(chrome, state_file, "session-a")
    _created_tabs_claimed_by(chrome, state_file, "session-b", ["taken-1", "mine"], {"taken-1"})

    viewer.say(type="new_tab", url="https://example.org/private")
    await poll_until_async(lambda: chrome.sent("Page.navigate"), timeout_s=5)

    assert chrome.sent("Target.createTarget") == [{"url": "about:blank", "newWindow": True}] * 2
    navigations = [c for c in chrome.commands if c["method"] == "Page.navigate"]
    # Sent only to the session attached to this session's own new tab.
    assert [c.get("sessionId") for c in navigations] == ["session-2"]
    assert _attached_targets(chrome) == ["page-1", "mine"]
    assert read_state(state_file).tabs == {
        "session-a": ["page-1", "mine"],
        "session-b": ["taken-1"],
    }
    await _finish(viewer, task)


async def test_losing_every_new_tab_while_attaching_ends_before_ready(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    chrome = _FakeChrome(targets=[])
    taken = [f"taken-{n}" for n in range(1, 4)]
    _created_tabs_claimed_by(chrome, state_file, "session-b", taken, set(taken))
    viewer, task = await _start(chrome, ownership=TabOwnership("session-a", state_file))

    with pytest.raises(ChromeBrowserError) as ended:
        await asyncio.wait_for(task, timeout=2)
    assert ended.value.close_code == WS_CLOSE_CHROME_BROWSER_UNREACHABLE
    assert viewer.of_type("ready") == []


async def test_losing_every_new_tab_to_other_sessions_keeps_the_stream(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-a": ["page-1"]}))
    chrome = _FakeChrome(targets=[_PAGE])
    viewer, task = await _start_owned(chrome, state_file, "session-a")
    taken = [f"taken-{n}" for n in range(1, 7)]
    _created_tabs_claimed_by(chrome, state_file, "session-b", taken, set(taken))

    # Closing the only tab needs a new one, as does opening one.
    viewer.say(type="close_tab", id="page-1")
    viewer.say(type="new_tab")
    await poll_until_async(lambda: len(viewer.of_type("notice")) == 2, timeout_s=5)
    chrome.emit("Page.screencastFrame", _screencast_frame())
    await poll_until_async(lambda: viewer.frames, timeout_s=5)

    assert not task.done()
    try_again = "The browser didn't accept that. Try again."
    assert viewer.of_type("notice") == [
        {
            "type": "notice",
            "message": try_again,
            "failed_tab_action": "close_tab",
            "tab_id": "page-1",
        },
        {"type": "notice", "message": try_again, "failed_tab_action": "new_tab"},
    ]
    assert chrome.sent("Target.closeTarget") == []
    assert viewer.of_type("state")[-1]["tab_id"] == "page-1"
    assert _picker(viewer) == ["page-1"]
    await _finish(viewer, task)


@pytest.mark.parametrize("first_report", ["answered", "timed_out"])
async def test_a_tab_recorded_elsewhere_shows_up_while_frames_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_report: str
) -> None:
    monkeypatch.setattr(chrome_browser, "_OWNERSHIP_SYNC_S", 0.05)
    monkeypatch.setattr(chrome_browser, "_COMMAND_TIMEOUT_S", 0.1)
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-a": ["page-1"]}))
    chrome = _FakeChrome(targets=[_PAGE])
    viewer, task = await _start_owned(chrome, state_file, "session-a")
    # A tab with no opener, as an agent opens one, that nothing has recorded yet.
    chrome.emit("Target.targetCreated", {"targetInfo": _OTHER_PAGE}, in_page=False)
    await _settle()
    assert _picker(viewer) == ["page-1"]

    async def stream_frames() -> None:
        # The event pump never goes quiet while a page streams.
        while True:
            chrome.emit("Page.screencastFrame", _screencast_frame())
            await asyncio.sleep(0.005)

    streaming = asyncio.create_task(stream_frames())
    if first_report == "timed_out":
        # The report after the tab is picked up times out; a later one must still send it.
        chrome.unanswered = {"Page.getNavigationHistory"}
    asked_before = len(chrome.sent("Page.getNavigationHistory"))
    update_state(state_file, lambda state: state.tabs["session-a"].append("page-2"))
    try:
        if first_report == "timed_out":
            # A second report is only tried once the first has timed out.
            async with _explained_report_wait(chrome):
                await poll_until_async(
                    lambda: len(chrome.sent("Page.getNavigationHistory")) >= asked_before + 2,
                    timeout_s=5,
                )
            assert _picker(viewer) == ["page-1"]
            chrome.unanswered = set()
        await poll_until_async(lambda: _picker(viewer) == ["page-1", "page-2"], timeout_s=5)
    finally:
        streaming.cancel()
    await _finish(viewer, task)


async def test_two_viewers_of_one_session_see_the_same_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chrome_browser, "_OWNERSHIP_SYNC_S", 0.05)
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-a": ["page-1"]}))
    first_chrome = _FakeChrome(targets=[_PAGE])
    first, first_task = await _start_owned(first_chrome, state_file, "session-a")
    # A tab with no opener, as an agent opens one, appears while nobody claims it.
    first_chrome.emit("Target.targetCreated", {"targetInfo": _OTHER_PAGE}, in_page=False)
    await _settle()
    assert _picker(first) == ["page-1"]

    # A second viewer of the same session attaches and claims it.
    second, second_task = await _start_owned(
        _FakeChrome(targets=[_PAGE, _OTHER_PAGE]), state_file, "session-a"
    )

    await poll_until_async(lambda: _picker(first) == ["page-1", "page-2"], timeout_s=5)
    assert _picker(second) == ["page-1", "page-2"]
    first.say(type="select_tab", id="page-2")
    await poll_until_async(lambda: _attached_targets(first_chrome)[-1] == "page-2", timeout_s=5)
    await _finish(first, first_task)
    await _finish(second, second_task)


async def test_a_tab_recorded_after_the_target_list_keeps_its_owner(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    chrome = _FakeChrome(targets=[])
    answer = chrome._result

    def result(method: str) -> dict[str, Any]:
        if method == "Target.getTargets":
            # Another viewer of the session records a new tab after this list was made.
            update_state(state_file, lambda state: state.tabs.update({"session-a": ["newer"]}))
        return answer(method)

    chrome._result = result  # type: ignore[method-assign]
    viewer, task = await _start_owned(chrome, state_file, "session-a")

    assert read_state(state_file).tabs == {"session-a": ["newer", "created-1"]}
    other_chrome = _FakeChrome(
        targets=[{"targetId": "newer", "type": "page", "url": "about:blank"}], created_id="b-1"
    )
    other, other_task = await _start_owned(other_chrome, state_file, "session-b")
    assert read_state(state_file).tabs == {
        "session-a": ["newer", "created-1"],
        "session-b": ["b-1"],
    }
    await _finish(viewer, task)
    await _finish(other, other_task)


async def test_a_session_s_tabs_from_an_earlier_chrome_are_dropped(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    update_state(state_file, lambda state: state.tabs.update({"session-a": ["gone"]}))
    chrome = _FakeChrome(targets=[])

    viewer, task = await _start_owned(chrome, state_file, "session-a")

    assert read_state(state_file).tabs == {"session-a": ["created-1"]}
    assert _attached_targets(chrome) == ["created-1"]
    await _finish(viewer, task)


async def test_without_a_state_file_every_tab_is_shown() -> None:
    chrome = _FakeChrome(targets=[_PAGE, _OTHER_PAGE])
    viewer, task = await _start(chrome)

    assert _picker(viewer) == ["page-1", "page-2"]
    await _finish(viewer, task)


_SIGN_IN_SETTING = ChromeBrowserProfileSetup(
    setup_start_url="https://sso.example.com/start",
    needs_setup_patterns=[r"https://sso\.example\.com/signin.*"],
)


def _history_at(url: str) -> dict[str, Any]:
    return {"currentIndex": 0, "entries": [{"id": 1, "url": url, "title": "Sign in"}]}


async def test_the_profile_status_follows_the_page() -> None:
    chrome = _FakeChrome()
    viewer, task = await _start(chrome, profile_setup=_SIGN_IN_SETTING)
    assert viewer.of_type("profile") == [{"type": "profile", "status": "ready"}]

    chrome.history = _history_at("https://sso.example.com/signin?next=1")
    chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()
    # Unchanged state is not sent again.
    chrome.emit("Page.navigatedWithinDocument", {})
    await _settle()
    # Back on a usable page, the overlay clears.
    chrome.history = _history_at("https://docs.example.com/home")
    chrome.emit("Page.frameNavigated", {"frame": {"id": "main-frame"}})
    await _settle()

    assert viewer.of_type("profile") == [
        {"type": "profile", "status": "ready"},
        {"type": "profile", "status": "needs_setup"},
        {"type": "profile", "status": "ready"},
    ]
    await _finish(viewer, task)


async def test_the_profile_status_picks_up_the_host_state_file_while_attached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chrome_browser, "_PROFILE_STATE_POLL_S", 0.01)
    state_file = tmp_path / "state.json"
    viewer, task = await _start(
        _FakeChrome(), profile_setup=_SIGN_IN_SETTING, state_file=state_file
    )

    write_state(
        state_file,
        ChromeBrowserState(
            setup=ChromeBrowserSetup(
                state=SETUP_RUNNING, started_by_session="conv_other", message="Finish signing in."
            )
        ),
    )
    for _ in range(100):
        if len(viewer.of_type("profile")) > 1:
            break
        await asyncio.sleep(0.01)

    assert viewer.of_type("profile")[-1] == {
        "type": "profile",
        "status": "setting_up",
        "message": "Finish signing in.",
        "started_by_session": "conv_other",
    }
    await _finish(viewer, task)


async def test_profile_logs_never_carry_the_page_url(caplog: pytest.LogCaptureFixture) -> None:
    chrome = _FakeChrome()
    chrome.history = _history_at("https://sso.example.com/signin?doc=quarterly-plan")
    with caplog.at_level("INFO", logger="omnigent.runner.chrome_browser"):
        viewer, task = await _start(chrome, profile_setup=_SIGN_IN_SETTING)
        await _finish(viewer, task)

    assert viewer.of_type("profile")[-1]["status"] == "needs_setup"
    assert "sso.example.com" not in caplog.text


_HIT = json.dumps(
    {
        "element": {"tag": "button", "text": "Save"},
        "rect": {"x": 10, "y": 20, "width": 80, "height": 24},
        "key": "e1",
    }
)


_COMPONENTS = json.dumps({"components": ["SaveButton", "Toolbar"]})


class _DesignPage:
    """Runtime.evaluate as the shown page's worlds answer the design tools' scripts."""

    def __init__(self, answer: str = _HIT) -> None:
        self.answer = answer
        # Contexts whose document is gone; Chrome refuses expressions in them.
        self.gone: set[int] = set()
        self.loaded: set[int] = set()
        # What ran in the page's own world (no context).
        self.main_world: list[str] = []

    def __call__(self, params: dict[str, Any]) -> dict[str, Any]:
        context, expression = params.get("contextId"), params["expression"]
        if context is None:
            self.main_world.append(expression)
            return {"result": {"type": "undefined"}}
        if context in self.gone:
            return {"error": {"message": "Cannot find context with specified id"}}
        if "globalThis.__omnigentDesignScripts =" in expression:
            self.loaded.add(context)
            return {"result": {"type": "undefined"}}
        if expression == "__omnigentDesignScripts.componentProbe":
            return {"result": {"type": "string", "value": "/* probe */"}}
        if expression.startswith("__omnigentDesignScripts."):
            assert context in self.loaded, "built before the builders were loaded"
            return {"result": {"type": "string", "value": f"/* built */ {expression}"}}
        assert expression.startswith("/* built */"), expression
        if "components(" in expression:
            return {"result": {"type": "string", "value": _COMPONENTS}}
        return {"result": {"type": "string", "value": self.answer}}


def _hit_with_key(key: str) -> str:
    return json.dumps({**json.loads(_HIT), "key": key}, separators=(",", ":"))


def _evaluations(chrome: _FakeChrome) -> list[tuple[int | None, str]]:
    return [
        (call.get("contextId"), call["expression"]) for call in chrome.sent("Runtime.evaluate")
    ]


async def _design_results(viewer: _FakeViewer, count: int) -> list[dict[str, Any]]:
    await poll_until_async(lambda: len(viewer.of_type("design_result")) >= count, timeout_s=2)
    return viewer.of_type("design_result")


async def test_a_hit_test_runs_the_desktops_script_in_an_isolated_world_of_the_shown_tab() -> None:
    chrome = _FakeChrome()
    chrome.evaluate = page = _DesignPage()
    viewer, task = await _start(chrome)

    viewer.say(type="design", id="d1", op="hit_test", x=12, y=34.5)
    viewer.say(type="design", id="d2", op="hit_test", x=1, y=2)
    results = await _design_results(viewer, 2)

    # Its key is the document's: another document's e1 is another element.
    assert results == [
        {"type": "design_result", "id": "d1", "result": _hit_with_key("1-e1")},
        {"type": "design_result", "id": "d2", "result": _hit_with_key("1-e1")},
    ]
    # One world for the document, with the builders loaded once; every script runs in it.
    assert chrome.sent("Page.createIsolatedWorld") == [
        {"frameId": "main-frame", "worldName": "omnigent-design-tools"}
    ]
    assert page.loaded == {101}
    built = [expression for _context, expression in _evaluations(chrome)[1:]]
    assert built[0] == "__omnigentDesignScripts.hitTest(12.0, 34.5)"
    assert {context for context, _expression in _evaluations(chrome)} == {101}
    # Chrome itself stops a script still running at the deadline.
    assert {call["timeout"] for call in chrome.sent("Runtime.evaluate")} == {2000}
    await _finish(viewer, task)


async def test_a_navigation_takes_the_design_world_and_its_keys_with_it() -> None:
    chrome = _FakeChrome()
    chrome.evaluate = page = _DesignPage()
    viewer, task = await _start(chrome)
    viewer.say(type="design", id="d1", op="hit_test", x=1, y=2)
    await _design_results(viewer, 1)

    chrome.navigate()
    await _settle()
    viewer.say(type="design", id="d2", op="hit_test", x=1, y=2)
    await _design_results(viewer, 2)

    assert len(chrome.sent("Page.createIsolatedWorld")) == 2
    assert page.loaded == {101, 102}
    assert viewer.of_type("design_result")[-1]["result"] == _hit_with_key("2-e1")
    await _finish(viewer, task)


async def test_a_design_world_chrome_dropped_is_made_again_once() -> None:
    chrome = _FakeChrome()
    chrome.evaluate = page = _DesignPage()
    viewer, task = await _start(chrome)
    viewer.say(type="design", id="d1", op="hit_test", x=1, y=2)
    await _design_results(viewer, 1)

    # The document went without a navigation event reaching the runner first.
    page.gone.add(101)
    viewer.say(type="design", id="d2", op="hit_test", x=1, y=2)
    results = await _design_results(viewer, 2)

    assert results[-1] == {"type": "design_result", "id": "d2", "result": _hit_with_key("2-e1")}
    assert len(chrome.sent("Page.createIsolatedWorld")) == 2
    await _finish(viewer, task)


@pytest.mark.parametrize(
    ("request_fields", "error"),
    [
        ({"op": "hit_test", "x": "1", "y": 2}, "That isn't a point on the page."),
        ({"op": "hit_test", "x": 1, "y": float("inf")}, "That isn't a point on the page."),
        ({"op": "hit_test", "x": True, "y": 2}, "That isn't a point on the page."),
        ({"op": "run_script", "x": 1, "y": 2}, "This runner doesn't know that design operation."),
    ],
)
async def test_a_design_request_the_runner_cant_do_says_why(
    request_fields: dict[str, Any], error: str
) -> None:
    chrome = _FakeChrome()
    chrome.evaluate = _DesignPage()
    viewer, task = await _start(chrome)

    viewer.say(type="design", id="d1", **request_fields)
    # No usable id: nothing can be answered.
    viewer.say(type="design", id="not an id", op="hit_test", x=1, y=2)
    results = await _design_results(viewer, 1)
    await _settle()

    assert results == [{"type": "design_result", "id": "d1", "error": error}]
    assert chrome.sent("Runtime.evaluate") == []
    await _finish(viewer, task)


async def test_a_page_answer_too_large_to_be_a_hit_isnt_passed_on() -> None:
    chrome = _FakeChrome()
    chrome.evaluate = _DesignPage(answer="x" * (16 * 1024 + 1))
    viewer, task = await _start(chrome)

    viewer.say(type="design", id="d1", op="hit_test", x=1, y=2)

    assert await _design_results(viewer, 1) == [
        {"type": "design_result", "id": "d1", "error": "The page's answer wasn't usable."}
    ]
    await _finish(viewer, task)


async def test_a_stuck_page_answers_its_design_requests_late_without_holding_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chrome_browser, "_DESIGN_DEADLINE_S", 0.2)
    chrome = _FakeChrome()
    # Paused at a breakpoint: nothing it's asked to evaluate answers.
    chrome.unanswered = {"Runtime.evaluate"}
    viewer, task = await _start(chrome)

    for index in range(5):
        viewer.say(type="design", id=f"d{index}", op="hit_test", x=1, y=2)
    viewer.say(type="mouse", event="move", x=5, y=6, button="none")
    await poll_until_async(lambda: chrome.sent("Input.dispatchMouseEvent"), timeout_s=2)
    results = await _design_results(viewer, 5)

    # Past the few that may run at once, a request is refused rather than queued.
    assert results[0] == {
        "type": "design_result",
        "id": "d4",
        "error": "Too many requests at once.",
    }
    assert sorted(result["id"] for result in results[1:]) == ["d0", "d1", "d2", "d3"]
    assert {result.get("error") for result in results[1:]} == {"The page didn't answer in time."}
    await _finish(viewer, task)


async def test_component_names_come_from_the_pages_own_world_once_it_is_asked() -> None:
    chrome = _FakeChrome()
    chrome.evaluate = page = _DesignPage()
    viewer, task = await _start(chrome)
    viewer.say(type="design", id="d1", op="hit_test", x=1, y=2)
    await _design_results(viewer, 1)
    # Hovering alone adds nothing to the page's own world.
    assert page.main_world == []

    viewer.say(type="design", id="d2", op="react", key="1-e1")
    viewer.say(type="design", id="d3", op="react", key="1-e1")
    results = await _design_results(viewer, 3)

    assert results[1:] == [
        {"type": "design_result", "id": "d2", "result": _COMPONENTS},
        {"type": "design_result", "id": "d3", "result": _COMPONENTS},
    ]
    # The listener goes into the page's own world once per document; the lookups run in the
    # tools' world, for the element the world keyed.
    assert page.main_world == ["/* probe */"]
    assert '__omnigentDesignScripts.components("e1")' in [
        expression for _context, expression in _evaluations(chrome)
    ]
    await _finish(viewer, task)


@pytest.mark.parametrize("key", ["2-e1", "e1", "1-e1; alert(1)", "1-x1", 7])
async def test_component_names_are_only_for_an_element_of_the_document_shown(key: object) -> None:
    chrome = _FakeChrome()
    chrome.evaluate = page = _DesignPage()
    viewer, task = await _start(chrome)
    viewer.say(type="design", id="d1", op="hit_test", x=1, y=2)
    await _design_results(viewer, 1)

    viewer.say(type="design", id="d2", op="react", key=key)
    result = (await _design_results(viewer, 2))[-1]

    if isinstance(key, str):
        assert result == {"type": "design_result", "id": "d2", "result": "null"}
    else:
        assert result["error"] == "That isn't an element on the page."
    assert page.main_world == []
    await _finish(viewer, task)


async def test_a_navigation_leaves_the_last_documents_keys_naming_nothing() -> None:
    chrome = _FakeChrome()
    chrome.evaluate = page = _DesignPage()
    viewer, task = await _start(chrome)
    viewer.say(type="design", id="d1", op="hit_test", x=1, y=2)
    await _design_results(viewer, 1)

    chrome.navigate()
    await _settle()
    viewer.say(type="design", id="d2", op="react", key="1-e1")

    assert (await _design_results(viewer, 2))[-1]["result"] == "null"
    assert page.main_world == []
    await _finish(viewer, task)
