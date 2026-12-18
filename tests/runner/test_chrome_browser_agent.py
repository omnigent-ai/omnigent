"""Tests for the agent's browser tools on the host-owned Chrome.

The fake Chrome stands in for the desktop's page scripts: a script built in the
isolated world comes back as a ``<<kind:action>>`` marker, and the page answers
whatever ``page_answers`` holds for that action. The scripts themselves run in
``tests/host/test_chrome_browser_real_chrome.py`` against a real Chrome.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
import websockets.exceptions

from omnigent.inner.datamodel import GitSshBinding, OSEnvSandboxSpec, OSEnvSpec, TcpEgressRoute
from omnigent.runner import (
    agent_navigation_policy,
    chrome_browser,
    chrome_browser_agent,
    chrome_browser_agent_input,
    chrome_browser_agent_routing,
    chrome_browser_agent_watch,
)
from omnigent.runner.chrome_browser import (
    WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
    CdpConnection,
    ChromeBrowserError,
)
from omnigent.runner.chrome_browser_agent import (
    HOST_CHROME_BROWSER_TOOLS,
    run_host_chrome_browser_action,
)
from omnigent.runner.chrome_browser_agent_routing import (
    agent_network_restricted,
    apply_host_chrome_answer,
    host_chrome_browser_enabled,
    mac_chrome_eligible,
    record_chrome_browser_answer,
    refresh_host_chrome_after_reconnect,
)
from omnigent.runner.chrome_browser_state import (
    CHROME_BROWSER_STATE_FILE_ENV,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
    read_state,
    record_host_chrome_turned_off,
    update_state,
    write_state,
)
from omnigent.runner.journal_tools import invalidate_server_features
from omnigent.runner.tool_dispatch import _execute_browser_tool, shape_turn_browser_tools
from omnigent.runtime.tool_result_replay import tool_result_content_blocks
from omnigent.spec.types import AgentSpec
from tests._helpers.polling import poll_until_async
from tests._image_fixtures import _TINY_PNG_BASE64

_CDP_URL = "ws://127.0.0.1:9/devtools/browser/fake"
_PAGE = {"targetId": "page-1", "type": "page", "title": "Home", "url": "https://example.com/"}
_OTHER_PAGE = {
    "targetId": "page-2",
    "type": "page",
    "title": "Docs",
    "url": "https://example.org/",
}
_BUILDER_CONTEXT = 7
_MARKER = re.compile(r"<<(\w+):(\w+)>>")
_BUILT = re.compile(r'__omnigentPageScripts\.(\w+)\("(\w+)"')
_DISCONNECT = "\0disconnect"
# The fake Chrome's browser process, which the host records as its own.
_BROWSER_PID = 4242


class _AgentChrome:
    """A Chrome answering the DevTools commands of every connection opened to it."""

    def __init__(self, targets: list[dict[str, Any]] | None = None) -> None:
        self.targets = [_PAGE] if targets is None else targets
        # (connection, command) for every command, in the order sent.
        self.log: list[tuple[_Connection, dict[str, Any]]] = []
        self.connections: list[_Connection] = []
        # Per page-script action, what successive runs answer: a value, or an
        # Exception the page throws.
        self.page_answers: dict[str, list[Any]] = {}
        self.refused_targets: set[str] = set()
        self.loads = True
        self.navigate_error: str | None = None
        # Loaders the agent's successive frame-tree reads see; a watch sees the first.
        self.loader_ids = ["loader-1"]
        self.frame_url = ""
        # The page that opened the tab, as Chrome's target info gives it.
        self.opener: str | None = None
        # A blank page Chrome won't commit (errorText), or commits only this much later.
        self.blank_refused = False
        self.blank_commit_delay = 0.0
        self._blanks = 0
        # Documents of tabs other than page-1 (whose document the fields above are),
        # once the watch blanked them.
        self._other_documents: dict[str, dict[str, Any]] = {}
        # A command on whose arrival the page itself moves the tab to a new document
        # at this URL, which the watches don't hear load.
        self.new_document_on: dict[str, str] = {}
        # A capture's base64 PNG, or what one with these params gives.
        self.screenshot_data: str | Callable[[dict[str, Any]], str] = "iVBORw0KGgo="
        self.where = {"url": "https://example.com/", "title": "Home"}
        self.history: dict[str, Any] = {
            "currentIndex": 0,
            "entries": [{"id": 1, "url": "https://example.com/", "title": "Home"}],
        }
        # Commands that drop the connection, or find it closed, instead of answering.
        self.disconnect_on: set[str] = set()
        self.closed_on: set[str] = set()
        # Events sent when a command arrives, before its answer, by method.
        self.before_answer: dict[str, list[dict[str, Any]]] = {}
        # Commands answered only after this long, to let other work interleave.
        self.slow: dict[str, float] = {}
        # Commands Chrome refuses when sent to a frame's or worker's session.
        self.fail_in_children: set[str] = set()
        # Network events the watches hear when an action sends a command, by method.
        self.network_on: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        # Chrome's order instead of scripted events: a navigation's request waits for the
        # watch's verdict, commits only once released, and the watch hears it after the
        # action does (``watch_latency`` later), connected to ``addresses[host]``.
        self.realistic = False
        # Held requests whose Fetch.failRequest Chrome refuses.
        self.refuse_failing: set[str] = set()
        self.watch_latency = 0.1
        self.addresses: dict[str, str] = {}
        self._navigations: dict[str, tuple[_Connection, dict[str, Any]]] = {}

    def hold_navigation(self, connection: _Connection, command: dict[str, Any]) -> None:
        """Pause a navigation's document request for the watches, as Fetch does."""
        request_id = f"nav-{len(self._navigations) + 1}-{command['id']}"
        self._navigations[request_id] = (connection, command)
        url = command["params"]["url"]
        paused = {
            "requestId": request_id,
            "resourceType": "Document",
            "frameId": "main-frame",
            "request": {"url": url},
        }
        self.network("Fetch.requestPaused", paused)

    async def release_navigation(self, request_id: str, *, continued: bool) -> None:
        """The watch answered a held navigation: it fails, or commits, loads, and is heard."""
        connection, command = self._navigations.pop(request_id)
        session_id = command.get("sessionId")
        if not continued:
            failed = {"frameId": "main-frame", "errorText": "net::ERR_BLOCKED_BY_CLIENT"}
            connection.reply(command, failed)
            return
        url = command["params"]["url"]
        loader = f"loader-{request_id}"
        self.loader_ids = [loader]
        self.frame_url = url
        self.where = {"url": url, "title": "Page"}
        connection.reply(command, {"frameId": "main-frame", "loaderId": loader})
        await asyncio.sleep(0.01)
        connection.emit("Page.loadEventFired", {}, session_id)
        await asyncio.sleep(self.watch_latency)
        host = urlsplit(url).hostname or ""
        frame = {"id": "main-frame", "loaderId": loader, "url": url}
        self.network("Page.frameNavigated", {"frame": frame})
        response = _document_response(url, self.addresses.get(host, host), loaderId=loader)
        self.network("Network.responseReceived", response)

    def commit(self) -> None:
        """An agent's navigation commits a public page, which the watches hear load."""
        loader = f"loader-commit-{len(self.log)}"
        url = self.where["url"]
        self.loader_ids = [loader]
        self.frame_url = url
        self.network(
            "Page.frameNavigated", {"frame": {"id": "main-frame", "loaderId": loader, "url": url}}
        )
        self.network(
            "Network.responseReceived", _document_response(url, "8.8.8.8", loaderId=loader)
        )

    def connect(self) -> CdpConnection:
        connection = _Connection(self, len(self.connections))
        self.connections.append(connection)
        return CdpConnection(connection)

    def sent(self, method: str, *, watch: bool = False, since: int = 0) -> list[dict[str, Any]]:
        """
        Params of *method* the agent's actions sent (or, with *watch*, the watches).

        :param since: Only commands logged from this index on.
        """
        return [
            command.get("params", {})
            for connection, command in self.log[since:]
            if command["method"] == method and connection.is_watch() is watch
        ]

    def network(self, method: str, params: dict[str, Any], target_id: str = "page-1") -> None:
        """An event a watch on *target_id* hears."""
        for connection in self.connections:
            if connection.is_watch():
                connection.emit(method, params, f"t{connection.index}-{target_id}")

    def _page_answer(self, action: str) -> dict[str, Any]:
        answers = self.page_answers.get(action) or [{}]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            description = f"Error: {answer}\n    at <anonymous>:1:1"
            return {"result": {}, "exceptionDetails": {"exception": {"description": description}}}
        value = json.dumps(answer) if isinstance(answer, dict) else answer
        return {"result": {"type": "string", "value": value}}

    def _evaluate(self, params: dict[str, Any]) -> dict[str, Any]:
        expression = params.get("expression") or params.get("functionDeclaration", "")
        if params.get("contextId") == _BUILDER_CONTEXT:
            built = _BUILT.search(expression)
            if built is None:
                return {"result": {"type": "undefined"}}
            return {"result": {"type": "string", "value": f"<<{built[1]}:{built[2]}>>"}}
        marker = _MARKER.search(expression)
        if marker is not None and marker[2] == "pin":
            return {"result": {"type": "object", "objectId": "node-1"}}
        if marker is not None:
            return self._page_answer(marker[2])
        if "location.href" in expression:
            return {"result": {"type": "string", "value": json.dumps(self.where)}}
        return {"result": {"type": "undefined"}}

    def result(self, connection: _Connection, command: dict[str, Any]) -> dict[str, Any]:
        method = command["method"]
        params = command.get("params", {})
        if method == "Target.getTargets":
            return {"targetInfos": self.targets}
        if method == "Target.getTargetInfo":
            info = {"targetId": params["targetId"], "type": "page"}
            return {"targetInfo": {**info, "openerId": self.opener} if self.opener else info}
        if method == "Target.createTarget":
            return {"targetId": "created-1"}
        if method == "Target.attachToTarget":
            return {"sessionId": f"t{connection.index}-{params['targetId']}"}
        if method == "Page.getFrameTree" and _target_of(command) in self._other_documents:
            return {"frameTree": {"frame": self._other_documents[_target_of(command)]}}
        if method == "Page.getFrameTree":
            loader = self.loader_ids[0] if connection.is_watch() else self._next_loader()
            frame = {"id": "main-frame", "loaderId": loader, "url": self.frame_url}
            return {"frameTree": {"frame": frame}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": _BUILDER_CONTEXT}
        if method in {"Runtime.evaluate", "Runtime.callFunctionOn"}:
            return self._evaluate(params)
        if method == "Page.navigate" and self.navigate_error:
            return {"errorText": self.navigate_error}
        if method == "Page.navigate" and params.get("url") == "about:blank":
            return self._blank(_target_of(command))
        if method == "Page.navigate":
            return {"frameId": "f"}
        if method == "Page.getNavigationHistory":
            return self.history
        if method == "Page.captureScreenshot":
            data = self.screenshot_data
            return {"data": data(params) if callable(data) else data}
        if method == "SystemInfo.getProcessInfo":
            return {
                "processInfo": [{"type": "browser", "id": _BROWSER_PID}, {"type": "GPU", "id": 7}]
            }
        if method == "Page.getLayoutMetrics":
            viewport = {"pageX": 0, "pageY": 300, "clientWidth": 800, "clientHeight": 600}
            return {"cssVisualViewport": viewport}
        return {}

    def _blank(self, target_id: str) -> dict[str, Any]:
        """A blank page: a new document, which the watches hear commit."""
        if self.blank_refused:
            return {"frameId": "main-frame", "errorText": "net::ERR_ABORTED"}
        self._blanks += 1
        loader = f"blank-{self._blanks}"

        def commit() -> None:
            frame = {"id": "main-frame", "loaderId": loader, "url": "about:blank"}
            if target_id == "page-1":
                self.loader_ids = [loader]
                self.frame_url = "about:blank"
            else:
                self._other_documents[target_id] = frame
            self.network("Page.frameNavigated", {"frame": frame}, target_id)

        if self.blank_commit_delay:
            asyncio.get_running_loop().call_later(self.blank_commit_delay, commit)
        else:
            commit()
        return {"frameId": "main-frame", "loaderId": loader}

    def _next_loader(self) -> str:
        return self.loader_ids.pop(0) if len(self.loader_ids) > 1 else self.loader_ids[0]


def _target_of(command: dict[str, Any]) -> str:
    """The tab a command was sent to, from its session (``t<connection>-<tab>``)."""
    return str(command.get("sessionId", "")).partition("-")[2]


class _Connection:
    """One DevTools connection to the fake Chrome."""

    def __init__(self, chrome: _AgentChrome, index: int) -> None:
        self.chrome = chrome
        self.index = index
        self._outbox: asyncio.Queue[str] = asyncio.Queue()
        # A watch attaches straight away; an action lists the tabs first.
        self._watch: bool | None = None
        self.closed = False

    def is_watch(self) -> bool:
        return self._watch is True

    async def send(self, message: str) -> None:
        command = json.loads(message)
        chrome = self.chrome
        method = command["method"]
        if self._watch is None:
            self._watch = method == "Target.attachToTarget"
        chrome.log.append((self, command))
        if method in chrome.closed_on:
            raise websockets.exceptions.ConnectionClosedError(None, None)
        if method in chrome.disconnect_on:
            self._outbox.put_nowait(_DISCONNECT)
            return
        for event in chrome.before_answer.pop(method, []):
            self.emit(event["method"], event.get("params", {}), command.get("sessionId"))
        for event_method, event_params in chrome.network_on.pop(method, []):
            chrome.network(event_method, event_params)
        if method in chrome.new_document_on:
            chrome.loader_ids = [f"page-made-{len(chrome.log)}"]
            chrome.frame_url = chrome.new_document_on.pop(method)
        if method in chrome.slow:
            await asyncio.sleep(chrome.slow[method])
        if chrome.realistic and method == "Page.navigate" and not self.is_watch():
            if command["params"]["url"] != "about:blank":
                chrome.hold_navigation(self, command)
                return
        held = command.get("params", {}).get("requestId")
        if chrome.realistic and held in chrome._navigations:
            continued = method == "Fetch.continueRequest"
            self.reply(command, {})
            asyncio.get_running_loop().create_task(
                chrome.release_navigation(str(held), continued=continued)
            )
            return
        reply: dict[str, Any] = {"id": command["id"]}
        if method == "Fetch.failRequest" and held in chrome.refuse_failing:
            reply["error"] = {"message": "Invalid InterceptionId."}
            self._outbox.put_nowait(json.dumps(reply))
            return
        in_child = str(command.get("sessionId", "")).startswith("child")
        if in_child and method in chrome.fail_in_children:
            reply["error"] = {"message": "Not supported for this target"}
            self._outbox.put_nowait(json.dumps(reply))
            return
        refused = (
            method == "Target.attachToTarget" and params_target(command) in chrome.refused_targets
        )
        if refused:
            reply["error"] = {"message": "Not allowed"}
        else:
            reply["result"] = chrome.result(self, command)
        navigating = {"Page.navigate", "Page.reload", "Page.navigateToHistoryEntry"}
        url = command.get("params", {}).get("url")
        if method in navigating and not self.is_watch() and not chrome.navigate_error:
            if url != "about:blank" and not chrome.realistic:
                # Heard by the watches before the agent has its answer, as Chrome orders it.
                chrome.commit()
        self._outbox.put_nowait(json.dumps(reply))
        if method in navigating and chrome.loads and not chrome.navigate_error:
            self.emit("Page.loadEventFired", {}, command.get("sessionId"))

    def emit(self, method: str, params: dict[str, Any], session_id: str | None) -> None:
        event = {"method": method, "params": params, "sessionId": session_id}
        self._outbox.put_nowait(json.dumps(event))

    def reply(self, command: dict[str, Any], result: dict[str, Any]) -> None:
        self._outbox.put_nowait(json.dumps({"id": command["id"], "result": result}))

    async def recv(self) -> str:
        message = await self._outbox.get()
        if message == _DISCONNECT:
            raise ConnectionError("Chrome went away")
        return message

    async def close(self) -> None:
        self.closed = True


def params_target(command: dict[str, Any]) -> str:
    return str(command.get("params", {}).get("targetId"))


async def _run(
    chrome: _AgentChrome,
    tool_name: str,
    args: dict[str, Any],
    state_file: Path,
    *,
    connect: Callable[[str], Awaitable[CdpConnection]] | None = None,
    host_pid: int | None = _BROWSER_PID,
) -> dict[str, Any]:
    async def fake_connect(_url: str) -> CdpConnection:
        return chrome.connect()

    # The host records the process it started next to its state file.
    pid_file = state_file.parent / "chrome.pid"
    if host_pid is not None:
        pid_file.write_text(str(host_pid))
    else:
        pid_file.unlink(missing_ok=True)

    output = await run_host_chrome_browser_action(
        tool_name,
        args,
        session_id="session-a",
        cdp_url=_CDP_URL,
        state_file=state_file,
        connect=connect or fake_connect,
        mode="on",
    )
    return json.loads(output)


@pytest.fixture(autouse=True)
async def _isolated(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setattr(chrome_browser, "_shown_tabs", {})
    monkeypatch.setattr(chrome_browser, "_last_shown_tabs", {})
    monkeypatch.setattr(chrome_browser, "_agent_busy_tabs", {})
    monkeypatch.setattr(chrome_browser_agent, "_agent_tabs", {})
    monkeypatch.setattr(chrome_browser_agent, "_capture_scales", {})
    monkeypatch.setattr(chrome_browser_agent, "_FILE_CHOOSER_SETTLE_S", 0)
    monkeypatch.setattr(chrome_browser_agent_watch, "_watches", {})
    monkeypatch.setattr(chrome_browser_agent_watch, "_RECORD_WAIT_S", 0)
    monkeypatch.setattr(chrome_browser_agent_routing, "_flag_watchdog", None)
    yield
    await chrome_browser_agent_watch.close_tab_watches()
    watchdog = chrome_browser_agent_routing._flag_watchdog
    if watchdog is not None:
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog


def _point(x: float = 40, y: float = 20, **fields: Any) -> dict[str, Any]:
    return {"x": x, "y": y, "inView": True, "covered": None, "tag": "button", **fields}


def _presses(chrome: _AgentChrome) -> list[dict[str, Any]]:
    return [e for e in chrome.sent("Input.dispatchMouseEvent") if e["type"] == "mousePressed"]


# ── Which browser drives the tools ─────────────────────────────────


def _info_client(features: dict[str, bool], requests: list[str]) -> httpx.AsyncClient:
    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, json={"features": features})

    return httpx.AsyncClient(base_url="http://server", transport=httpx.MockTransport(respond))


def _host_owns_chrome(monkeypatch: pytest.MonkeyPatch, state_file: Path) -> None:
    monkeypatch.setenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, _CDP_URL)
    monkeypatch.setenv(CHROME_BROWSER_STATE_FILE_ENV, str(state_file))


