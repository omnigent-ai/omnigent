"""Run the agent's ``browser_*`` tools in its session's tabs of the host-owned Chrome.

``chrome_browser_agent_routing`` decides when they run here instead of in the
desktop app. The page scripts are
the desktop's own (packaged unchanged, built in an isolated world of the tab) and
the input around them ports its handlers, so results and refusals match. A
session's actions run one at a time, and the agent is never shown a page that
reached a non-public address (see ``chrome_browser_agent_watch``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import json
import logging
import os
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from importlib.resources import files
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

import websockets.exceptions

from omnigent.runner.chrome_browser import (
    CdpCommandError,
    CdpConnection,
    ChromeBrowserError,
    TabOwnership,
    agent_driving_tab,
    attach_to_tab,
    configured_cdp_url,
    configured_state_file,
    connect_cdp,
    create_session_tab,
    is_viewable_tab,
    release_viewer_input,
    resolve_browser_websocket_url,
    shown_tab,
    validate_cdp_url,
)
from omnigent.runner.chrome_browser_agent_input import (
    INPUT_ACTIONS,
    BrowserActionError,
    PageScriptError,
    page_originated,
)
from omnigent.runner.chrome_browser_agent_watch import (
    TabWatch,
    WatchesStopped,
    ensure_tab_watch,
    has_tab_watches,
    response_error,
    trim_tab_watches,
    watch_generation,
)
from omnigent.runner.chrome_browser_state import (
    SETUP_RUNNING,
    host_chrome_turned_off,
    read_state,
)
from omnigent.runner.identity import RUNNER_ID_ENV_VAR
from omnigent.tools.browser_agent_tools import BrowserAgentToolsMode
from omnigent.tools.builtins.browser import BROWSER_TOOL_NAMES

_logger = logging.getLogger(__name__)

# An action's time; the desktop app gives its actions the same by default.
_ACTION_DEADLINE_S: Final[float] = 20.0
# How long a navigation waits for its page to load; a slower page is reported as loading.
_LOAD_WAIT_S: Final[float] = 15.0
# A click handler can open a file picker a moment after the click.
_FILE_CHOOSER_SETTLE_S: Final[float] = 0.15
# How long releasing what a failed action left held may take.
_CLEANUP_WAIT_S: Final[float] = 0.5
_PIN_GROUP: Final[str] = "omnigent-agent-targets"
# A marker the action's own event pump answers once it has judged everything before it.
_SETTLED: Final[str] = "omnigent.settled"
# Where the host records its Chrome's process id, beside the state file.
_HOST_CHROME_PID_FILE: Final[str] = "chrome.pid"
_BUILDER_WORLD: Final[str] = "omnigent-agent-page-scripts"
_BUILDER_GLOBAL: Final[str] = "__omnigentPageScripts"
# What the protocol says when a pinned node's page (its execution context) is gone.
_GONE_OBJECT: Final[re.Pattern[str]] = re.compile(
    r"Could not find object|Cannot find context|context was destroyed|Inspected target navigated",
    re.IGNORECASE,
)
_LOADED_EVENTS: Final[frozenset[str]] = frozenset(
    {"Page.loadEventFired", "Page.navigatedWithinDocument"}
)
# The action only listens to children: the tab's watch pauses each one until its
# guard is in place, and resumes it.
_AUTO_ATTACH: Final[Mapping[str, Any]] = {
    "autoAttach": True,
    "waitForDebuggerOnStart": False,
    "flatten": True,
}
# Actions that leave the page shown, judging where they go instead of what it is.
_LEAVING_ACTIONS: Final[frozenset[str]] = frozenset(
    {"navigate", "go_back", "go_forward", "reload"}
)

# The desktop app's messages, so the agent hears the same thing in either browser.
_EXPIRED_ERROR: Final[str] = "browser action expired before the page ran it"
_PAGE_TIMEOUT_ERROR: Final[str] = (
    "the page didn't respond before the action's time ran out. It may be paused at a "
    "breakpoint in DevTools; resume it and try again."
)
_STALE_PAGE_ERROR: Final[str] = (
    "the page changed (it navigated) before the action could run; take a new snapshot and "
    "try again"
)
_NAVIGATED_MID_ACTION_ERROR: Final[str] = (
    "the page navigated partway through the action, so the rest of it wasn't sent; take a "
    "new snapshot to see where it is"
)
_FILE_CHOOSER_ERROR: Final[str] = (
    "the click opened a file picker, which was cancelled: uploading files isn't supported"
)
_WATCH_ENDED_ERROR: Final[str] = (
    "the runner stopped guarding this tab (host Chrome turned off, or its connection "
    "dropped), so nothing more was sent; try again"
)
_HISTORY_TIMEOUT_ERROR: Final[str] = (
    "the page didn't respond in time, so the tab wasn't moved; take a snapshot to see where it is"
)
# A blank tab's markup, before anything (an opener, say) writes into it.
_EMPTY_DOCUMENT_JS: Final[str] = (
    "document.documentElement.outerHTML === '<html><head></head><body></body></html>'"
)
_DROP_SNAPSHOT_JS: Final[str] = (
    "(() => { delete window.__omni_refs__; delete window.__omni_snapshot_id__; })()"
)

# The desktop builders' imports, which the loader supplies; a new one needs the loader updated.
_BUILDER_IMPORTS: Final[Mapping[str, tuple[str, ...]]] = {
    "browserActionScript.mjs": (),
    "agentActionScripts.mjs": (
        'import { randomBytes } from "node:crypto";',
        'import { findElJs, jsNumber, jsString } from "./browserActionScript.mjs";',
    ),
}

_SWITCH_OFF: Final[str] = "the advanced browser tools for agents are switched off"
# How far, as a share of the page's CSS width, a capture's width may be off before it's retaken.
_SCREENSHOT_SCALE_SLACK: Final[float] = 0.05
_TURNED_OFF_ERROR: Final[str] = "the host turned its Chrome browser off in Settings"
_STOPPED_ERROR: Final[str] = "host Chrome was turned off for agents; try again"

# Per session, the tab the agent acted in last, for when no viewer is attached.
_agent_tabs: dict[str, str] = {}
# Per tab, the clip scale that gives its screenshots at CSS pixels.
_capture_scales: dict[str, float] = {}
# Per session, the lock its actions take, so one's input can't land amid another's.
_session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _mode_error(
    tool_name: str, args: Mapping[str, Any], mode: BrowserAgentToolsMode
) -> str | None:
    """Why the session's mode refuses this call, before anything reaches Chrome."""
    if mode != "trusted":
        return None
    if tool_name not in BROWSER_TOOL_NAMES:
        return f"{tool_name} isn't available in this session: {_SWITCH_OFF}"
    if tool_name == "browser_click" and ("button" in args or "double_click" in args):
        return (
            "browser_click's button and double_click aren't available in this session: "
            f"{_SWITCH_OFF}"
        )
    return None


