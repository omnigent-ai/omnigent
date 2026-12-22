"""A stand-in Chrome process for the host-owned Chrome tests.

Run as ``python fake_chrome.py --remote-debugging-port=N --user-data-dir=DIR ...``.
Like Chrome it refuses a profile another process has locked, holds
``SingletonLock`` while running, and serves ``/json/version``,
``/json/close/<id>`` and a browser-level DevTools WebSocket that answers the
Target and Page commands the runner bridge sends, and records
``Browser.setPermission`` grants in :data:`PERMISSIONS_FILE`, with a revocation
when a client that granted one leaves, as Chrome takes its grants back then. It
opens one ``about:blank`` tab at startup, as Chrome does.

With ``--remote-debugging-pipe`` it is the visible setup window instead: DevTools
on fds 3 and 4, one tab on the start URL, and once the host enables target
discovery it plays the user's part named by ``--fake-setup=``. The first tab is
in the ``--profile-directory`` profile, ``Default`` without one.

- ``switch_profile``: a work-account sign-in. The first tab closes, a tab in
  ``Profile 1`` opens, then lands on :data:`DONE_URL`.
- ``switch_without_account``: as ``switch_profile``, but no account is signed in.
- ``switch_and_wait``: as ``switch_profile``, but the new tab stays on a sign-in page,
  then writes :data:`SWITCHED_MARKER` in the profile folder.
- ``switch_then_error``: signs ``Profile 1`` in and closes the first tab, then
  answers ``Target.getTargets`` with an error, as a Chrome in trouble may.
- ``retitle``: the first tab's title keeps changing, with no page change; it writes
  :data:`RETITLED_MARKER` in the profile folder at the first change.
- ``done_in_first_profile``: the first tab lands on :data:`DONE_URL` in its
  profile, then the window closes; no account.
- ``sign_in_in_place``: an expired sign-in redone in the first tab's profile,
  which lands on :data:`DONE_URL` there and stays signed in.
- ``sign_in_then_close``: signs ``Default`` in, then the window closes.
- ``close_window``: the window closes with no account, then writes
  :data:`WINDOW_CLOSED_MARKER` in the profile folder.
- ``die``: Chrome crashes.
- ``idle`` (default): nothing happens.

It writes ``Local State`` as it exits, as Chrome does, naming the signed-in profile.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sys
from http import HTTPStatus
from pathlib import Path
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.http11 import Request, Response

DONE_URL = "https://done.example.com/home"
# Each ``Browser.setPermission`` the headless browser took, one JSON line per grant, and
# ``{"revoked": true}`` when a client that granted leaves.
PERMISSIONS_FILE = "fake-permissions.jsonl"
# While this file is in the profile folder, ``Browser.setPermission`` gets no answer and is
# recorded as ``{"withheld": true}``, as from a Chrome that's slow to answer.
PERMISSIONS_HOLD_FILE = "fake-permissions-hold"
SWITCH_DELAY_S = 0.3
WINDOW_CLOSED_MARKER = "fake-window-closed"
SWITCHED_MARKER = "fake-switched"
RETITLED_MARKER = "fake-retitled"


def _flag(name: str, default: str | None = None) -> str:
    prefix = f"--{name}="
    found = next((arg[len(prefix) :] for arg in sys.argv[1:] if arg.startswith(prefix)), default)
    if found is None:
        raise SystemExit(f"missing --{name}")
    return found


class _Browser:
    def __init__(self, port: int, profile: Path) -> None:
        self.port = port
        self.profile = profile
        self.targets: dict[str, dict[str, Any]] = {}
        self.connections: set[ServerConnection] = set()
        self._next = 0
        self.create("about:blank")

    def create(self, url: str, opener_id: str | None = None) -> str:
        self._next += 1
        target_id = f"T{os.getpid()}-{self._next}"
        self.targets[target_id] = {
            "targetId": target_id,
            "type": "page",
            "title": "",
            "url": url,
        }
        if opener_id:
            self.targets[target_id]["openerId"] = opener_id
        return target_id

    def http(self, _connection: ServerConnection, request: Request) -> Response | None:
        if request.path == "/json/version":
            body = {"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/browser/fake"}
            return _connection.respond(HTTPStatus.OK, json.dumps(body))
        if request.path.startswith("/json/close/"):
            target_id = request.path.rsplit("/", 1)[1]
            found = self.targets.pop(target_id, None) is not None
            return _connection.respond(
                HTTPStatus.OK if found else HTTPStatus.NOT_FOUND, "Target is closing"
            )
        return None

    async def devtools(self, connection: ServerConnection) -> None:
        self.connections.add(connection)
        granted = False
        try:
            async for raw in connection:
                command = json.loads(raw)
                if (
                    command["method"] == "Browser.setPermission"
                    and (self.profile / PERMISSIONS_HOLD_FILE).exists()
                ):
                    with (self.profile / PERMISSIONS_FILE).open("a", encoding="utf-8") as held:
                        held.write(json.dumps({"withheld": True}) + "\n")
                    continue
                granted = granted or command["method"] == "Browser.setPermission"
                result = self._result(command["method"], command.get("params", {}))
                await connection.send(json.dumps({"id": command["id"], "result": result}))
        finally:
            self.connections.discard(connection)
            if granted:
                with (self.profile / PERMISSIONS_FILE).open("a", encoding="utf-8") as revoked:
                    revoked.write(json.dumps({"revoked": True}) + "\n")

    def _result(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "Target.getTargets":
            return {"targetInfos": list(self.targets.values())}
        if method == "Target.createTarget":
            # openerId is a test hook: it stands in for a page's window.open.
            url = str(params.get("url", "about:blank"))
            return {"targetId": self.create(url, params.get("openerId"))}
        if method == "Target.closeTarget":
            return {"success": self.targets.pop(str(params.get("targetId")), None) is not None}
        if method == "Target.attachToTarget":
            return {"sessionId": f"S-{params['targetId']}"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main"}}}
        if method == "Page.getNavigationHistory":
            return {"currentIndex": 0, "entries": [{"id": 1, "url": "about:blank", "title": ""}]}
        if method == "Browser.setPermission":
            with (self.profile / PERMISSIONS_FILE).open("a", encoding="utf-8") as granted:
                granted.write(json.dumps(params) + "\n")
        return {}


class _SetupWindow:
    """The visible setup Chrome, driven over the DevTools pipe."""

    def __init__(
        self, profile: Path, start_url: str, script: str, stop: asyncio.Event, first_profile: str
    ) -> None:
        self.profile = profile
        self.first_profile = first_profile
        self.script = script
        self.stop = stop
        self.targets: dict[str, dict[str, Any]] = {}
        self.signed_in: str | None = None
        # Target.getTargets answers with an error, once the script says so.
        self.failing = False
        self._discovering = False
        self._played = False
        self._next = 0
        self.create(start_url, first_profile)

    def create(self, url: str, profile_name: str) -> str:
        self._next += 1
        target_id = f"P{os.getpid()}-{self._next}"
        self.targets[target_id] = {
            "targetId": target_id,
            "type": "page",
            "title": "",
            "url": url,
            "browserContextId": profile_name,
        }
        return target_id

    def send(self, message: dict[str, Any]) -> None:
        os.write(4, json.dumps(message).encode() + b"\0")

    def event(self, method: str, params: dict[str, Any]) -> None:
        if self._discovering:
            self.send({"method": method, "params": params})

    def close_tab(self, target_id: str) -> None:
        self.targets.pop(target_id, None)
        self.event("Target.targetDestroyed", {"targetId": target_id})

    def open_tab(self, url: str, profile_name: str) -> str:
        target_id = self.create(url, profile_name)
        self.event("Target.targetCreated", {"targetInfo": self.targets[target_id]})
        return target_id

    def navigate(self, target_id: str, url: str) -> None:
        self.targets[target_id]["url"] = url
        self.event("Target.targetInfoChanged", {"targetInfo": self.targets[target_id]})

    async def play(self) -> None:
        await asyncio.sleep(SWITCH_DELAY_S)
        first = next(iter(self.targets))
        if self.script in {"switch_profile", "switch_without_account", "switch_and_wait"}:
            if self.script != "switch_without_account":
                self.signed_in = "Profile 1"
            self.close_tab(first)
            await asyncio.sleep(SWITCH_DELAY_S)
            second = self.open_tab("https://sso.example.com/consent", "Profile 1")
            if self.script == "switch_and_wait":
                (self.profile / SWITCHED_MARKER).touch()
            else:
                await asyncio.sleep(SWITCH_DELAY_S)
                self.navigate(second, DONE_URL)
        elif self.script == "sign_in_in_place":
            self.signed_in = self.first_profile
            self.navigate(first, DONE_URL)
        elif self.script == "done_in_first_profile":
            self.navigate(first, DONE_URL)
            await asyncio.sleep(SWITCH_DELAY_S)
            self.close_tab(first)
        elif self.script == "switch_then_error":
            self.signed_in = "Profile 1"
            self.failing = True
            self.close_tab(first)
        elif self.script == "sign_in_then_close":
            self.signed_in = "Default"
            self.close_tab(first)
        elif self.script == "close_window":
            self.close_tab(first)
            (self.profile / WINDOW_CLOSED_MARKER).touch()
        elif self.script == "die":
            os._exit(1)
        elif self.script == "retitle":
            while first in self.targets:
                await asyncio.sleep(0.1)
                self.targets[first]["title"] = f"Signing in {self._next}"
                self._next += 1
                self.event("Target.targetInfoChanged", {"targetInfo": self.targets[first]})
                (self.profile / RETITLED_MARKER).touch()

    def handle(self, command: dict[str, Any]) -> None:
        method = command["method"]
        result: dict[str, Any] = {}
        if method == "Target.setDiscoverTargets":
            self._discovering = True
        elif method == "Target.getTargets":
            result = {"targetInfos": list(self.targets.values())}
        elif method == "Browser.close":
            self.stop.set()
        if self.failing and method == "Target.getTargets":
            self.send({"id": command["id"], "error": {"message": "Internal error"}})
        else:
            self.send({"id": command["id"], "result": result})
        if self._discovering and not self._played:
            self._played = True
            asyncio.get_running_loop().create_task(self.play())

    def write_local_state(self) -> None:
        # As Chrome does: other profiles' entries stay, and the last one used is named.
        try:
            before = json.loads((self.profile / "Local State").read_text(encoding="utf-8"))
            info_cache = dict(before["profile"]["info_cache"])
        except (OSError, ValueError, KeyError, TypeError):
            info_cache = {}
        info_cache.setdefault("Default", {})
        if self.signed_in is not None:
            info_cache[self.signed_in] = {"user_name": "user@example.com"}
        last_used = self.signed_in or self.first_profile
        local_state = {"profile": {"info_cache": info_cache, "last_used": last_used}}
        (self.profile / "Local State").write_text(json.dumps(local_state), encoding="utf-8")


async def _serve_pipe(window: _SetupWindow) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(3, "rb", 0)
    )
    try:
        while True:
            window.handle(json.loads((await reader.readuntil(b"\0"))[:-1]))
    except asyncio.IncompleteReadError:
        window.stop.set()


async def _main() -> None:
    profile = Path(_flag("user-data-dir"))
    lock = profile / "SingletonLock"
    if lock.is_symlink():
        # Real Chrome hands off to the process holding the lock; the tests
        # expect the host to have cleared a stale one first.
        print("profile is locked", file=sys.stderr)
        sys.exit(21)
    os.symlink(f"{socket.gethostname()}-{os.getpid()}", lock)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        if "--remote-debugging-pipe" in sys.argv:
            window = _SetupWindow(
                profile,
                sys.argv[-1],
                _flag("fake-setup", "idle"),
                stop,
                _flag("profile-directory", "Default"),
            )
            pipe = loop.create_task(_serve_pipe(window))
            await stop.wait()
            pipe.cancel()
            window.write_local_state()
            return
        port = int(_flag("remote-debugging-port"))
        browser = _Browser(port, profile)
        async with serve(browser.devtools, "127.0.0.1", port, process_request=browser.http):
            await stop.wait()
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(_main())