_RESTRICTED_SANDBOXES = (
    OSEnvSandboxSpec(type="linux_bwrap", allow_network=False),
    OSEnvSandboxSpec(type="linux_bwrap", egress_rules=["example.com"]),
    OSEnvSandboxSpec(
        type="linux_bwrap",
        tcp_egress=[TcpEgressRoute(name="db", host="db.example.com", port=5432)],
    ),
    OSEnvSandboxSpec(
        type="linux_bwrap",
        git_ssh=[
            GitSshBinding(
                host="git.example.com",
                port=22,
                username="git",
                repository="team/repo",
                operations=frozenset({"fetch"}),
                identity_file="/keys/id",
                known_hosts_file="/keys/known_hosts",
            )
        ],
    ),
)


def _spec(sandbox: OSEnvSandboxSpec | None = None) -> AgentSpec:
    os_env = OSEnvSpec(sandbox=sandbox) if sandbox is not None else None
    return AgentSpec(spec_version=1, name="browsing-agent", os_env=os_env)


async def test_host_chrome_needs_a_host_owned_chrome_the_feature_and_an_open_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, raising=False)
    monkeypatch.delenv(CHROME_BROWSER_STATE_FILE_ENV, raising=False)
    requests: list[str] = []
    async with _info_client(
        {"chrome_browser": True, "chrome_browser_agent_tools": True}, requests
    ) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is False
        # A Chrome the operator points at without the host owning it isn't driven.
        monkeypatch.setenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, _CDP_URL)
        assert await host_chrome_browser_enabled(client, _spec()) is False
        assert requests == []
        _host_owns_chrome(monkeypatch, tmp_path / "state.json")
        assert await host_chrome_browser_enabled(client, _spec()) is True
        open_sandbox = OSEnvSandboxSpec(type="linux_bwrap")
        assert await host_chrome_browser_enabled(client, _spec(open_sandbox)) is True
        # Without the spec there's no telling what its sandbox allows: fail closed.
        assert await host_chrome_browser_enabled(client, None) is False
        # A sandbox that enforces any network policy keeps the agent on the desktop's browser.
        for sandbox in _RESTRICTED_SANDBOXES:
            assert agent_network_restricted(_spec(sandbox))
            assert await host_chrome_browser_enabled(client, _spec(sandbox)) is False
    async with _info_client({"chrome_browser": False}, requests) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is False
    # The tab's own flag alone keeps agents on the desktop app's browser.
    async with _info_client({"chrome_browser": True}, requests) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is False


async def test_mac_chrome_eligibility_needs_chrome_browser_and_an_open_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, raising=False)
    monkeypatch.delenv(CHROME_BROWSER_STATE_FILE_ENV, raising=False)
    requests: list[str] = []
    # chrome_browser alone: the host Chrome's agent tools flag isn't needed.
    async with _info_client({"chrome_browser": True}, requests) as client:
        assert await mac_chrome_eligible(client, _spec()) is True
        assert await mac_chrome_eligible(client, _spec(OSEnvSandboxSpec(type="linux_bwrap")))
        requests.clear()
        # Without the spec there's no telling what its sandbox allows: fail closed.
        assert await mac_chrome_eligible(client, None) is False
        for sandbox in _RESTRICTED_SANDBOXES:
            assert await mac_chrome_eligible(client, _spec(sandbox)) is False
        assert await mac_chrome_eligible(client, _spec(), harness="pi-native") is False
        assert requests == []
        # Asked only once host routing wasn't taken, so a host that owns a Chrome qualifies.
        _host_owns_chrome(monkeypatch, tmp_path / "state.json")
        assert await mac_chrome_eligible(client, _spec()) is True
    for features in ({"chrome_browser": False}, {"chrome_browser_agent_tools": True}, {}):
        async with _info_client(features, requests) as client:
            assert await mac_chrome_eligible(client, _spec()) is False


def _action_request_server(
    features: dict[str, bool], bodies: list[dict[str, Any]]
) -> httpx.AsyncClient:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"features": features})
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    return httpx.AsyncClient(base_url="http://server", transport=httpx.MockTransport(respond))


@pytest.mark.parametrize(
    ("features", "harness", "stamped"),
    [
        ({"chrome_browser": True}, "claude-sdk", True),
        ({"chrome_browser": False}, "claude-sdk", False),
        ({"chrome_browser": True}, "pi-native", False),
    ],
)
async def test_a_desktop_browser_action_carries_the_mac_chrome_stamp(
    monkeypatch: pytest.MonkeyPatch,
    features: dict[str, bool],
    harness: str,
    stamped: bool,
) -> None:
    from omnigent.runner.tool_dispatch import execute_tool

    monkeypatch.delenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, raising=False)
    monkeypatch.delenv(CHROME_BROWSER_STATE_FILE_ENV, raising=False)
    bodies: list[dict[str, Any]] = []
    async with _action_request_server(features, bodies) as client:
        output = await execute_tool(
            tool_name="browser_snapshot",
            arguments="{}",
            server_client=client,
            agent_spec=_spec(),
            conversation_id="session-a",
            effective_harness=harness,
        )

    assert json.loads(output) == {"ok": True}
    expected: dict[str, Any] = {"action": "snapshot", "args": {}}
    if stamped:
        expected["mac_chrome_eligible"] = True
    assert bodies == [expected]


async def test_a_restricted_agent_sends_no_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.runner.tool_dispatch import execute_tool

    monkeypatch.delenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, raising=False)
    monkeypatch.delenv(CHROME_BROWSER_STATE_FILE_ENV, raising=False)
    bodies: list[dict[str, Any]] = []
    async with _action_request_server({"chrome_browser": True}, bodies) as client:
        await execute_tool(
            tool_name="browser_snapshot",
            arguments="{}",
            server_client=client,
            agent_spec=_spec(OSEnvSandboxSpec(type="linux_bwrap", allow_network=False)),
            conversation_id="session-a",
        )

    assert bodies == [{"action": "snapshot", "args": {}}]


@pytest.mark.parametrize(("agent_tools", "stamped"), [(True, False), (False, True)])
async def test_a_host_owned_chrome_rules_out_mac_chrome_only_while_agents_drive_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent_tools: bool, stamped: bool
) -> None:
    chrome = _AgentChrome()
    await _dispatch_with(monkeypatch, tmp_path, chrome)
    server = _Server()
    server.features["chrome_browser_agent_tools"] = agent_tools
    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(server.respond)
    ) as client:
        await _execute_browser_tool(
            "browser_screenshot",
            {},
            server_client=client,
            conversation_id="session-a",
            agent_spec=_spec(),
        )

    if stamped:
        # Host routing wasn't taken: the desktop gets it, stamped for the owner's Mac Chrome.
        assert server.relayed_bodies == [
            {"action": "screenshot", "args": {}, "mac_chrome_eligible": True}
        ]
    else:
        # The host's Chrome took it; nothing reached the desktop.
        assert server.relayed_bodies == []
        assert chrome.connections


@pytest.mark.parametrize("answer", [True, False])
async def test_an_old_chrome_browser_answer_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch, answer: bool
) -> None:
    from omnigent.runner import journal_tools

    monkeypatch.delenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, raising=False)
    monkeypatch.delenv(CHROME_BROWSER_STATE_FILE_ENV, raising=False)
    requests: list[str] = []
    async with _info_client({"chrome_browser": True}, requests) as client:
        assert await mac_chrome_eligible(client, _spec()) is True
        record_chrome_browser_answer(client, answer)
        # An hour after the last stamp, far past any recheck, the stamped answer stands.
        journal_tools._server_features[client].fetched_at -= 3600
        assert await mac_chrome_eligible(client, _spec()) is answer
    assert requests == ["/v1/info"]