def _module_body(name: str) -> str:
    source = files("omnigent.resources.chrome_browser").joinpath(name).read_text()
    lines = source.splitlines()
    imports = tuple(line for line in lines if line.startswith("import "))
    if imports != _BUILDER_IMPORTS[name]:
        raise RuntimeError(f"{name} changed its imports; update the host Chrome loader")
    body = "\n".join(line for line in lines if not line.startswith("import "))
    return re.sub(r"^export (?=function |const )", "", body, flags=re.MULTILINE)


@functools.cache
def page_script_builders_js() -> str:
    """
    The desktop's two page-script builder modules as one script for an isolated world.

    It defines ``__omnigentPageScripts.browser`` (``buildBrowserActionScript``) and
    ``.agent`` (``buildAgentActionScript``). The modules' imports are supplied here:
    each other's exports, and ``randomBytes`` from the page's ``crypto``.
    """
    return (
        "(() => {\n"
        "const randomBytes = (size) => ({ toString: () => Array.from("
        "crypto.getRandomValues(new Uint8Array(size)), "
        "(byte) => byte.toString(16).padStart(2, '0')).join('') });\n"
        "const { jsString, jsNumber, findElJs, buildBrowserActionScript } = (() => {\n"
        '"use strict";\n'
        f"{_module_body('browserActionScript.mjs')}\n"
        "return { jsString, jsNumber, findElJs, buildBrowserActionScript };\n"
        "})();\n"
        "const { buildAgentActionScript } = (() => {\n"
        '"use strict";\n'
        f"{_module_body('agentActionScripts.mjs')}\n"
        "return { buildAgentActionScript };\n"
        "})();\n"
        f"globalThis.{_BUILDER_GLOBAL} = "
        "{ browser: buildBrowserActionScript, agent: buildAgentActionScript };\n"
        "})()"
    )


def _evaluation_error(details: Mapping[str, Any]) -> str:
    """The page error's message: ``Error: message\\n at ...`` becomes ``message``."""
    exception = details.get("exception")
    description = exception.get("description") if isinstance(exception, Mapping) else None
    message = str(description or details.get("text") or "the page script failed")
    return re.sub(r"^[A-Za-z]*Error: ", "", message.split("\n", 1)[0])


def _input_role(method: str, params: Mapping[str, Any]) -> Literal["release", "prepare", "act"]:
    """How an input relates to the action: a release, a lead-up that changes nothing, or input."""
    event_type = params.get("type")
    if event_type in {"keyUp", "mouseReleased"}:
        return "release"
    moving = method == "Input.dispatchMouseEvent" and event_type == "mouseMoved"
    if moving and not params.get("buttons"):
        return "prepare"
    modifier = params.get("key") in {"Shift", "Control", "Alt", "Meta"}
    if method == "Input.dispatchKeyEvent" and modifier:
        return "prepare"
    return "act"


def _restored_from_cache(event: Mapping[str, Any]) -> bool:
    """A page the back-forward cache restored, which fires no load event."""
    frame = event.get("params", {}).get("frame", {})
    return (
        event.get("method") == "Page.frameNavigated"
        and not frame.get("parentId")
        and event.get("params", {}).get("type") == "BackForwardCacheRestore"
    )


def _held_key(method: str, params: Mapping[str, Any]) -> str | None:
    """Which key or button an input presses or releases, if any."""
    event_type = params.get("type")
    if method == "Input.dispatchKeyEvent" and event_type in {"keyDown", "rawKeyDown", "keyUp"}:
        return f"key:{params.get('code') or params.get('key')}"
    pressing = event_type in {"mousePressed", "mouseReleased"}
    if method == "Input.dispatchMouseEvent" and pressing and params.get("button") != "none":
        return f"mouse:{params.get('button')}"
    return None