async def test_a_live_flip_of_chrome_browser_reaches_the_stamp_through_the_servers_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.tools.browser_agent_tools import (
        CHROME_BROWSER_TURN_KEY,
        HOST_CHROME_AGENT_TOOLS_TURN_KEY,
    )

    monkeypatch.delenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, raising=False)
    monkeypatch.delenv(CHROME_BROWSER_STATE_FILE_ENV, raising=False)
    features = {"chrome_browser": False}
    requests: list[str] = []
    async with _info_client(features, requests) as client:
        assert await mac_chrome_eligible(client, _spec()) is False
        assert requests == ["/v1/info"]
        features["chrome_browser"] = True
        # The off answer stays cached: nothing polls the server while it's off.
        assert await mac_chrome_eligible(client, _spec()) is False

        async def turn(message: dict[str, object]) -> bool:
            # What the runner does with each turn message the server stamps.
            await apply_host_chrome_answer(client, message.get(HOST_CHROME_AGENT_TOOLS_TURN_KEY))
            record_chrome_browser_answer(client, message.get(CHROME_BROWSER_TURN_KEY))
            return await mac_chrome_eligible(client, _spec())

        # Host Chrome's combined answer stays off with its agent tools off; the server's
        # own chrome_browser answer carries the flip.
        assert await turn({HOST_CHROME_AGENT_TOOLS_TURN_KEY: False, CHROME_BROWSER_TURN_KEY: True})
        assert not await turn(
            {HOST_CHROME_AGENT_TOOLS_TURN_KEY: False, CHROME_BROWSER_TURN_KEY: False}
        )
        # An older server's message carries no answer, and changes nothing.
        assert not await turn({HOST_CHROME_AGENT_TOOLS_TURN_KEY: False})
    assert requests == ["/v1/info"]


async def test_a_host_that_turned_its_chrome_off_keeps_agents_off_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "chrome-browser" / "state.json"
    state_file.parent.mkdir()
    _host_owns_chrome(monkeypatch, state_file)
    requests: list[str] = []
    features = {"chrome_browser": True, "chrome_browser_agent_tools": True}
    async with _info_client(features, requests) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is True
        chrome = _AgentChrome()

        async def act() -> dict[str, Any]:
            output = await run_host_chrome_browser_action(
                "browser_screenshot",
                {},
                session_id="session-a",
                cdp_url=_CDP_URL,
                state_file=_pid_beside(state_file),
                connect=lambda _url: _connected(chrome),
                mode="on",
            )
            return json.loads(output)

        assert (await act())["ok"] is True
        assert chrome_browser_agent_watch.has_tab_watches()

        # Settings turned the host's Chrome off; the runner still has its address.
        record_host_chrome_turned_off(state_file, True)

        assert await host_chrome_browser_enabled(client, _spec()) is False
        assert not chrome_browser_agent_watch.has_tab_watches()
        # A call routed just before is refused before it reaches Chrome.
        opened = len(chrome.connections)
        refused = await act()
        assert refused == {
            "ok": False,
            "error": "the host turned its Chrome browser off in Settings",
        }
        assert len(chrome.connections) == opened

        # And turned back on.
        record_host_chrome_turned_off(state_file, False)
        assert await host_chrome_browser_enabled(client, _spec()) is True


def _schema(name: str) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": "d", "parameters": {}}}


async def test_turn_schemas_follow_the_browser_that_performs_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tools = [_schema(name) for name in ("browser_click", "browser_drag", "browser_go_back")]
    tools.append(_schema("sys_session_message"))
    headless = {"browser_renderer_available": False}
    requests: list[str] = []
    monkeypatch.delenv(chrome_browser.CHROME_BROWSER_CDP_URL_ENV, raising=False)
    async with _info_client(
        {"chrome_browser": True, "chrome_browser_agent_tools": True}, requests
    ) as client:

        async def names(body: dict[str, Any]) -> list[str]:
            shaped = await shape_turn_browser_tools(
                tools, body, server_client=client, agent_spec=_spec()
            )
            return [schema["function"]["name"] for schema in shaped]

        # No renderer and no host Chrome: no browser to drive.
        assert await names(headless) == ["sys_session_message"]
        # A standard session gets the standard five only.
        assert await names({}) == ["browser_click", "sys_session_message"]
        _host_owns_chrome(monkeypatch, tmp_path / "state.json")
        # Host Chrome needs no renderer, and shows what it performs, history included.
        assert await names(headless) == ["browser_click", "browser_go_back", "sys_session_message"]
        # The desktop's switch off still hides the advanced tools.
        trusted = {**headless, "browser_trusted_input": True}
        assert await names(trusted) == ["browser_click", "sys_session_message"]
        # An agent whose sandbox restricts its network gets no host Chrome tools.
        for sandbox in _RESTRICTED_SANDBOXES:
            shaped = await shape_turn_browser_tools(
                tools, headless, server_client=client, agent_spec=_spec(sandbox)
            )
            assert [schema["function"]["name"] for schema in shaped] == ["sys_session_message"]
    assert "browser_drag" not in HOST_CHROME_BROWSER_TOOLS
    assert {"browser_press_key", "browser_scroll", "browser_go_back"} <= HOST_CHROME_BROWSER_TOOLS


# ── Choosing the agent's tab ───────────────────────────────────────