def _release_for(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """The input that releases what *params* presses."""
    if method == "Input.dispatchKeyEvent":
        return {
            "type": "keyUp",
            "key": params.get("key"),
            "code": params.get("code"),
            "windowsVirtualKeyCode": params.get("windowsVirtualKeyCode"),
            "modifiers": 0,
        }
    return {
        "type": "mouseReleased",
        "x": params.get("x"),
        "y": params.get("y"),
        "button": params.get("button"),
        "clickCount": 1,
    }


class _AgentTab:
    """One action's DevTools session on the agent's tab."""

    def __init__(
        self,
        cdp: CdpConnection,
        session_id: str,
        target_id: str,
        *,
        deadline: float,
        watch: TabWatch,
    ) -> None:
        # The tab's watch, which holds every request it makes to the policy.
        self.watch = watch
        self.cdp = cdp
        self.session_id = session_id
        self.target_id = target_id
        self.file_chooser_opened = False
        self._deadline = deadline
        self._events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        # Sessions of the page's own targets (cross-site frames, workers), vetted too.
        self._children: set[str] = set()
        # Why a response or WebSocket the tab got during the action may not reach the agent.
        self.connection_error: str | None = None
        self._websocket_checks: set[asyncio.Task[None]] = set()
        self._pump: asyncio.Task[None] | None = None
        # Child attachments under way.
        self._vetting: set[asyncio.Task[None]] = set()
        self._builder_context: int | None = None
        self._main_frame_id: str | None = None
        self._start_loader_id: str | None = None
        self._navigated = False
        self._input_sent = False
        self._pinned = False
        # Keys and buttons pressed and not yet released, with the input that releases each.
        self._held: dict[str, tuple[str, dict[str, Any]]] = {}

    async def command(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self.cdp.command(method, params, session_id=self.session_id)

    async def open(self) -> None:
        """Start watching the page, vetting its requests and intercepting file pickers."""
        self._pump = asyncio.create_task(self._pump_events())
        await self.command("Page.enable")
        frame = (await self.command("Page.getFrameTree")).get("frameTree", {}).get("frame", {})
        self._main_frame_id = frame.get("id")
        self._start_loader_id = frame.get("loaderId")
        await self.command("Page.setInterceptFileChooserDialog", {"enabled": True})
        # Fetched afresh while the agent acts, so the watch sees where each response came from.
        await self.command("Network.enable")
        await self.command("Network.setCacheDisabled", {"cacheDisabled": True})
        await self.command("Network.setBypassServiceWorker", {"bypass": True})
        # Cross-site frames and workers are targets of their own: attached paused, so
        # their responses are judged from the first (the watch holds their requests).
        await self.command("Target.setAutoAttach", _AUTO_ATTACH)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._vetting.add(task)
        task.add_done_callback(self._vetting.discard)

    async def _attach_child(self, child_session_id: str) -> None:
        """Judge a frame's or worker's responses too, then let it run."""
        self._children.add(child_session_id)
        for method, params in (
            ("Network.enable", None),
            ("Target.setAutoAttach", _AUTO_ATTACH),
        ):
            try:
                await self.cdp.command(method, params, session_id=child_session_id)
            except (CdpCommandError, TimeoutError) as exc:
                # Without its responses the action can't judge the frame: fail closed.
                if self.connection_error is None:
                    self.connection_error = f"a frame or worker couldn't be observed ({exc})"
                return

    async def close(self) -> None:
        """Release what the action left held and stop watching the page."""
        undo = [self.command(method, params) for method, params in reversed(self._held.values())]
        if self._pinned:
            undo.append(self.command("Runtime.releaseObjectGroup", {"objectGroup": _PIN_GROUP}))
        if undo:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*undo, return_exceptions=True), timeout=_CLEANUP_WAIT_S
                )
        for task in (self._pump, *self._vetting, *self._websocket_checks):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    def driving(self) -> contextlib.AbstractContextManager[None]:
        """Hold back the viewer's input to this tab while the agent's input goes in."""
        return agent_driving_tab(self.target_id)

    async def _pump_events(self) -> None:
        while True:
            event = await self.cdp.events.get()
            if event is None:
                self._events.put_nowait(None)
                return
            if event.get("method") == _SETTLED:
                event["params"]["settled"].set()
                continue
            event_session = event.get("sessionId")
            if event_session != self.session_id and event_session not in self._children:
                continue
            method = event.get("method")
            params = event.get("params", {})
            if method == "Target.attachedToTarget" and params.get("sessionId"):
                self._spawn(self._attach_child(str(params["sessionId"])))
                continue
            if method == "Network.responseReceived":
                self._judge_response(params)
                continue
            if method == "Network.webSocketCreated":
                task = asyncio.create_task(self._judge_websocket(str(params.get("url", ""))))
                self._websocket_checks.add(task)
                task.add_done_callback(self._websocket_checks.discard)
                continue
            if event_session != self.session_id:
                continue
            if method == "Page.fileChooserOpened":
                self.file_chooser_opened = True
            elif method == "Page.frameNavigated" and not params.get("frame", {}).get("parentId"):
                self._navigated = True
            self._events.put_nowait(event)

    async def navigation_error(self, url: str) -> str | None:
        """Why the agent may not open *url*: the policy, and Chrome's own DevTools port."""
        return await self.watch.navigation_error(url)

    @property
    def blocked_document_error(self) -> str | None:
        """Why the policy stopped the tab's main document during this action, if it did."""
        return self.watch.blocked_document_error

    def _judge_response(self, params: Mapping[str, Any]) -> None:
        """Judge where Chrome actually connected for a response, in order with the capture."""
        error = response_error(params.get("response", {}))
        if error is not None and self.connection_error is None:
            self.connection_error = error

    async def _judge_websocket(self, url: str) -> None:
        error = await self.watch.websocket_error(url)
        if error is not None and self.connection_error is None:
            self.connection_error = error

    async def settle(self) -> None:
        """
        Judge everything Chrome sent before now, before the action's result goes out.

        Chrome sends a command's answer after the events it emitted first, and the
        reader queues them in that order, so a marker queued now is reached only
        once those events were judged. A WebSocket check still pending refuses.
        """
        settled = asyncio.Event()
        self.cdp.events.put_nowait({"method": _SETTLED, "params": {"settled": settled}})
        await asyncio.wait_for(settled.wait(), timeout=_CLEANUP_WAIT_S)
        if self._websocket_checks:
            await asyncio.wait(set(self._websocket_checks), timeout=_CLEANUP_WAIT_S)
        if self._websocket_checks and self.connection_error is None:
            self.connection_error = "the page opened a WebSocket the runner is still checking"

    def _changed_error(self) -> str:
        return _NAVIGATED_MID_ACTION_ERROR if self._input_sent else _STALE_PAGE_ERROR

    def require_guard(self) -> None:
        """Right before navigating: only while the watch still holds the tab's requests."""
        if self.watch.ended:
            raise BrowserActionError(_WATCH_ENDED_ERROR)
        if time.monotonic() >= self._deadline:
            raise BrowserActionError(_PAGE_TIMEOUT_ERROR)

    def _live(self) -> None:
        if self.watch.ended:
            # Without the watch nothing holds the tab's requests to the policy.
            raise BrowserActionError(_WATCH_ENDED_ERROR)
        if time.monotonic() >= self._deadline:
            raise BrowserActionError(_PAGE_TIMEOUT_ERROR)
        if self._navigated:
            raise BrowserActionError(self._changed_error())

    async def _check_document(self) -> None:
        frame = (await self.command("Page.getFrameTree")).get("frameTree", {}).get("frame", {})
        if frame.get("loaderId") != self._start_loader_id:
            raise BrowserActionError(self._changed_error())

    async def verify_document(self) -> None:
        """Check the page is still the one the action started on."""
        self._live()
        await self._check_document()
        self._live()

    async def evaluate(
        self,
        expression: str,
        *,
        context_id: int | None = None,
        by_value: bool = True,
        object_group: str | None = None,
    ) -> dict[str, Any]:
        """Run *expression*; a thrown error becomes the action's error."""
        params: dict[str, Any] = {
            "expression": expression,
            "returnByValue": by_value,
            "awaitPromise": True,
        }
        if context_id is not None:
            params["contextId"] = context_id
        if object_group is not None:
            params["objectGroup"] = object_group
        result = await self.command("Runtime.evaluate", params)
        details = result.get("exceptionDetails")
        if isinstance(details, Mapping):
            raise PageScriptError(_evaluation_error(details))
        return result.get("result", {})

    async def _isolated_world(self) -> int:
        """The tab's isolated world, out of the page's reach, with the desktop's builders."""
        if self._builder_context is None:
            world = await self.command(
                "Page.createIsolatedWorld",
                {"frameId": self._main_frame_id, "worldName": _BUILDER_WORLD},
            )
            context_id = int(world["executionContextId"])
            await self.evaluate(page_script_builders_js(), context_id=context_id)
            self._builder_context = context_id
        return self._builder_context

    async def is_blank(self) -> bool:
        """Whether the document holds nothing: judged where the page can't fake it."""
        try:
            result = await self.evaluate(
                _EMPTY_DOCUMENT_JS, context_id=await self._isolated_world()
            )
        except CdpCommandError as exc:
            if not _GONE_OBJECT.search(str(exc)):
                raise
            # The document was replaced since the world was made: make one in the new one.
            frame = (await self.command("Page.getFrameTree")).get("frameTree", {}).get("frame", {})
            self._main_frame_id = frame.get("id", self._main_frame_id)
            self._builder_context = None
            result = await self.evaluate(
                _EMPTY_DOCUMENT_JS, context_id=await self._isolated_world()
            )
        return result.get("value") is True

    async def build(
        self,
        kind: Literal["browser", "agent"],
        action: str,
        args: Mapping[str, Any],
    ) -> str:
        """A page script from the desktop's builders, which also check its arguments."""
        await self._isolated_world()
        built = await self.evaluate(
            f"{_BUILDER_GLOBAL}.{kind}({json.dumps(action)}, {json.dumps(dict(args))})",
            context_id=self._builder_context,
        )
        return str(built.get("value", ""))

    def _live_js(self) -> str:
        """In-page: stop at the action's deadline, as the desktop's ``omnigentLive`` does."""
        deadline_ms = int((time.time() + max(0.0, self._deadline - time.monotonic())) * 1000)
        return (
            f"const omnigentLive = () => {{ if (Date.now() > {deadline_ms}) "
            f"throw new Error({json.dumps(_EXPIRED_ERROR)}); }}; omnigentLive(); "
        )

    async def run_script(self, script: str) -> Any:
        """Run a page script in the page, stopping it past the action's time."""
        self._live()
        result = await self.evaluate(f"(async () => {{ {self._live_js()}return {script}; }})()")
        return result.get("value")

    async def pin(self, target: Mapping[str, Any]) -> str:
        """Resolve a ref or selector to its node once, for every later step of the action."""
        self._live()
        script = await self.build("agent", "pin", target)
        result = await self.evaluate(script, by_value=False, object_group=_PIN_GROUP)
        object_id = result.get("objectId")
        if not object_id:
            raise BrowserActionError("the target isn't an element")
        self._pinned = True
        return str(object_id)

    async def page(self, action: str, args: Mapping[str, Any], *, node: str | None = None) -> Any:
        """Run one of the desktop's agent page scripts and parse its JSON answer."""
        self._live()
        if node is None:
            raw = await self.run_script(await self.build("agent", action, args))
        else:
            script = await self.build("agent", action, {**args, "pinned": True})
            try:
                result = await self.command(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": node,
                        "functionDeclaration": (
                            f"async function () {{ {self._live_js()}return {script}; }}"
                        ),
                        "awaitPromise": True,
                        "returnByValue": True,
                    },
                )
            except CdpCommandError as exc:
                if _GONE_OBJECT.search(str(exc)):
                    raise BrowserActionError(self._changed_error()) from exc
                raise
            details = result.get("exceptionDetails")
            if isinstance(details, Mapping):
                raise PageScriptError(_evaluation_error(details))
            raw = result.get("result", {}).get("value")
        return json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else raw

    async def send_input(
        self, method: str, params: Mapping[str, Any], *, document_verified: bool = False
    ) -> None:
        """Send input; anything but a release is refused once the page navigated away."""
        role = _input_role(method, params)
        if role == "prepare":
            self._live()
        elif role == "act":
            self._live()
            if not document_verified:
                await self._check_document()
            self._live()
            self._input_sent = True
        pressed = _held_key(method, params)
        if pressed is not None and role != "release":
            self._held[pressed] = (method, _release_for(method, params))
        await self.command(method, params)
        if pressed is not None and role == "release":
            self._held.pop(pressed, None)

    def forget_events(self) -> None:
        """Drop page events seen so far, so a wait sees only what comes next."""
        while not self._events.empty():
            if self._events.get_nowait() is None:
                raise ConnectionError("DevTools connection closed")

    async def wait_until_loaded(self) -> bool:
        """Wait for the page to finish loading; ``False`` when it is still loading."""
        deadline = time.monotonic() + _LOAD_WAIT_S
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                event = await asyncio.wait_for(self._events.get(), timeout=remaining)
            except TimeoutError:
                return False
            if event is None:
                raise ConnectionError("DevTools connection closed")
            if event.get("method") in _LOADED_EVENTS or _restored_from_cache(event):
                return True
        return False

    async def where(self) -> dict[str, str]:
        """The page's address and title."""
        expression = "JSON.stringify({url: location.href, title: document.title})"
        value = (await self.evaluate(expression)).get("value")
        return json.loads(value) if isinstance(value, str) else {}


_Action = Callable[[_AgentTab, Mapping[str, Any]], Awaitable[dict[str, Any]]]


def _no_args(args: Mapping[str, Any]) -> None:
    if args:
        raise BrowserActionError("Unsupported browser action argument")


async def _navigate(tab: _AgentTab, args: Mapping[str, Any]) -> dict[str, Any]:
    url = args.get("url")
    if not isinstance(url, str) or not url:
        raise BrowserActionError("url is required")
    error = await tab.navigation_error(url)
    if error is not None:
        raise BrowserActionError(error)
    tab.forget_events()
    with tab.driving():
        # The viewer's held keys and buttons would otherwise outlast their input.
        await release_viewer_input(tab.target_id)
        # The policy check can take a while (DNS); the guard may have gone meanwhile.
        tab.require_guard()
        started = await tab.command("Page.navigate", {"url": url})
    if started.get("errorText"):
        if tab.blocked_document_error is not None:
            raise BrowserActionError(
                f"the page redirected to a blocked address: {tab.blocked_document_error}"
            )
        raise BrowserActionError(f"navigation to {url} failed: {started['errorText']}")
    loaded = await tab.wait_until_loaded()
    data: dict[str, Any] = await tab.where()
    # The desktop app's field; the page may have redirected since.
    data["final_url"] = data.get("url", url)
    if not loaded:
        data["loading"] = True
    return {"ok": True, "data": data}