async def test_the_agent_claims_a_free_tab_and_records_it_as_the_sessions(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    chrome = _AgentChrome(targets=[_PAGE])
    tree = {"snapshot_id": "s1", "url": "u", "title": "t", "tree": "x"}
    chrome.page_answers["snapshot"] = [tree]

    assert await _run(chrome, "browser_snapshot", {}, state_file) == {"ok": True, "data": tree}
    assert read_state(state_file).tabs == {"session-a": ["page-1"]}
    assert chrome.sent("Target.activateTarget") == [{"targetId": "page-1"}]
    # The snapshot is the desktop's own script, built in an isolated world.
    builder = chrome.sent("Runtime.evaluate")[0]
    assert builder["contextId"] == _BUILDER_CONTEXT
    assert "function buildBrowserActionScript" in builder["expression"]
    assert not re.search(r"^(import|export) ", builder["expression"], re.MULTILINE)


async def test_the_agent_opens_its_own_tab_when_every_tab_is_another_sessions(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state.json"
    write_state(state_file, ChromeBrowserState(tabs={"session-b": ["page-1"]}))
    chrome = _AgentChrome(targets=[_PAGE])

    result = await _run(chrome, "browser_screenshot", {}, state_file)

    assert result == {"ok": True, "data_url": "data:image/png;base64,iVBORw0KGgo="}
    assert chrome.sent("Target.createTarget") == [{"url": "about:blank", "newWindow": True}]
    assert read_state(state_file).tabs == {"session-b": ["page-1"], "session-a": ["created-1"]}


async def test_the_agent_prefers_the_viewers_tab_then_its_last_and_skips_refused_ones(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "state.json"
    write_state(state_file, ChromeBrowserState(tabs={"session-a": ["page-1", "page-2"]}))
    chrome = _AgentChrome(targets=[_PAGE, _OTHER_PAGE])
    chrome_browser._shown_tabs["session-a"] = "page-2"

    await _run(chrome, "browser_screenshot", {}, state_file)
    del chrome_browser._shown_tabs["session-a"]
    await _run(chrome, "browser_screenshot", {}, state_file)
    # Chrome refuses the last one now (a managed page): the next tab is used.
    chrome.refused_targets = {"page-2"}
    assert (await _run(chrome, "browser_screenshot", {}, state_file))["ok"] is True

    attached = [p["targetId"] for p in chrome.sent("Target.attachToTarget")]
    assert attached == ["page-2", "page-2", "page-2", "page-1"]


# ── Navigation ─────────────────────────────────────────────────────


async def test_navigate_waits_for_the_load_and_reports_where_the_page_is(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.where = {"url": "https://example.com/next", "title": "Next"}

    result = await _run(chrome, "browser_navigate", {"url": "https://8.8.8.8/"}, tmp_path / "s")

    assert result == {
        "ok": True,
        "data": {
            "url": "https://example.com/next",
            "title": "Next",
            "final_url": "https://example.com/next",
        },
    }


async def test_a_page_that_keeps_loading_is_reported_as_loading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent, "_LOAD_WAIT_S", 0.05)
    chrome = _AgentChrome()
    chrome.loads = False

    result = await _run(chrome, "browser_navigate", {"url": "https://8.8.8.8/"}, tmp_path / "s")

    assert result["ok"] is True
    assert result["data"]["loading"] is True


async def test_a_failed_navigation_says_why(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.navigate_error = "net::ERR_NAME_NOT_RESOLVED"

    result = await _run(chrome, "browser_navigate", {"url": "https://8.8.8.8/"}, tmp_path / "s")

    assert result == {
        "ok": False,
        "error": "navigation to https://8.8.8.8/ failed: net::ERR_NAME_NOT_RESOLVED",
    }


async def test_navigate_holds_the_agent_to_the_desktops_navigation_policy(tmp_path: Path) -> None:
    # The policy's cases are in test_chrome_browser_agent_parity.py; this is its wiring.
    chrome = _AgentChrome()

    result = await _run(
        chrome, "browser_navigate", {"url": "http://169.254.169.254/latest"}, tmp_path / "s"
    )

    assert result == {
        "ok": False,
        "error": 'navigation blocked: host "169.254.169.254" is a loopback/internal host',
    }
    assert chrome.sent("Page.navigate") == []


async def test_requests_to_internal_addresses_are_failed_while_the_agent_acts(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    redirect = {
        "requestId": "r-1",
        "request": {"url": "http://169.254.169.254/latest"},
        "resourceType": "Document",
        "frameId": "main-frame",
    }
    image = {
        "requestId": "r-2",
        "request": {"url": "https://8.8.8.8/a.png"},
        "resourceType": "Image",
    }
    # The watch holds the tab's requests, so it is the one Chrome pauses them for.
    chrome.network_on["Page.navigate"] = [
        ("Fetch.requestPaused", image),
        ("Fetch.requestPaused", redirect),
    ]
    # Let the vetting of the paused requests answer before the navigation does.
    chrome.slow["Page.navigate"] = 0.05
    chrome.navigate_error = "net::ERR_BLOCKED_BY_CLIENT"

    result = await _run(chrome, "browser_navigate", {"url": "https://8.8.8.8/"}, tmp_path / "s")

    assert chrome.sent("Fetch.enable", watch=True) == [
        {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]}
    ]
    assert chrome.sent("Fetch.continueRequest", watch=True) == [{"requestId": "r-2"}]
    assert chrome.sent("Fetch.failRequest", watch=True) == [
        {"requestId": "r-1", "errorReason": "BlockedByClient"}
    ]
    assert result == {
        "ok": False,
        "error": "the page redirected to a blocked address: navigation blocked: host "
        '"169.254.169.254" is a loopback/internal host',
    }


def _png_of_width(width: int) -> str:
    """A base64 PNG header claiming *width* pixels; enough for the size check."""
    ihdr = b"\x00\x00\x00\rIHDR" + width.to_bytes(4, "big") + (480).to_bytes(4, "big")
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + ihdr + b"\x08\x06\x00\x00\x00").decode()


async def test_a_chrome_started_at_a_higher_scale_still_gives_css_sized_screenshots(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    # Chrome started at 2x renders a scale-1 clip at twice the page's CSS width.
    chrome.screenshot_data = lambda params: _png_of_width(round(1600 * params["clip"]["scale"]))

    shot = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert shot["data_url"] == f"data:image/png;base64,{_png_of_width(800)}"
    assert [p["clip"]["scale"] for p in chrome.sent("Page.captureScreenshot")] == [1, 0.5]
    # The tab's scale is kept: the next screenshot is one capture, already CSS-sized.
    again = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    assert again["data_url"] == shot["data_url"]
    assert [p["clip"]["scale"] for p in chrome.sent("Page.captureScreenshot")] == [1, 0.5, 0.5]


async def test_history_steps_and_their_limits(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.history = {
        "currentIndex": 1,
        "entries": [{"id": 7, "url": "https://8.8.8.8/a"}, {"id": 8, "url": "https://8.8.8.8/b"}],
    }

    back = await _run(chrome, "browser_go_back", {}, tmp_path / "s")
    assert back == {"ok": True, "data": chrome.where}
    assert chrome.sent("Page.navigateToHistoryEntry") == [{"entryId": 7}]
    assert (await _run(chrome, "browser_reload", {}, tmp_path / "s"))["ok"] is True
    assert await _run(chrome, "browser_go_forward", {}, tmp_path / "s") == {
        "ok": False,
        "error": "no next page in this tab",
    }

    # A private page in the history is refused before Chrome steps to it.
    chrome.history["entries"][0]["url"] = "http://10.0.0.1/admin"
    chrome.history["currentIndex"] = 1
    refused = await _run(chrome, "browser_go_back", {}, tmp_path / "s")
    assert refused["ok"] is False
    assert "10.0.0.1" in refused["error"]
    assert chrome.sent("Page.navigateToHistoryEntry") == [{"entryId": 7}]


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("browser_navigate", {"url": "https://8.8.8.8/"}),
        ("browser_reload", {}),
        ("browser_go_back", {}),
    ],
)
async def test_a_navigation_or_history_step_releases_what_the_viewer_holds(
    tmp_path: Path, tool_name: str, args: dict[str, Any]
) -> None:
    from tests.runner.test_chrome_browser import _FakeChrome as _ViewerChrome
    from tests.runner.test_chrome_browser import _finish, _settle, _start_owned

    state_file = tmp_path / "state.json"
    viewer_chrome = _ViewerChrome(targets=[_PAGE])
    viewer, task = await _start_owned(viewer_chrome, state_file, "session-a")
    viewer.say(type="key", event="down", key="Shift", code="ShiftLeft", key_code=16)
    await _settle()
    chrome = _AgentChrome()
    chrome.history = {
        "currentIndex": 1,
        "entries": [{"id": 7, "url": "https://8.8.8.8/a"}, {"id": 8, "url": "https://8.8.8.8/b"}],
    }

    result = await _run(chrome, tool_name, args, state_file)

    assert result["ok"] is True
    # The agent took the tab the viewer shows, and let go of the key held there.
    keys = [(k["type"], k["key"]) for k in viewer_chrome.sent("Input.dispatchKeyEvent")]
    assert keys == [("rawKeyDown", "Shift"), ("keyUp", "Shift")]
    await _finish(viewer, task)


# ── Input ──────────────────────────────────────────────────────────


async def test_click_moves_onto_the_element_measures_again_and_clicks_it(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]

    args = {"ref": 3, "snapshot_id": "s1", "double_click": True}
    assert await _run(chrome, "browser_click", args, tmp_path / "s") == {"ok": True}

    pinned = [p for p in chrome.sent("Runtime.evaluate") if p.get("objectGroup")]
    assert pinned == [
        {
            "expression": "<<agent:pin>>",
            "returnByValue": False,
            "awaitPromise": True,
            "objectGroup": "omnigent-agent-targets",
        }
    ]
    # The steps after pinning run on the pinned node, never on a fresh lookup.
    assert {p["objectId"] for p in chrome.sent("Runtime.callFunctionOn")} == {"node-1"}
    events = [
        (e["type"], e.get("clickCount"), e["buttons"])
        for e in chrome.sent("Input.dispatchMouseEvent")
    ]
    assert events == [
        ("mouseMoved", None, 0),
        ("mousePressed", 1, 1),
        ("mouseReleased", 1, 0),
        ("mousePressed", 2, 1),
        ("mouseReleased", 2, 0),
    ]
    assert chrome.sent("Runtime.releaseObjectGroup") == [{"objectGroup": "omnigent-agent-targets"}]


@pytest.mark.parametrize(
    ("points", "error"),
    [
        ([_point(covered='<div.modal> "Accept"')], 'element is covered by <div.modal> "Accept"'),
        ([_point(tag="select")], "element is a native <select> — set it with browser_type"),
        ([_point(input_type="date")], "an <input type=date> picker — use browser_type"),
        (
            [_point(10, 10), _point(30, 30), _point(50, 50), _point(70, 70)],
            "the element kept moving when the pointer reached it",
        ),
    ],
)
async def test_click_refuses_what_the_desktop_refuses(
    tmp_path: Path, points: list[Any], error: str
) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = points

    result = await _run(chrome, "browser_click", {"selector": "#buy"}, tmp_path / "s")

    assert result["ok"] is False
    assert error in result["error"]
    assert _presses(chrome) == []


async def test_nothing_is_pressed_once_the_page_has_navigated_away(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]
    # The page replaces the document the action started on before the press.
    chrome.new_document_on["Runtime.callFunctionOn"] = "about:blank"

    result = await _run(chrome, "browser_click", {"selector": "#buy"}, tmp_path / "s")

    assert result["ok"] is False
    assert "the page changed (it navigated)" in result["error"]
    assert _presses(chrome) == []


async def test_a_click_that_opens_a_file_picker_is_reported(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]
    chrome.before_answer["Input.dispatchMouseEvent"] = [
        {"method": "Page.fileChooserOpened", "params": {"mode": "selectSingle"}}
    ]

    result = await _run(chrome, "browser_click", {"selector": "#upload"}, tmp_path / "s")

    assert result == {
        "ok": False,
        "error": "the click opened a file picker, which was cancelled: uploading files "
        "isn't supported",
    }
    assert chrome.sent("Page.setInterceptFileChooserDialog") == [{"enabled": True}]


@pytest.mark.parametrize(
    ("mode", "text", "inserted", "keys"),
    [
        ("insert", "Ada", [{"text": "Ada"}], []),
        ("insert", "", [], ["rawKeyDown", "keyUp"]),
        ("set", "2026-03-04", [], []),
    ],
)
async def test_type_confirms_focus_then_inserts_real_text_unless_the_page_set_the_value(
    tmp_path: Path, mode: str, text: str, inserted: list[dict[str, str]], keys: list[str]
) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["type_prepare"] = [{"mode": mode}]
    chrome.page_answers["type_confirm"] = [{"ok": True}]

    result = await _run(chrome, "browser_type", {"ref": 2, "text": text}, tmp_path / "s")

    assert result == {"ok": True}
    assert chrome.sent("Input.insertText") == inserted
    assert [k["type"] for k in chrome.sent("Input.dispatchKeyEvent")] == keys
    expressions = [p.get("expression", "") for p in chrome.sent("Runtime.evaluate")]
    assert any("<<agent:type_confirm>>" in e for e in expressions) is (mode == "insert")


async def test_type_stops_when_focus_moved_before_the_text_went_in(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["type_prepare"] = [{"mode": "insert"}]
    moved = "the page moved focus to another element before typing; nothing was typed"
    chrome.page_answers["type_confirm"] = [RuntimeError(moved)]

    result = await _run(chrome, "browser_type", {"ref": 2, "text": "Ada"}, tmp_path / "s")

    assert result == {"ok": False, "error": moved}
    assert chrome.sent("Input.insertText") == []


async def test_press_key_sends_a_real_key_and_refuses_paste(tmp_path: Path) -> None:
    chrome = _AgentChrome()

    assert await _run(chrome, "browser_press_key", {"key": "Enter"}, tmp_path / "s") == {
        "ok": True
    }
    keys = [(k["type"], k["key"], k.get("text")) for k in chrome.sent("Input.dispatchKeyEvent")]
    assert keys == [("keyDown", "Enter", "\r"), ("keyUp", "Enter", None)]
    pasted = await _run(chrome, "browser_press_key", {"key": "Control+v"}, tmp_path / "s")
    assert pasted == {
        "ok": False,
        "error": "Control+v would paste the user's clipboard; type text with browser_type",
    }


async def test_the_viewer_is_held_back_only_while_the_agent_sends_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent, "_LOAD_WAIT_S", 0.05)
    chrome = _AgentChrome()
    chrome.loads = False
    driving: dict[str, bool] = {}
    original_send = _Connection.send

    async def recording_send(connection: _Connection, message: str) -> None:
        method = json.loads(message)["method"]
        driving.setdefault(method, chrome_browser.agent_is_driving_tab("page-1"))
        await original_send(connection, message)

    monkeypatch.setattr(_Connection, "send", recording_send)
    await _run(chrome, "browser_navigate", {"url": "https://8.8.8.8/"}, tmp_path / "s")

    assert driving["Page.navigate"] is True
    # Waiting for a slow page leaves the viewer free to go back or reload.
    assert driving["Runtime.evaluate"] is False
    assert not chrome_browser.agent_is_driving_tab("page-1")


# ── Degraded paths ─────────────────────────────────────────────────


async def test_tools_host_chrome_does_not_perform_say_so(tmp_path: Path) -> None:
    chrome = _AgentChrome()

    result = await _run(chrome, "browser_drag", {}, tmp_path / "s")

    assert result["ok"] is False
    assert "browser_drag isn't available in the host's Chrome browser yet" in result["error"]
    assert "browser_press_key" in result["error"]
    assert chrome.log == []


async def test_the_agent_waits_out_profile_setup(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"

    def setting_up(state: ChromeBrowserState) -> None:
        state.setup = ChromeBrowserSetup(state=SETUP_RUNNING)

    update_state(state_file, setting_up)
    chrome = _AgentChrome()

    result = await _run(chrome, "browser_snapshot", {}, state_file)

    assert result["ok"] is False
    assert "being set up" in result["error"]
    assert chrome.log == []


async def test_an_unreachable_chrome_is_reported(tmp_path: Path) -> None:
    async def unreachable(_url: str) -> CdpConnection:
        raise ChromeBrowserError(
            "Chrome browser is not reachable", close_code=WS_CLOSE_CHROME_BROWSER_UNREACHABLE
        )

    result = await _run(
        _AgentChrome(), "browser_snapshot", {}, tmp_path / "state.json", connect=unreachable
    )

    assert result == {"ok": False, "error": "Chrome browser is not reachable"}


@pytest.mark.parametrize("failure", ["receive", "send"])
async def test_chrome_going_away_mid_action_is_reported(tmp_path: Path, failure: str) -> None:
    chrome = _AgentChrome()
    # The connection drops while a command waits, or is already closed when one is sent.
    if failure == "receive":
        chrome.disconnect_on = {"Page.captureScreenshot"}
    else:
        chrome.closed_on = {"Page.captureScreenshot"}

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result == {"ok": False, "error": "the host's Chrome disconnected"}


# ── One action at a time, and only pages the agent may see ──────────


async def test_a_sessions_actions_run_one_at_a_time(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["type_prepare"] = [{"mode": "insert"}]
    # A slow insert gives a second action every chance to cut in.
    chrome.slow["Input.insertText"] = 0.05

    first, second = await asyncio.gather(
        _run(chrome, "browser_type", {"ref": 2, "text": "Ada"}, tmp_path / "s"),
        _run(chrome, "browser_type", {"ref": 3, "text": "Grace"}, tmp_path / "s"),
    )

    assert first == second == {"ok": True}
    actions = [c for c in chrome.connections if not c.is_watch()]
    spans = [
        [i for i, (connection, _) in enumerate(chrome.log) if connection is action]
        for action in actions
    ]
    # The second action starts only after the first one's last command.
    assert max(spans[0]) < min(spans[1])


async def test_the_watch_keeps_file_pickers_intercepted_between_actions(tmp_path: Path) -> None:
    chrome = _AgentChrome()

    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    # One watch per tab, which outlives the actions.
    assert chrome.sent("Page.setInterceptFileChooserDialog", watch=True) == [{"enabled": True}]
    assert chrome.sent("Network.enable", watch=True) == [{}]


def _page_one_is_hidden() -> bool:
    """Whether the watch on page-1 has heard enough to hide its first document."""
    watch = chrome_browser_agent_watch._watches.get("page-1")
    document = watch._documents.get("loader-1") if watch is not None else None
    return document is not None and document.error is not None


def _document_response(url: str, ip: str | None, **fields: Any) -> dict[str, Any]:
    response: dict[str, Any] = {"url": url}
    if ip is not None:
        response["remoteIPAddress"] = ip
    base = {"type": "Document", "frameId": "main-frame", "loaderId": "loader-1"}
    return {**base, **fields, "response": response}


async def _realistic_chrome(monkeypatch: pytest.MonkeyPatch) -> _AgentChrome:
    """Chrome's real order, with the production wait for the watch's record."""
    monkeypatch.setattr(chrome_browser_agent_watch, "_RECORD_WAIT_S", 0.5)
    chrome = _AgentChrome()
    chrome.realistic = True
    return chrome


async def test_in_chromes_order_a_public_page_loads_and_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chrome = await _realistic_chrome(monkeypatch)

    navigated = await _run(
        chrome, "browser_navigate", {"url": "https://8.8.8.8/a"}, tmp_path / "s"
    )
    # The watch heard the response only after the action saw the load: it waited for it.
    snapshot = await _run(chrome, "browser_snapshot", {}, tmp_path / "s")

    assert navigated == {
        "ok": True,
        "data": {"url": "https://8.8.8.8/a", "title": "Page", "final_url": "https://8.8.8.8/a"},
    }
    assert snapshot["ok"] is True
    # The load waited for the watch to let its request through.
    assert len(chrome.sent("Fetch.continueRequest", watch=True)) == 1


async def test_in_chromes_order_a_name_that_connects_privately_is_withheld(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def public_for_the_runner(hostname: str) -> list[str]:
        return ["8.8.8.8"]

    monkeypatch.setattr(agent_navigation_policy, "resolve_host_addresses", public_for_the_runner)
    chrome = await _realistic_chrome(monkeypatch)
    # Chrome's own lookup of the same name lands on the LAN (a rebinding answer).
    chrome.addresses["rebind.example.com"] = "10.0.0.7"

    navigated = await _run(
        chrome, "browser_navigate", {"url": "https://rebind.example.com/"}, tmp_path / "s"
    )

    assert navigated["ok"] is False
    assert 'host "rebind.example.com" connected to a non-public address' in navigated["error"]
    # The page was sent away: what the agent sees next is the watch's blank page.
    await poll_until_async(lambda: chrome.frame_url == "about:blank", timeout_s=5)
    assert (await _run(chrome, "browser_snapshot", {}, tmp_path / "s"))["ok"] is True


async def test_in_chromes_order_a_navigation_the_watch_refuses_never_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    resolved = 0

    async def private_on_second_look(hostname: str) -> list[str]:
        # The action's check sees a public answer; the watch's, a moment later, doesn't.
        nonlocal resolved
        resolved += 1
        return ["8.8.8.8"] if resolved == 1 else ["10.0.0.9"]

    monkeypatch.setattr(agent_navigation_policy, "resolve_host_addresses", private_on_second_look)
    chrome = await _realistic_chrome(monkeypatch)

    navigated = await _run(
        chrome, "browser_navigate", {"url": "https://flip.example.com/"}, tmp_path / "s"
    )

    assert navigated == {
        "ok": False,
        "error": "the page redirected to a blocked address: navigation blocked: "
        'host "flip.example.com" does not resolve to a public address',
    }
    assert chrome.sent("Fetch.continueRequest", watch=True) == []
    assert len(chrome.sent("Fetch.failRequest", watch=True)) == 1
    assert chrome.frame_url != "https://flip.example.com/"


async def test_a_redirect_through_a_private_address_hides_the_page_it_ends_on(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    chrome.frame_url = "https://8.8.8.8/"
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    # The page's load went through a hop that connected to the LAN, then ended publicly.
    hop = {"url": "https://hop.example.com/", "remoteIPAddress": "10.0.0.9", "status": 302}
    chrome.network(
        "Network.requestWillBeSent",
        {
            "type": "Document",
            "frameId": "main-frame",
            "loaderId": "loader-1",
            "request": {"url": chrome.frame_url},
            "redirectResponse": hop,
        },
    )
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.8.8"))
    await poll_until_async(_page_one_is_hidden, timeout_s=5)

    result = await _run(chrome, "browser_snapshot", {}, tmp_path / "s")

    assert result["ok"] is False
    assert 'host "hop.example.com" connected to a non-public address' in result["error"]


async def test_a_page_that_connected_to_a_private_address_between_actions_is_not_shown(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    chrome.frame_url = "https://rebind.example.com/"
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    # Between actions the page reloads itself; its name now resolves to the LAN.
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "10.0.0.7"))
    await poll_until_async(_page_one_is_hidden, timeout_s=5)

    result = await _run(chrome, "browser_snapshot", {}, tmp_path / "s")

    assert result == {
        "ok": False,
        "error": "this tab shows a page agents can't open (navigation blocked: host "
        '"rebind.example.com" connected to a non-public address); navigate it elsewhere first',
    }
    # Leaving the page is still allowed.
    chrome.frame_url = "https://8.8.8.8/"
    chrome.loader_ids = ["loader-2"]
    next_page = _document_response(chrome.frame_url, "8.8.8.8", loaderId="loader-2")
    chrome.network("Network.responseReceived", next_page)
    assert (await _run(chrome, "browser_navigate", {"url": "https://8.8.8.8/"}, tmp_path / "s"))[
        "ok"
    ] is True


async def test_a_page_that_loaded_from_a_private_address_is_not_handed_back(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    chrome.frame_url = "https://8.8.8.8/"
    image = {
        "type": "Image",
        "frameId": "main-frame",
        "loaderId": "loader-1",
        "response": {"url": "http://169.254.169.254/latest", "remoteIPAddress": "169.254.169.254"},
    }
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.8.8"))
    chrome.network("Network.responseReceived", image)
    await poll_until_async(_page_one_is_hidden, timeout_s=5)

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result["ok"] is False
    assert 'host "169.254.169.254" connected to a non-public address' in result["error"]


async def test_a_page_the_watch_never_saw_load_is_not_shown(tmp_path: Path) -> None:
    # It loaded before the agent's first action, e.g. from an address that has
    # since started resolving publicly: today's DNS says nothing about its bytes.
    chrome = _AgentChrome()
    chrome.frame_url = "https://93.184.216.34/news"

    result = await _run(chrome, "browser_snapshot", {}, tmp_path / "s")

    assert result == {
        "ok": False,
        "error": "this tab shows a page agents can't open (the agent hasn't seen where this "
        "page was loaded from; reload it with browser_reload, or navigate to it, first); "
        "navigate it elsewhere first",
    }
    assert chrome.sent("Runtime.evaluate") == []
    # Reloading lets the watch see where it comes from.
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.4.4"))
    assert (await _run(chrome, "browser_reload", {}, tmp_path / "s"))["ok"] is True


async def test_a_websocket_to_a_private_host_hides_its_page(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.frame_url = "https://8.8.8.8/"
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.8.8"))
    chrome.network("Network.webSocketCreated", {"requestId": "w", "url": "ws://10.0.0.9/feed"})
    await poll_until_async(_page_one_is_hidden, timeout_s=5)

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result["ok"] is False
    assert "opened a WebSocket the agent may not" in result["error"]
    # Between actions the tab is the owner's: the page is hidden, not closed.
    assert chrome.sent("Page.navigate", watch=True) == []


@pytest.mark.parametrize(
    ("event", "params", "reason"),
    [
        (
            "Network.webSocketCreated",
            {"requestId": "w", "url": "ws://10.0.0.9/feed"},
            "opened a WebSocket the agent may not",
        ),
        (
            "Network.responseReceived",
            {
                "type": "Fetch",
                "frameId": "main-frame",
                "loaderId": "loader-1",
                "response": {"url": "https://api.example.com/", "remoteIPAddress": "10.0.0.9"},
            },
            'host "api.example.com" connected to a non-public address',
        ),
    ],
)
async def test_a_page_reaching_a_private_address_during_an_action_is_cancelled(
    tmp_path: Path, event: str, params: dict[str, Any], reason: str
) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]
    # The click's page script reaches the address; the watch hears of it mid-action.
    chrome.network_on["Runtime.callFunctionOn"] = [(event, params)]
    chrome.slow["Input.dispatchMouseEvent"] = 0.02

    result = await _run(chrome, "browser_click", {"selector": "#go"}, tmp_path / "s")

    assert result["ok"] is False
    assert result["error"].startswith("the page reached an address agents can't open (")
    assert reason in result["error"]
    assert result["error"].endswith("so it was closed")
    assert chrome.sent("Page.navigate", watch=True) == [
        {"url": "about:blank"},  # blanked before use, as no page opened it
        {"url": "about:blank"},  # sent away, which ends the page's connections
    ]


@pytest.mark.parametrize(
    ("tool_name", "args", "script", "transport"),
    [
        ("browser_click", {"selector": "#go"}, "locate", "Runtime.callFunctionOn"),
        ("browser_snapshot", {}, "snapshot", "Runtime.evaluate"),
    ],
)
async def test_what_a_page_throws_after_reaching_a_private_address_isnt_handed_back(
    tmp_path: Path, tool_name: str, args: dict[str, Any], script: str, transport: str
) -> None:
    chrome = _AgentChrome()
    # The page read something from a private address, and throws it as its error.
    chrome.page_answers[script] = [RuntimeError("SENTINEL private response body")]
    private = {
        "type": "Fetch",
        "frameId": "main-frame",
        "loaderId": "loader-1",
        "response": {"url": "https://api.example.com/", "remoteIPAddress": "10.0.0.9"},
    }
    chrome.network_on[transport] = [("Network.responseReceived", private)]

    result = await _run(chrome, tool_name, args, tmp_path / "s")

    assert result["ok"] is False
    assert "SENTINEL" not in result["error"]
    assert result["error"].startswith("the page reached an address agents can't open (")


async def test_what_a_page_throws_on_a_page_it_may_show_still_reaches_the_agent(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [RuntimeError("Element is not focusable")]

    result = await _run(chrome, "browser_click", {"selector": "#go"}, tmp_path / "s")

    assert result == {"ok": False, "error": "Element is not focusable"}


async def test_a_closed_tab_is_forgotten(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    assert chrome_browser_agent._agent_tabs == {"session-a": "page-1"}

    chrome.network("Inspector.detached", {"reason": "target_closed"})
    await poll_until_async(lambda: not chrome_browser_agent._agent_tabs, timeout_s=5)

    assert chrome_browser_agent._agent_tabs == {}
    assert chrome_browser_agent_watch._watches == {}
    # The watch's own connection is released with it.
    watches = [connection for connection in chrome.connections if connection.is_watch()]
    assert [connection.closed for connection in watches] == [True]


async def test_turning_host_chrome_off_stops_its_tab_watches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chrome = _AgentChrome()
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    assert chrome_browser_agent_watch.has_tab_watches()
    _host_owns_chrome(monkeypatch, tmp_path / "state.json")

    # The server restarted with the feature off; the runner reconnected.
    async with _info_client({"chrome_browser": False}, []) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is False

    assert not chrome_browser_agent_watch.has_tab_watches()
    assert [c.closed for c in chrome.connections if c.is_watch()] == [True]


async def test_modifiers_held_for_a_refused_key_are_released(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    # Shift's keydown handler focuses a native dropdown, whose popup Enter would open.
    chrome.page_answers["key_target"] = [
        {"tag": "input", "input_type": "text"},
        {"tag": "select", "input_type": None},
    ]

    result = await _run(chrome, "browser_press_key", {"key": "Shift+Enter"}, tmp_path / "s")

    assert result["ok"] is False
    assert "would open its popup" in result["error"]
    keys = [(k["type"], k["key"]) for k in chrome.sent("Input.dispatchKeyEvent")]
    assert keys == [("rawKeyDown", "Shift"), ("keyUp", "Shift")]


@pytest.mark.parametrize(
    ("states", "result"),
    [
        ([{"checked": False}, {"checked": True}], {"ok": True, "data": {"checked": True}}),
        (
            [{"checked": False}],
            {"ok": False, "error": "clicking did not change its state; it is still unchecked"},
        ),
    ],
)
async def test_check_presses_the_box_and_waits_for_its_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    states: list[dict[str, Any]],
    result: dict[str, Any],
) -> None:
    monkeypatch.setattr(chrome_browser_agent_input, "_CHECK_POLL_S", 0)
    chrome = _AgentChrome()
    chrome.page_answers["check_target"] = [{"x": 12, "y": 34}]
    chrome.page_answers["check_state"] = states

    assert await _run(chrome, "browser_check", {"selector": "#agree"}, tmp_path / "s") == result
    assert [(e["x"], e["y"]) for e in _presses(chrome)] == [(12, 34)]


async def test_scroll_falls_back_to_scrolling_the_container_directly(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["scroll_target"] = [{"room": True, "x": None, "y": None}]
    chrome.page_answers["scroll"] = [{"scroll_x": 0, "scroll_y": 400, "at_end": False}]

    result = await _run(chrome, "browser_scroll", {"direction": "down"}, tmp_path / "s")

    assert result == {"ok": True, "data": {"scroll_x": 0, "scroll_y": 400, "at_end": False}}
    assert [e for e in chrome.sent("Input.dispatchMouseEvent") if e["type"] == "mouseWheel"] == []


async def test_a_wheel_that_scrolled_the_page_behind_the_container_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("_SCROLL_POLL_S", "_SCROLL_START_WAIT_S"):
        monkeypatch.setattr(chrome_browser_agent_input, name, 0)
    chrome = _AgentChrome()
    target = {"room": True, "x": 10, "y": 20, "delta": 300, "vertical": True, "pos": 0, "max": 900}
    chrome.page_answers["scroll_target"] = [target]
    chrome.page_answers["scroll_state"] = [
        {"pos": 0, "max": 900, "outer_moved": "the page", "container": "<div.list>"}
    ]

    result = await _run(
        chrome, "browser_scroll", {"selector": ".list", "direction": "down"}, tmp_path / "s"
    )

    assert result == {
        "ok": False,
        "error": "the wheel scrolled the page, not just <div.list>; take a snapshot to see "
        "where the page is",
    }


async def test_a_page_script_answering_after_the_actions_time_sends_no_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent, "_ACTION_DEADLINE_S", 0.05)
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]
    # The page stalls in locate until the action's time has run out.
    chrome.slow["Runtime.callFunctionOn"] = 0.1

    result = await _run(chrome, "browser_click", {"selector": "#buy"}, tmp_path / "s")

    assert result["ok"] is False
    assert "action's time ran out" in result["error"]
    assert chrome.sent("Input.dispatchMouseEvent") == []
    chrome.slow.clear()
    monkeypatch.setattr(chrome_browser_agent, "_ACTION_DEADLINE_S", 20.0)
    assert await _run(chrome, "browser_click", {"selector": "#buy"}, tmp_path / "s") == {
        "ok": True
    }


async def test_a_targeted_shortcut_refused_after_its_modifier_releases_it(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    moved = "the page moved focus to another element before the key press; nothing was pressed"
    # Focus holds when checked first, then Shift's keydown handler moves it.
    chrome.page_answers["focus_confirm"] = [{"ok": True}, RuntimeError(moved)]

    result = await _run(chrome, "browser_press_key", {"key": "Shift+a", "ref": 2}, tmp_path / "s")

    assert result == {"ok": False, "error": moved}
    keys = [(k["type"], k["key"]) for k in chrome.sent("Input.dispatchKeyEvent")]
    assert keys == [("rawKeyDown", "Shift"), ("keyUp", "Shift")]
    chrome.page_answers["focus_confirm"] = [{"ok": True}]
    assert await _run(chrome, "browser_press_key", {"key": "a", "ref": 2}, tmp_path / "s") == {
        "ok": True
    }


# ── Only the host's own Chrome, only while watched ──────────────────


@pytest.mark.parametrize(
    ("launch_error", "host_pid", "error"),
    [
        (
            "port 9222 is taken by another program",
            _BROWSER_PID,
            "the host couldn't start its Chrome: port 9222 is taken by another program",
        ),
        (None, 999, "isn't the one the host started"),
        (None, None, "isn't the one the host started"),
    ],
)
async def test_a_chrome_the_host_did_not_start_is_never_driven(
    tmp_path: Path, launch_error: str | None, host_pid: int | None, error: str
) -> None:
    # Something answers on the host's port, but it isn't the Chrome the host started.
    state_file = tmp_path / "state.json"
    write_state(state_file, ChromeBrowserState(launch_error=launch_error))
    chrome = _AgentChrome()

    result = await _run(chrome, "browser_snapshot", {}, state_file, host_pid=host_pid)

    assert result["ok"] is False
    assert error in result["error"]
    assert chrome.sent("Target.attachToTarget") == []
    assert chrome.sent("Target.getTargets") == []


async def test_a_watch_that_ends_mid_action_approves_nothing(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    chrome.frame_url = "https://8.8.8.8/"
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.8.8"))
    # Only the watch's connection goes away, while the screenshot is taken.
    chrome.network_on["Page.captureScreenshot"] = [("Inspector.detached", {"reason": "gone"})]
    chrome.slow["Page.captureScreenshot"] = 0.02

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result["ok"] is False
    assert "the runner stopped watching this tab" in result["error"]


async def test_a_websocket_still_being_checked_keeps_the_page_from_the_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    never = asyncio.Event()

    async def stalled_resolver(hostname: str) -> list[str]:
        await never.wait()
        return ["8.8.8.8"]

    monkeypatch.setattr(agent_navigation_policy, "resolve_host_addresses", stalled_resolver)
    chrome = _AgentChrome()
    chrome.frame_url = "https://8.8.8.8/"
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.8.8"))
    chrome.network(
        "Network.webSocketCreated", {"requestId": "w", "url": "wss://feed.example.com/"}
    )
    watch = chrome_browser_agent_watch._watches["page-1"]
    await poll_until_async(lambda: watch._websocket_checks, timeout_s=5)

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result["ok"] is False
    assert "WebSocket the runner is still checking" in result["error"]


@pytest.mark.parametrize("child_type", ["iframe", "worker"])
async def test_cross_site_frames_and_workers_are_vetted_too(
    tmp_path: Path, child_type: str
) -> None:
    chrome = _AgentChrome()
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    watch = next(c for c in chrome.connections if c.is_watch())
    # A cross-site frame, or a worker, attaches to the watch's session, paused.
    child = {"sessionId": "child-1", "targetInfo": {"targetId": "frame-2", "type": child_type}}
    chrome.network("Target.attachedToTarget", child)

    def watch_sent(method: str) -> bool:
        return any(
            c["method"] == method and c.get("sessionId") == "child-1"
            for connection, c in chrome.log
            if connection is watch
        )

    await poll_until_async(lambda: watch_sent("Runtime.runIfWaitingForDebugger"), timeout_s=5)
    assert watch_sent("Fetch.enable")
    paused = {
        "requestId": "r-9",
        "request": {"url": "http://169.254.169.254/latest"},
        "resourceType": "Document",
        "frameId": "frame-2",
    }
    watch.emit("Fetch.requestPaused", paused, "child-1")

    await poll_until_async(lambda: watch_sent("Fetch.failRequest"), timeout_s=5)


async def test_a_blank_pop_up_is_refused_and_a_blank_tab_no_page_opened_is_started_afresh(
    tmp_path: Path,
) -> None:
    # A private app's window.open('') pop-up, filled where no markup check sees it.
    chrome = _AgentChrome()
    chrome.frame_url = "about:blank"
    chrome.opener = "page-0"

    for tool_name in ("browser_snapshot", "browser_screenshot"):
        refused = await _run(chrome, tool_name, {}, tmp_path / "s")
        assert refused["ok"] is False
        assert "another page may have written into" in refused["error"]
    # Left as its opener made it, and nothing read from it.
    assert chrome.sent("Page.navigate", watch=True) == []
    assert chrome.sent("Page.captureScreenshot") == []
    assert not [p for p in chrome.sent("Runtime.evaluate") if "snapshot" in p["expression"]]

    # A tab no page opened is blanked by the watch, which nothing else can write into.
    chrome.opener = None
    shot = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    assert shot["ok"] is True, shot
    assert chrome.sent("Page.navigate", watch=True) == [{"url": "about:blank"}]
    assert len(chrome.sent("Page.captureScreenshot")) == 1

    # A page puts a blank page of its own there during the capture: it isn't handed back.
    chrome.new_document_on["Page.captureScreenshot"] = "about:blank"
    swapped = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    assert len(chrome.sent("Page.captureScreenshot")) == 2
    assert swapped["ok"] is False
    assert "data_url" not in swapped
    assert "another page may have written into" in swapped["error"]


async def test_the_watch_waits_for_chrome_to_show_its_blank_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_watch, "_RECORD_WAIT_S", 0.5)
    chrome = _AgentChrome()
    chrome.frame_url = "about:blank"
    # Chrome answers the navigation, then shows the page a moment later.
    chrome.blank_commit_delay = 0.05

    assert (await _run(chrome, "browser_screenshot", {}, tmp_path / "s"))["ok"] is True
    assert len(chrome.sent("Page.captureScreenshot")) == 1


@pytest.mark.parametrize("chrome_blanks", ["never", "too_late"])
async def test_a_blank_page_chrome_hasnt_shown_yet_keeps_the_tab_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, chrome_blanks: str
) -> None:
    monkeypatch.setattr(chrome_browser_agent_watch, "_RECORD_WAIT_S", 0.05)
    chrome = _AgentChrome()
    chrome.frame_url = "about:blank"
    chrome.blank_refused = chrome_blanks == "never"
    chrome.blank_commit_delay = 0.3 if chrome_blanks == "too_late" else 0.0

    refused = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    # The blank page another page may have filled is still the one showing.
    assert refused["ok"] is False
    assert "another page may have written into" in refused["error"]
    assert chrome.sent("Page.captureScreenshot") == []
    if chrome_blanks == "too_late":
        # Once Chrome shows the watch's blank page, it is the agent's to use.
        await poll_until_async(lambda: chrome.loader_ids == ["blank-1"], timeout_s=5)
        assert (await _run(chrome, "browser_screenshot", {}, tmp_path / "s"))["ok"] is True
        assert chrome.sent("Page.navigate", watch=True) == [{"url": "about:blank"}]


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:9/json/list", "http://localhost:9/json/version", "http://[::1]:9/json"],
)
async def test_the_host_chromes_devtools_address_is_never_the_agents_to_open(
    tmp_path: Path, url: str
) -> None:
    chrome = _AgentChrome()

    result = await _run(chrome, "browser_navigate", {"url": url}, tmp_path / "s")

    assert result == {
        "ok": False,
        "error": "navigation blocked: that's the address of the host Chrome's DevTools",
    }
    assert chrome.sent("Page.navigate") == []
    # Other local ports stay open to the agent, as previews.
    local = await _run(
        chrome, "browser_navigate", {"url": "http://127.0.0.1:3000/"}, tmp_path / "s"
    )
    assert local["ok"] is True


@pytest.mark.parametrize(
    "features",
    [
        {"chrome_browser": False},
        # The tab's flag on, the agent flag off (its default).
        {"chrome_browser": True, "chrome_browser_agent_tools": False},
    ],
)
async def test_the_off_path_opens_nothing_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, features: dict[str, bool]
) -> None:
    state_file = tmp_path / "state.json"
    _host_owns_chrome(monkeypatch, state_file)
    connections: list[str] = []

    async def counting_connect(url: str) -> CdpConnection:
        connections.append(url)
        return _AgentChrome().connect()

    monkeypatch.setattr(chrome_browser_agent, "connect_cdp", counting_connect)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"features": features})
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(respond)
    async with httpx.AsyncClient(base_url="http://server", transport=transport) as client:
        await _execute_browser_tool(
            "browser_click",
            {"ref": 1},
            server_client=client,
            conversation_id="c",
            agent_spec=_spec(),
        )

    # With the flag off, no DevTools connection and no state write happen.
    assert connections == []
    assert not state_file.exists()


class _Server:
    """The runner's server: features, session labels, and the desktop relay."""

    def __init__(self) -> None:
        self.features = {"chrome_browser": True, "chrome_browser_agent_tools": True}
        self.labels: dict[str, str] | None = {"omnigent.browser_agent_tools": "on"}
        self.relayed: list[str] = []
        self.relayed_bodies: list[dict[str, Any]] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"features": self.features})
        if request.url.path.endswith("/labels"):
            if self.labels is None:
                return httpx.Response(503)
            return httpx.Response(200, json={"labels": self.labels})
        self.relayed.append(request.url.path)
        if request.url.path.endswith("/browser/action_request"):
            self.relayed_bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "from": "desktop"})