async def _snapshot(tab: _AgentTab, args: Mapping[str, Any]) -> dict[str, Any]:
    _no_args(args)
    value = await tab.run_script(await tab.build("browser", "snapshot", {}))
    try:
        return {"ok": True, "data": json.loads(value)}
    except (TypeError, ValueError) as exc:
        raise BrowserActionError(f"snapshot parse failed: {exc}") from exc


async def _screenshot(tab: _AgentTab, args: Mapping[str, Any]) -> dict[str, Any]:
    _no_args(args)
    # The agent gets the page at CSS pixels, however sharp Chrome renders it. A clip's
    # scale counts in device pixels in a Chrome started at 2x, so the capture is
    # measured, retaken at a corrected scale if off, and that scale kept for the tab.
    viewport = (await tab.command("Page.getLayoutMetrics")).get("cssVisualViewport", {})
    params: dict[str, Any] = {"format": "png"}
    css_width = viewport.get("clientWidth")
    if not (css_width and viewport.get("clientHeight")):
        shot = await tab.command("Page.captureScreenshot", params)
        return {"ok": True, "data_url": f"data:image/png;base64,{shot.get('data', '')}"}
    clip = {
        "x": viewport.get("pageX", 0),
        "y": viewport.get("pageY", 0),
        "width": css_width,
        "height": viewport["clientHeight"],
        "scale": _capture_scales.get(tab.target_id, 1.0),
    }
    shot = await tab.command("Page.captureScreenshot", {**params, "clip": clip})
    data = str(shot.get("data", ""))
    width = _png_width(data)
    if width is not None and abs(width - css_width) > css_width * _SCREENSHOT_SCALE_SLACK:
        clip["scale"] = clip["scale"] * css_width / width
        shot = await tab.command("Page.captureScreenshot", {**params, "clip": clip})
        data = str(shot.get("data", ""))
    _capture_scales[tab.target_id] = clip["scale"]
    return {"ok": True, "data_url": f"data:image/png;base64,{data}"}


def _png_width(data: str) -> int | None:
    """The width in a base64 PNG's header, or ``None`` when it isn't one."""
    try:
        header = base64.b64decode(data[:32])
    except ValueError:
        return None
    if len(header) < 20 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return int.from_bytes(header[16:20], "big")


def _history(action: Literal["go_back", "go_forward", "reload"]) -> _Action:
    async def step(tab: _AgentTab, args: Mapping[str, Any]) -> dict[str, Any]:
        _no_args(args)
        history = await tab.command("Page.getNavigationHistory")
        entries = history.get("entries", [])
        index = history.get("currentIndex", 0)
        if action != "reload":
            index += -1 if action == "go_back" else 1
            if not 0 <= index < len(entries):
                raise BrowserActionError(
                    "no previous page in this tab"
                    if action == "go_back"
                    else "no next page in this tab"
                )
        url = entries[index].get("url") if 0 <= index < len(entries) else None
        if not url:
            raise BrowserActionError("no page to load in this tab")
        error = await tab.navigation_error(url)
        if error is not None:
            raise BrowserActionError(error)
        tab.forget_events()
        with tab.driving():
            await release_viewer_input(tab.target_id)
            tab.require_guard()
            if action == "reload":
                await tab.command("Page.reload")
            else:
                await tab.command("Page.navigateToHistoryEntry", {"entryId": entries[index]["id"]})
        loaded = await tab.wait_until_loaded()
        if tab.blocked_document_error is not None:
            raise BrowserActionError(
                f"the page redirected to a blocked address: {tab.blocked_document_error}"
            )
        if not loaded:
            raise BrowserActionError(_HISTORY_TIMEOUT_ERROR)
        # A same-document step keeps the window, and with it refs of the state it left.
        with contextlib.suppress(BrowserActionError, CdpCommandError):
            await tab.evaluate(_DROP_SNAPSHOT_JS)
        return {"ok": True, "data": await tab.where()}

    return step


def _input_action(
    handler: Callable[[Any, Mapping[str, Any]], Awaitable[dict[str, Any]]],
) -> _Action:
    async def run(tab: _AgentTab, args: Mapping[str, Any]) -> dict[str, Any]:
        with tab.driving():
            # The viewer's held keys and buttons would otherwise outlast their input.
            await release_viewer_input(tab.target_id)
            result = await handler(tab, args)
            await asyncio.sleep(_FILE_CHOOSER_SETTLE_S)
        if tab.file_chooser_opened:
            raise BrowserActionError(_FILE_CHOOSER_ERROR)
        # The relay's shape: the handler's fields besides ``ok`` go under ``data``.
        data = {key: value for key, value in result.items() if key != "ok"}
        return {"ok": True, "data": data} if data else {"ok": True}

    return run


_ACTIONS: Final[Mapping[str, _Action]] = {
    "navigate": _navigate,
    "snapshot": _snapshot,
    "screenshot": _screenshot,
    "go_back": _history("go_back"),
    "go_forward": _history("go_forward"),
    "reload": _history("reload"),
    **{name: _input_action(handler) for name, handler in INPUT_ACTIONS.items()},
}

# The browser tools the host's Chrome performs; the schemas show only these while it drives.
HOST_CHROME_BROWSER_TOOLS: Final[frozenset[str]] = frozenset(
    f"browser_{name}" for name in _ACTIONS
)