async def test_a_pi_native_session_keeps_its_browser_tools_on_the_desktop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pi registers its tools once, at launch, so routing must not change under it."""
    from omnigent.runner.tool_dispatch import execute_tool

    _host_owns_chrome(monkeypatch, tmp_path / "state.json")
    connections: list[str] = []

    async def counting_connect(url: str) -> CdpConnection:
        connections.append(url)
        return _AgentChrome().connect()

    monkeypatch.setattr(chrome_browser_agent, "connect_cdp", counting_connect)
    server = _Server()
    transport = httpx.MockTransport(server.respond)
    async with httpx.AsyncClient(base_url="http://server", transport=transport) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is True
        output = await execute_tool(
            tool_name="browser_navigate",
            arguments=json.dumps({"url": "https://8.8.8.8/"}),
            server_client=client,
            agent_spec=_spec(),
            conversation_id="session-a",
            effective_harness="pi-native",
        )

    assert json.loads(output) == {"ok": True, "from": "desktop"}
    assert server.relayed == ["/v1/sessions/session-a/browser/action_request"]
    assert connections == []


async def _dispatch_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, chrome: _AgentChrome
) -> None:
    _host_owns_chrome(monkeypatch, tmp_path / "state.json")
    (tmp_path / "chrome.pid").write_text(str(_BROWSER_PID))

    async def fake_connect(_url: str) -> CdpConnection:
        return chrome.connect()

    monkeypatch.setattr(chrome_browser_agent, "connect_cdp", fake_connect)


async def test_a_live_turn_off_reaches_an_idle_watch_through_its_timer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_routing, "_LIVE_RECHECK_S", 0.05)
    chrome = _AgentChrome()
    await _dispatch_with(monkeypatch, tmp_path, chrome)
    server = _Server()
    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(server.respond)
    ) as client:
        await _execute_browser_tool(
            "browser_screenshot",
            {},
            server_client=client,
            conversation_id="session-a",
            agent_spec=_spec(),
        )
        assert chrome_browser_agent_watch.has_tab_watches()
        watch = next(c for c in chrome.connections if c.is_watch())
        before = len(chrome.log)
        # The provider turns it off; no message or reconnect tells the runner.
        server.features["chrome_browser_agent_tools"] = False
        await poll_until_async(lambda: watch.closed, timeout_s=5)

    assert not chrome_browser_agent_watch.has_tab_watches()
    blanked = [
        c["params"]
        for conn, c in chrome.log[before:]
        if conn is watch and c["method"] == "Page.navigate"
    ]
    assert blanked == [{"url": "about:blank"}]
    # With no watch left, the timer has stopped.
    await poll_until_async(lambda: chrome_browser_agent_routing._flag_watchdog.done(), timeout_s=5)


async def test_a_live_turn_off_reaches_a_running_turn_on_its_next_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_routing, "_LIVE_RECHECK_S", 0)
    chrome = _AgentChrome()
    await _dispatch_with(monkeypatch, tmp_path, chrome)
    server = _Server()
    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(server.respond)
    ) as client:

        async def dispatch() -> str:
            return await _execute_browser_tool(
                "browser_screenshot",
                {},
                server_client=client,
                conversation_id="session-a",
                agent_spec=_spec(),
            )

        await dispatch()
        assert server.relayed == []
        server.features["chrome_browser_agent_tools"] = False
        # The same turn's next call: the stale answer is read again and found off.
        assert json.loads(await dispatch()) == {"ok": True, "from": "desktop"}

    assert server.relayed == ["/v1/sessions/session-a/browser/action_request"]
    assert not chrome_browser_agent_watch.has_tab_watches()
    assert all(c.closed for c in chrome.connections if c.is_watch())


async def test_nothing_reads_the_flags_or_runs_a_timer_while_off_or_unwatched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_routing, "_LIVE_RECHECK_S", 0)
    _host_owns_chrome(monkeypatch, tmp_path / "state.json")
    requests: list[str] = []
    async with _info_client(
        {"chrome_browser": True, "chrome_browser_agent_tools": False}, requests
    ) as client:
        for _ in range(3):
            assert await host_chrome_browser_enabled(client, _spec()) is False
        # Off: one read, never again however stale.
        assert requests == ["/v1/info"]
        # On but nothing watched: no timer starts.
        chrome_browser_agent_routing.watch_the_flag(client)
        assert chrome_browser_agent_routing._flag_watchdog is None


async def test_dispatch_runs_the_real_action_where_the_session_allows_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "state.json"
    _host_owns_chrome(monkeypatch, state_file)
    (tmp_path / "chrome.pid").write_text(str(_BROWSER_PID))
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]

    async def fake_connect(_url: str) -> CdpConnection:
        return chrome.connect()

    monkeypatch.setattr(chrome_browser_agent, "connect_cdp", fake_connect)
    server = _Server()
    transport = httpx.MockTransport(server.respond)
    async with httpx.AsyncClient(base_url="http://server", transport=transport) as client:

        async def dispatch(tool: str, args: dict[str, Any], spec: AgentSpec | None = None) -> str:
            return await _execute_browser_tool(
                tool,
                args,
                server_client=client,
                conversation_id="session-a",
                agent_spec=spec or _spec(),
            )

        navigated = json.loads(await dispatch("browser_navigate", {"url": "https://8.8.8.8/"}))
        assert navigated["ok"] is True
        assert chrome.sent("Page.navigate") == [{"url": "https://8.8.8.8/"}]
        assert read_state(state_file).tabs == {"session-a": ["page-1"]}
        # A screenshot takes the shared native-image transport.
        chrome.screenshot_data = _TINY_PNG_BASE64
        replay = tool_result_content_blocks(await dispatch("browser_screenshot", {}))
        assert replay.blocks is not None

        # With the desktop's switch off, only the basic tools, without click's options.
        server.labels = {"omnigent.browser_agent_tools": "trusted"}
        for tool, args in (
            ("browser_press_key", {"key": "Enter"}),
            ("browser_click", {"selector": "#go", "button": "right"}),
            ("browser_click", {"selector": "#go", "double_click": True}),
        ):
            refused = json.loads(await dispatch(tool, args))
            assert refused["ok"] is False
            assert "switched off" in refused["error"]
        assert chrome.sent("Input.dispatchMouseEvent") == []
        assert chrome.sent("Input.dispatchKeyEvent") == []
        assert json.loads(await dispatch("browser_click", {"selector": "#go"})) == {"ok": True}
        # A label lookup that fails counts as the switch off.
        server.labels = None
        assert (
            "switched off"
            in json.loads(await dispatch("browser_press_key", {"key": "a"}))["error"]
        )
        assert server.relayed == []

        # A tool host Chrome doesn't perform, or a sandboxed agent, goes to the desktop app.
        await dispatch("browser_drag", {})
        await dispatch("browser_click", {"ref": 1}, _spec(_RESTRICTED_SANDBOXES[-1]))
        assert server.relayed == ["/v1/sessions/session-a/browser/action_request"] * 2
        # The server restarted with the feature off: after the reconnect, the desktop again.
        server.features = {"chrome_browser": False}
        invalidate_server_features(client)
        await dispatch("browser_click", {"ref": 1})
        assert len(server.relayed) == 3


async def test_a_capture_is_withheld_when_its_page_reached_a_private_address_first(
    tmp_path: Path,
) -> None:
    # The screenshot's answer comes right after a response Chrome got from the LAN
    # (a name that resolved privately for it); the watch hasn't heard of it yet.
    chrome = _AgentChrome()
    chrome.screenshot_data = _TINY_PNG_BASE64
    private = {
        "type": "Image",
        "frameId": "main-frame",
        "loaderId": "loader-1",
        "response": {"url": "https://cdn.example.com/a.png", "remoteIPAddress": "10.0.0.8"},
    }
    chrome.before_answer["Page.captureScreenshot"] = [
        {"method": "Network.responseReceived", "params": private}
    ]

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result == {
        "ok": False,
        "error": "the page reached an address agents can't open (navigation blocked: host "
        '"cdn.example.com" connected to a non-public address), so it was closed',
    }
    assert {"url": "about:blank"} in chrome.sent("Page.navigate")


async def test_a_failed_feature_refresh_counts_as_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _host_owns_chrome(monkeypatch, tmp_path / "state.json")
    answers = [
        httpx.Response(
            200, json={"features": {"chrome_browser": True, "chrome_browser_agent_tools": True}}
        ),
        httpx.Response(503),
    ]
    transport = httpx.MockTransport(lambda request: answers.pop(0))
    async with httpx.AsyncClient(base_url="http://server", transport=transport) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is True
        # The runner reconnected and the server can't say: it may have turned it off.
        invalidate_server_features(client)
        assert await host_chrome_browser_enabled(client, _spec()) is False


async def test_an_action_admitted_before_a_shutdown_starts_no_watch_after_it(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    # Another action is under way, still listing tabs, when host Chrome turns off.
    chrome.targets = [_PAGE, _OTHER_PAGE]
    chrome.refused_targets = {"page-1"}
    chrome.slow["Target.getTargets"] = 0.05
    action = asyncio.create_task(_run(chrome, "browser_screenshot", {}, tmp_path / "t"))
    await poll_until_async(lambda: chrome.slow and len(chrome.connections) >= 3, timeout_s=5)
    await chrome_browser_agent_watch.close_tab_watches()

    result = await action

    assert result == {"ok": False, "error": "host Chrome was turned off for agents; try again"}
    assert not chrome_browser_agent_watch.has_tab_watches()
    watches = [c for c in chrome.connections if c.is_watch()]
    assert watches and all(c.closed for c in watches)
    # Once it's back on, a fresh watch starts.
    chrome.slow.clear()
    assert (await _run(chrome, "browser_screenshot", {}, tmp_path / "t"))["ok"] is True
    assert chrome_browser_agent_watch.has_tab_watches()


async def test_an_off_answer_stops_a_first_action_still_setting_up(tmp_path: Path) -> None:
    chrome = _AgentChrome()
    # The session's first action is still listing tabs: no watch exists yet.
    chrome.slow["Target.getTargets"] = 0.05
    action = asyncio.create_task(_run(chrome, "browser_screenshot", {}, tmp_path / "s"))
    await poll_until_async(
        lambda: any(c["method"] == "Target.getTargets" for _, c in chrome.log), timeout_s=5
    )
    assert not chrome_browser_agent_watch.has_tab_watches()

    # The server's next message says host Chrome is off for agents.
    await apply_host_chrome_answer(None, False)
    result = await action

    assert result == {"ok": False, "error": "host Chrome was turned off for agents; try again"}
    assert not chrome_browser_agent_watch.has_tab_watches()
    assert not any(c.is_watch() for c in chrome.connections)


async def test_an_off_answer_during_the_label_lookup_refuses_the_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chrome = _AgentChrome()
    await _dispatch_with(monkeypatch, tmp_path, chrome)
    looking_up = asyncio.Event()
    answer = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            features = {"chrome_browser": True, "chrome_browser_agent_tools": True}
            return httpx.Response(200, json={"features": features})
        looking_up.set()
        await answer.wait()
        return httpx.Response(200, json={"labels": {"omnigent.browser_agent_tools": "on"}})

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(respond)
    ) as client:
        call = asyncio.create_task(
            _execute_browser_tool(
                "browser_click",
                {"selector": "#go"},
                server_client=client,
                conversation_id="session-a",
                agent_spec=_spec(),
            )
        )
        await asyncio.wait_for(looking_up.wait(), timeout=5)
        # The server's off answer arrives while the session's labels are read.
        await apply_host_chrome_answer(client, False)
        answer.set()
        result = json.loads(await call)

    assert result == {"ok": False, "error": "host Chrome was turned off for agents; try again"}
    # Nothing reached Chrome or the host's state.
    assert chrome.connections == []
    assert not (tmp_path / "state.json").exists()
    assert not chrome_browser_agent_watch.has_tab_watches()


async def test_watch_creation_and_shutdown_never_interleave(tmp_path: Path) -> None:
    chrome = _AgentChrome(targets=[_PAGE, _OTHER_PAGE])
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    # A second session's first action starts a watch while every watch is closed.
    chrome.slow["Network.enable"] = 0.05

    async def second_session() -> dict[str, Any]:
        output = await run_host_chrome_browser_action(
            "browser_screenshot",
            {},
            session_id="session-b",
            cdp_url=_CDP_URL,
            state_file=tmp_path / "s",
            connect=lambda _url: _connected(chrome),
            mode="on",
        )
        return json.loads(output)

    results = await asyncio.gather(
        second_session(), chrome_browser_agent_watch.close_tab_watches()
    )

    # However they interleave, no watch is left running unregistered.
    registered = set(chrome_browser_agent_watch._watches.values())
    for connection in chrome.connections:
        if connection.is_watch():
            owned = any(w._cdp._transport is connection for w in registered)
            assert connection.closed or owned
    del results


async def _connected(chrome: _AgentChrome) -> CdpConnection:
    return chrome.connect()


async def test_a_response_with_no_connected_address_is_judged_by_its_url(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    chrome.frame_url = "https://8.8.8.8/"
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.8.8"))
    # From a cache or a service worker: no address, but a private URL.
    cached = {
        "type": "Image",
        "frameId": "main-frame",
        "loaderId": "loader-1",
        "response": {"url": "http://10.0.0.5/logo.png", "fromDiskCache": True},
    }
    chrome.network("Network.responseReceived", cached)
    await poll_until_async(_page_one_is_hidden, timeout_s=5)

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result["ok"] is False
    assert 'host "10.0.0.5" is a loopback/internal host' in result["error"]
    # The watch asks Chrome to fetch afresh, so responses carry their address.
    assert chrome.sent("Network.setCacheDisabled", watch=True) == [{"cacheDisabled": True}]


async def test_slow_setup_counts_against_the_actions_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent, "_ACTION_DEADLINE_S", 0.05)
    monkeypatch.setattr(chrome_browser_agent, "_LOAD_WAIT_S", 0)
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]
    # Each setup reply arrives, but slowly: together they outlast the action's time.
    chrome.slow["Target.getTargets"] = 0.1

    result = await _run(chrome, "browser_click", {"selector": "#go"}, tmp_path / "s")

    assert result["ok"] is False
    assert "action's time ran out" in result["error"]
    assert chrome.sent("Input.dispatchMouseEvent") == []
    chrome.slow.clear()
    monkeypatch.setattr(chrome_browser_agent, "_ACTION_DEADLINE_S", 20.0)
    monkeypatch.setattr(chrome_browser_agent, "_LOAD_WAIT_S", 15.0)
    assert await _run(chrome, "browser_click", {"selector": "#go"}, tmp_path / "s") == {"ok": True}


@pytest.mark.parametrize(
    ("url", "answer"),
    [
        ("http://192.168.1.1/admin", "Fetch.failRequest"),
        ("http://127.0.0.1:9/json/list", "Fetch.failRequest"),
        ("https://8.8.8.8/news", "Fetch.continueRequest"),
    ],
)
async def test_requests_between_actions_wait_for_the_policy_before_they_are_sent(
    tmp_path: Path, url: str, answer: str
) -> None:
    # No action is running: the page itself (or the owner, browsing) asks for the address.
    chrome = _AgentChrome()
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    chrome.network(
        "Fetch.requestPaused",
        {"requestId": "r-5", "request": {"url": url}, "resourceType": "Document"},
    )

    await poll_until_async(lambda: chrome.sent(answer, watch=True), timeout_s=5)

    other = {"Fetch.failRequest", "Fetch.continueRequest"} - {answer}
    assert chrome.sent(other.pop(), watch=True) == []
    assert chrome.sent(answer, watch=True)[0]["requestId"] == "r-5"


async def test_a_frame_whose_guard_cannot_be_installed_stays_paused_and_hides_its_page(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    chrome.frame_url = "https://8.8.8.8/"
    await _run(chrome, "browser_screenshot", {}, tmp_path / "s")
    chrome.network("Network.responseReceived", _document_response(chrome.frame_url, "8.8.8.8"))
    # Chrome refuses to intercept a new frame's requests.
    chrome.fail_in_children = {"Fetch.enable"}
    child = {"sessionId": "child-1", "targetInfo": {"targetId": "frame-2", "type": "iframe"}}
    chrome.network("Target.attachedToTarget", child)
    await poll_until_async(_page_one_is_hidden, timeout_s=5)

    result = await _run(chrome, "browser_screenshot", {}, tmp_path / "s")

    assert result["ok"] is False
    assert "couldn't hold one of this page's frames or workers" in result["error"]
    # Never let run unguarded.
    resumed = [
        c
        for _, c in chrome.log
        if c["method"] == "Runtime.runIfWaitingForDebugger" and c.get("sessionId") == "child-1"
    ]
    assert resumed == []


async def test_the_agent_flag_turned_off_and_on_live_is_heard_from_the_servers_messages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "state.json"
    _host_owns_chrome(monkeypatch, state_file)
    requests: list[str] = []
    features = {"chrome_browser": True, "chrome_browser_agent_tools": True}
    async with _info_client(features, requests) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is True
        chrome = _AgentChrome()
        output = await run_host_chrome_browser_action(
            "browser_screenshot",
            {},
            session_id="session-a",
            cdp_url=_CDP_URL,
            state_file=_pid_beside(state_file),
            connect=lambda _url: _connected(chrome),
            mode="on",
        )
        assert json.loads(output)["ok"] is True
        assert chrome_browser_agent_watch.has_tab_watches()

        # Only the agent flag goes off, live: the server's next message says so.
        await apply_host_chrome_answer(client, False)
        assert not chrome_browser_agent_watch.has_tab_watches()
        assert [c.closed for c in chrome.connections if c.is_watch()] == [True]
        assert await host_chrome_browser_enabled(client, _spec()) is False
        # An older server's message, without the answer, changes nothing.
        await apply_host_chrome_answer(client, None)
        assert await host_chrome_browser_enabled(client, _spec()) is False
        # And back on.
        await apply_host_chrome_answer(client, True)
        assert await host_chrome_browser_enabled(client, _spec()) is True
        # One read, when the runner connected; every change came on a message.
        assert requests == ["/v1/info"]


@pytest.mark.parametrize("reason", ["evicted", "turned_off", "failed_read", "runner_stopped"])
async def test_a_tab_whose_watch_closes_is_sent_to_a_blank_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reason: str
) -> None:
    """No page an agent used keeps running in the host's Chrome without the guard."""
    state_file = tmp_path / "state.json"
    _host_owns_chrome(monkeypatch, state_file)
    write_state(state_file, ChromeBrowserState(tabs={"session-b": ["page-2"]}))
    features = {"chrome_browser": True, "chrome_browser_agent_tools": True}
    failing = False

    def respond(request: httpx.Request) -> httpx.Response:
        if failing:
            return httpx.Response(503)
        return httpx.Response(200, json={"features": features})

    chrome = _AgentChrome(targets=[_PAGE, _OTHER_PAGE])

    async def act(session_id: str) -> None:
        output = await run_host_chrome_browser_action(
            "browser_screenshot",
            {},
            session_id=session_id,
            cdp_url=_CDP_URL,
            state_file=_pid_beside(state_file),
            connect=lambda _url: _connected(chrome),
            mode="on",
        )
        assert json.loads(output)["ok"] is True

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(respond)
    ) as client:
        assert await host_chrome_browser_enabled(client, _spec()) is True
        await act("session-a")
        first_watch = next(c for c in chrome.connections if c.is_watch())
        before = len(chrome.log)
        if reason == "evicted":
            monkeypatch.setattr(chrome_browser_agent_watch, "_MAX_WATCHES", 1)
            await act("session-b")
        elif reason == "turned_off":
            await apply_host_chrome_answer(client, False)
        elif reason == "failed_read":
            # The runner reconnected, and the server's answer couldn't be read.
            failing = True
            invalidate_server_features(client)
            await refresh_host_chrome_after_reconnect(client)
        else:
            await chrome_browser_agent_watch.close_tab_watches()

    blanked = [
        command["params"]
        for connection, command in chrome.log[before:]
        if connection is first_watch and command["method"] == "Page.navigate"
    ]
    assert blanked == [{"url": "about:blank"}]
    assert first_watch.closed
    assert "page-1" not in chrome_browser_agent_watch._watches


async def _watch_holding(
    monkeypatch: pytest.MonkeyPatch, chrome: _AgentChrome, tmp_path: Path, held: list[str]
) -> chrome_browser_agent_watch.TabWatch:
    """A watched tab whose requests *held* are still waiting on a lookup."""
    never = asyncio.Event()

    async def stalled(hostname: str) -> list[str]:
        await never.wait()
        return ["8.8.8.8"]

    monkeypatch.setattr(agent_navigation_policy, "resolve_host_addresses", stalled)
    assert (await _run(chrome, "browser_screenshot", {}, tmp_path / "s"))["ok"] is True
    watch = chrome_browser_agent_watch._watches["page-1"]
    for request_id in held:
        paused = {"requestId": request_id, "resourceType": "Image", "frameId": "main-frame"}
        chrome.network(
            "Fetch.requestPaused", {**paused, "request": {"url": "https://a.example.com/"}}
        )
    await poll_until_async(lambda: set(held) <= set(watch._paused), timeout_s=5)
    return watch


def _watch_commands(chrome: _AgentChrome, since: int) -> list[tuple[str, dict[str, Any]]]:
    return [
        (command["method"], command.get("params", {}))
        for connection, command in chrome.log[since:]
        if connection.is_watch() and command["method"] in {"Fetch.failRequest", "Page.navigate"}
    ]