async def _open_agent_tab(cdp: CdpConnection, ownership: TabOwnership) -> tuple[str, str]:
    """
    Attach to the tab the agent should act in, opening one if the session has none.

    Claims the session's tabs the way a viewer does on attach, so a tab no session
    owns yet (Chrome's first one) becomes this session's.

    :returns: The tab's target id and the DevTools session attached to it.
    """
    recorded = await ownership.recorded()
    targets = (await cdp.command("Target.getTargets")).get("targetInfos", [])
    owned = await ownership.claim(targets, recorded_before=recorded)
    usable = [
        str(target["targetId"])
        for target in targets
        if is_viewable_tab(target) and str(target.get("targetId")) in owned
    ]
    session_id = ownership.session_id
    preferred = [shown_tab(session_id), _agent_tabs.get(session_id), *usable]
    for target_id in dict.fromkeys(tab for tab in preferred if tab is not None and tab in usable):
        page_session_id = await attach_to_tab(cdp, target_id)
        if page_session_id is not None:
            return target_id, page_session_id
        _logger.info("Chrome refused the agent a tab; trying another")
    created_id = await create_session_tab(cdp, ownership)
    page_session_id = await attach_to_tab(cdp, created_id)
    if page_session_id is None:
        raise BrowserActionError("Chrome refused to let the agent use a new tab")
    return created_id, page_session_id


def _error(message: str) -> str:
    return json.dumps({"ok": False, "error": message})


async def _confirm_host_owns(cdp: CdpConnection, state_path: Path) -> None:
    """
    Refuse a Chrome the host didn't start, such as one that took its port.

    The host records its Chrome's process id next to the state file.
    """
    pid_file = state_path.parent / _HOST_CHROME_PID_FILE
    try:
        host_pid = int((await asyncio.to_thread(pid_file.read_text)).strip())
    except (OSError, ValueError):
        host_pid = None
    processes = (await cdp.command("SystemInfo.getProcessInfo")).get("processInfo", [])
    browser_pids = {p.get("id") for p in processes if p.get("type") == "browser"}
    if host_pid is None or host_pid not in browser_pids:
        _logger.warning("The Chrome on the host's DevTools port isn't the host's")
        raise BrowserActionError(
            "the Chrome on the host's DevTools port isn't the one the host started, so the "
            "agent won't use it"
        )


def _forget_tab(target_id: str) -> None:
    """A watched tab closed: no session goes back to it."""
    _capture_scales.pop(target_id, None)
    for session_id, tab_id in list(_agent_tabs.items()):
        if tab_id == target_id:
            del _agent_tabs[session_id]


def _raise_if_cancelled(watch: TabWatch) -> None:
    if (cancelled := watch.cancellation()) is not None:
        raise BrowserActionError(
            f"the page reached an address agents can't open ({cancelled}), so it was closed"
        )


async def _refuse_unseen_page(tab: _AgentTab, watch: TabWatch) -> None:
    """Refuse to act on, or hand back, a page the agent may not see."""
    frame = (await tab.command("Page.getFrameTree")).get("frameTree", {}).get("frame", {})
    url = str(frame.get("url", ""))
    error = await watch.document_error(frame.get("loaderId"), url)
    if error is None and url in {"", "about:blank"} and not await tab.is_blank():
        # Another page (an opener) wrote into it; nothing says where that came from.
        error = (
            "this blank tab shows content another page wrote into it, which the agent "
            "hasn't seen loaded"
        )
    if error is not None:
        raise BrowserActionError(
            f"this tab shows a page agents can't open ({error}); navigate it elsewhere first"
        )


async def run_host_chrome_browser_action(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    session_id: str,
    cdp_url: str | None = None,
    state_file: Path | None = None,
    connect: Callable[[str], Awaitable[CdpConnection]] | None = None,
    mode: BrowserAgentToolsMode = "trusted",
    admitted: int | None = None,
) -> str:
    """
    Perform one ``browser_*`` tool call in the session's tab of the host's Chrome.

    :param tool_name: The tool, e.g. ``"browser_click"``.
    :param args: The tool's arguments, e.g. ``{"ref": 3, "snapshot_id": "..."}``.
    :param session_id: The session whose tabs the agent works in.
    :param cdp_url: The DevTools endpoint; defaults to the runner's environment.
    :param state_file: The host's state file; defaults to the runner's environment.
    :param connect: Opens the DevTools connection; defaults to :func:`connect_cdp`.
    :param mode: The session's browser-tools mode, from
        :func:`~omnigent.runner.chrome_browser_agent_routing.session_browser_mode`.
    :param admitted: :func:`watch_generation` when the call was routed here, so an
        off answer that arrived since refuses it; defaults to now.
    :returns: The result JSON, in the desktop renderer's shape.
    """
    connect = connect or connect_cdp
    if (mode_error := _mode_error(tool_name, args, mode)) is not None:
        return _error(mode_error)
    action = _ACTIONS.get(tool_name.removeprefix("browser_"))
    if tool_name not in HOST_CHROME_BROWSER_TOOLS or action is None:
        supported = ", ".join(sorted(HOST_CHROME_BROWSER_TOOLS))
        return _error(
            f"{tool_name} isn't available in the host's Chrome browser yet; use {supported}"
        )
    endpoint = cdp_url if cdp_url is not None else configured_cdp_url()
    state_path = state_file if state_file is not None else configured_state_file()
    if endpoint is None or state_path is None:
        return _error("no Chrome browser is configured on this host")
    ownership = TabOwnership(
        session_id, state_path, runner_id=os.environ.get(RUNNER_ID_ENV_VAR) or None
    )
    # Counted from the call, so time spent queued behind another action counts too.
    deadline = time.monotonic() + _ACTION_DEADLINE_S
    if admitted is None:
        admitted = watch_generation()
    if admitted != watch_generation():
        return _error(_STOPPED_ERROR)
    lock = _session_locks.get(session_id)
    if lock is None:
        lock = _session_locks[session_id] = asyncio.Lock()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=_ACTION_DEADLINE_S)
    except TimeoutError:
        _logger.warning("Host Chrome %s waited out its time behind another action", tool_name)
        return _error(_PAGE_TIMEOUT_ERROR)
    try:
        # The whole action, setup included, within its time (and a page load's).
        async with asyncio.timeout(max(0.0, deadline - time.monotonic()) + _LOAD_WAIT_S):
            return await _perform(
                tool_name,
                action,
                args,
                ownership,
                endpoint=endpoint,
                state_path=state_path,
                connect=connect,
                deadline=deadline,
                admitted=admitted,
            )
    except TimeoutError:
        _logger.warning("Host Chrome %s ran out of time", tool_name)
        return _error(_PAGE_TIMEOUT_ERROR)
    finally:
        lock.release()
        if has_tab_watches():
            await trim_tab_watches()