async def test_a_hung_blank_page_doesnt_let_held_requests_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_watch, "_RELEASE_TIMEOUT_S", 0.05)
    chrome = _AgentChrome()
    await _watch_holding(monkeypatch, chrome, tmp_path, ["held-1"])
    before = len(chrome.log)
    # The page's beforeunload never lets the blank page load.
    chrome.slow["Page.navigate"] = 5

    await asyncio.wait_for(chrome_browser_agent_watch.close_tab_watches(), timeout=2)

    # Refused first, then the page ended; the guard went once the navigate timed out.
    assert _watch_commands(chrome, before) == [
        ("Fetch.failRequest", {"requestId": "held-1", "errorReason": "BlockedByClient"}),
        ("Page.navigate", {"url": "about:blank"}),
    ]
    assert all(c.closed for c in chrome.connections if c.is_watch())


async def test_one_held_request_chrome_wont_refuse_doesnt_release_the_others(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chrome = _AgentChrome()
    await _watch_holding(monkeypatch, chrome, tmp_path, ["held-1", "held-2"])
    chrome.refuse_failing = {"held-1"}
    before = len(chrome.log)

    await chrome_browser_agent_watch.close_tab_watches()

    assert _watch_commands(chrome, before) == [
        ("Fetch.failRequest", {"requestId": "held-1", "errorReason": "BlockedByClient"}),
        ("Fetch.failRequest", {"requestId": "held-2", "errorReason": "BlockedByClient"}),
        ("Page.navigate", {"url": "about:blank"}),
    ]
    assert chrome.sent("Fetch.continueRequest", watch=True) == []


async def test_a_navigation_waiting_on_dns_never_starts_once_its_guard_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_watch, "_RETIRE_WAIT_S", 0.05)
    resolving = asyncio.Event()
    answer = asyncio.Event()

    async def stalled_resolver(hostname: str) -> list[str]:
        resolving.set()
        await answer.wait()
        return ["8.8.8.8"]

    monkeypatch.setattr(agent_navigation_policy, "resolve_host_addresses", stalled_resolver)
    chrome = _AgentChrome()
    navigate = asyncio.create_task(
        _run(chrome, "browser_navigate", {"url": "https://slow.example.com/"}, tmp_path / "s")
    )
    await asyncio.wait_for(resolving.wait(), timeout=5)

    # Shutdown outlasts its wait for the action; then the name resolves.
    await chrome_browser_agent_watch.close_tab_watches()
    answer.set()
    result = await navigate

    assert result["ok"] is False
    assert "the runner stopped guarding this tab" in result["error"]
    assert chrome.sent("Page.navigate") == []
    # The watch stopped the tab's loading before letting it go.
    assert chrome.sent("Page.navigate", watch=True) == [{"url": "about:blank"}]


async def test_requests_after_the_guard_retires_are_refused_not_let_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_watch, "_RETIRE_WAIT_S", 0.3)
    answer = asyncio.Event()

    async def stalled_resolver(hostname: str) -> list[str]:
        await answer.wait()
        return ["8.8.8.8"]

    monkeypatch.setattr(agent_navigation_policy, "resolve_host_addresses", stalled_resolver)
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]
    chrome.slow["Runtime.callFunctionOn"] = 0.2
    click = asyncio.create_task(_run(chrome, "browser_click", {"selector": "#go"}, tmp_path / "s"))
    await poll_until_async(
        lambda: any(c["method"] == "Runtime.callFunctionOn" for _, c in chrome.log), timeout_s=5
    )
    watch = chrome_browser_agent_watch._watches["page-1"]

    def paused(request_id: str, url: str) -> dict[str, Any]:
        return {
            "requestId": request_id,
            "resourceType": "Document",
            "frameId": "main-frame",
            "request": {"url": url},
        }

    # A navigation the page started is still waiting on its name when shutdown begins.
    chrome.network("Fetch.requestPaused", paused("held", "https://held.example.com/"))
    await poll_until_async(lambda: "held" in watch._paused, timeout_s=5)
    before = len(chrome.log)
    closing = asyncio.create_task(chrome_browser_agent_watch.close_tab_watches())
    await poll_until_async(lambda: watch.ended, timeout_s=5)
    # A redirect arrives after the guard retired, before it closes.
    chrome.network("Fetch.requestPaused", paused("redirect", "https://8.8.8.8/next"))
    await closing
    answer.set()
    await click

    failed = {p["requestId"] for p in chrome.sent("Fetch.failRequest", watch=True)}
    continued = {p["requestId"] for p in chrome.sent("Fetch.continueRequest", watch=True)}
    assert failed == {"held", "redirect"}
    assert continued.isdisjoint(failed)
    assert chrome.sent("Page.navigate", watch=True, since=before) == [{"url": "about:blank"}]


@pytest.mark.parametrize("answer", [True, False, None])
def test_the_session_init_envelope_carries_the_servers_chrome_browser_answers(
    answer: bool | None,
) -> None:
    from omnigent.entities import Conversation
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PAYLOAD_KEY,
        build_runner_session_init_payload,
        parse_runner_session_init_envelope,
    )

    conversation = Conversation(
        id="conv_x",
        agent_id="ag_x",
        runner_id="runner_x",
        created_at=0,
        updated_at=0,
        root_conversation_id="conv_x",
    )
    payload = build_runner_session_init_payload(
        conversation,
        server_version="0.0.0-test",
        chrome_browser_agent_tools=answer,
        chrome_browser=answer,
    )
    if answer is None:
        # An older server leaves them out.
        payload[SESSION_INIT_PAYLOAD_KEY].pop("chrome_browser_agent_tools", None)
        payload[SESSION_INIT_PAYLOAD_KEY].pop("chrome_browser", None)
    envelope = parse_runner_session_init_envelope(payload)
    assert envelope is not None
    assert envelope.chrome_browser_agent_tools is answer
    assert envelope.chrome_browser is answer


def _pid_beside(state_file: Path) -> Path:
    (state_file.parent / "chrome.pid").write_text(str(_BROWSER_PID))
    return state_file


async def test_a_watch_an_action_is_using_is_not_evicted_at_the_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_watch, "_MAX_WATCHES", 1)
    state_file = tmp_path / "state.json"
    write_state(state_file, ChromeBrowserState(tabs={"session-b": ["page-2"]}))
    chrome = _AgentChrome(targets=[_PAGE, _OTHER_PAGE])
    chrome.page_answers["locate"] = [_point()]
    # Session A's click is in its page script when session B's first action arrives.
    script_started = asyncio.Event()
    release_script = asyncio.Event()
    original_send = _Connection.send

    async def hold_script(connection: _Connection, message: str) -> None:
        if (
            json.loads(message)["method"] == "Runtime.callFunctionOn"
            and not script_started.is_set()
        ):
            script_started.set()
            await release_script.wait()
        await original_send(connection, message)

    monkeypatch.setattr(_Connection, "send", hold_script)

    async def as_b() -> dict[str, Any]:
        try:
            await asyncio.wait_for(script_started.wait(), timeout=5)
            output = await run_host_chrome_browser_action(
                "browser_screenshot",
                {},
                session_id="session-b",
                cdp_url=_CDP_URL,
                state_file=state_file,
                connect=lambda _url: _connected(chrome),
                mode="on",
            )
            return json.loads(output)
        finally:
            release_script.set()

    clicked, shot = await asyncio.gather(
        _run(chrome, "browser_click", {"selector": "#go"}, state_file), as_b()
    )

    assert clicked == {"ok": True}
    assert shot["ok"] is True
    # A's guard stayed while A acted.
    first_watch = next(c for c in chrome.connections if c.is_watch())
    assert not first_watch.closed
    # Once the burst is over the registry is back within its cap.
    assert list(chrome_browser_agent_watch._watches) == ["page-1"]


async def test_the_cap_lets_the_least_recently_used_watch_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(chrome_browser_agent_watch, "_MAX_WATCHES", 2)
    third_page = {**_OTHER_PAGE, "targetId": "page-3"}
    chrome = _AgentChrome(targets=[_PAGE, _OTHER_PAGE, third_page])
    state_file = tmp_path / "s"
    write_state(
        state_file,
        ChromeBrowserState(
            tabs={"session-a": ["page-1"], "session-b": ["page-2"], "session-c": ["page-3"]}
        ),
    )

    async def act(session_id: str) -> None:
        output = await run_host_chrome_browser_action(
            "browser_screenshot",
            {},
            session_id=session_id,
            cdp_url=_CDP_URL,
            state_file=state_file,
            connect=lambda _url: _connected(chrome),
            mode="on",
        )
        assert json.loads(output)["ok"] is True

    (state_file.parent / "chrome.pid").write_text(str(_BROWSER_PID))
    await act("session-a")
    await act("session-b")
    # Session A acts again, so B's watch is now the least recently used.
    await act("session-a")
    await act("session-c")

    assert list(chrome_browser_agent_watch._watches) == ["page-1", "page-3"]


async def test_a_shutdown_mid_action_stops_its_input_before_the_guard_goes(
    tmp_path: Path,
) -> None:
    chrome = _AgentChrome()
    chrome.page_answers["locate"] = [_point()]
    chrome.slow["Runtime.callFunctionOn"] = 0.1
    click = asyncio.create_task(_run(chrome, "browser_click", {"selector": "#go"}, tmp_path / "s"))
    await poll_until_async(
        lambda: any(c["method"] == "Runtime.callFunctionOn" for _, c in chrome.log), timeout_s=5
    )

    await chrome_browser_agent_watch.close_tab_watches()
    result = await click

    # Retiring ends the watch before it closes, so the action sees that first.
    assert result["ok"] is False
    assert "the runner stopped guarding this tab" in result["error"]
    assert _presses(chrome) == []
    assert [c.closed for c in chrome.connections if c.is_watch()] == [True]