async def _perform(
    tool_name: str,
    action: _Action,
    args: Mapping[str, Any],
    ownership: TabOwnership,
    *,
    endpoint: str,
    state_path: Path,
    connect: Callable[[str], Awaitable[CdpConnection]],
    deadline: float,
    admitted: int,
) -> str:
    """One action on the session's tab, its result JSON; the session's lock is held."""
    session_id = ownership.session_id
    cdp: CdpConnection | None = None
    tab: _AgentTab | None = None
    try:
        if admitted != watch_generation():
            # Turned off while this call waited for the session's previous action.
            raise WatchesStopped
        if await asyncio.to_thread(host_chrome_turned_off, state_path):
            # A call routed just before the host turned it off.
            return _error(_TURNED_OFF_ERROR)
        state = await asyncio.to_thread(read_state, state_path)
        if state.setup.state == SETUP_RUNNING:
            # Setup holds Chrome and reopens each session's tabs when it ends.
            return _error("the host's Chrome is being set up; try again once setup finishes")
        if state.launch_error:
            # Whatever answers on the port then isn't the host's Chrome.
            return _error(f"the host couldn't start its Chrome: {state.launch_error}")
        websocket_url = await resolve_browser_websocket_url(validate_cdp_url(endpoint))
        cdp = await connect(websocket_url)
        await _confirm_host_owns(cdp, state_path)
        target_id, page_session_id = await _open_agent_tab(cdp, ownership)
        _agent_tabs[session_id] = target_id
        watch = await ensure_tab_watch(
            target_id,
            websocket_url,
            connect=connect,
            on_end=_forget_tab,
            admitted=admitted,
            devtools_port=urlsplit(endpoint).port,
        )
        # Chrome paints, and so lays out and screenshots, only the tab in front.
        with contextlib.suppress(CdpCommandError):
            await cdp.command("Target.activateTarget", {"targetId": target_id})
        tab = _AgentTab(cdp, page_session_id, target_id, deadline=deadline, watch=watch)
        leaves_page = tool_name.removeprefix("browser_") in _LEAVING_ACTIONS
        timeout = max(0.0, deadline - time.monotonic()) + _LOAD_WAIT_S
        with watch.agent_acting():
            async with asyncio.timeout(timeout):
                await tab.open()
                if not leaves_page:
                    await _refuse_unseen_page(tab, watch)
                failed: BrowserActionError | None = None
                result: dict[str, Any] = {}
                try:
                    result = await action(tab, args)
                except BrowserActionError as exc:
                    failed = exc
                # A failure goes through the same checks as a result: its text can be the page's.
                await tab.settle()
                if tab.connection_error is not None:
                    # The page reached such an address: end its connections, and say so.
                    with contextlib.suppress(CdpCommandError):
                        await tab.command("Page.navigate", {"url": "about:blank"})
                    raise BrowserActionError(
                        f"the page reached an address agents can't open ({tab.connection_error}), "
                        "so it was closed"
                    )
                _raise_if_cancelled(watch)
                if failed is not None and not page_originated(failed):
                    raise failed
                # A page that reached a non-public address on the way isn't handed back,
                # nor is what it threw.
                await _refuse_unseen_page(tab, watch)
                if failed is not None:
                    raise failed
            _raise_if_cancelled(watch)
        return json.dumps(result)
    except BrowserActionError as exc:
        _logger.debug("Host Chrome %s refused: %s", tool_name, exc)
        return _error(str(exc))
    except WatchesStopped:
        return _error(_STOPPED_ERROR)
    except ChromeBrowserError as exc:
        launch_error = await ownership.launch_error()
        _logger.warning("Host Chrome %s failed: %s (%s)", tool_name, exc, launch_error)
        return _error(f"{exc}: {launch_error}" if launch_error else str(exc))
    except CdpCommandError as exc:
        _logger.warning("Host Chrome refused %s: %s", tool_name, exc)
        return _error(f"the browser didn't accept {tool_name}: {exc}")
    except TimeoutError:
        _logger.warning("Host Chrome %s timed out", tool_name)
        return _error(_PAGE_TIMEOUT_ERROR)
    except (ConnectionError, websockets.exceptions.ConnectionClosed):
        _logger.warning("Host Chrome disconnected during %s", tool_name)
        return _error("the host's Chrome disconnected")
    finally:
        if tab is not None:
            await tab.close()
        if cdp is not None:
            await cdp.close()
