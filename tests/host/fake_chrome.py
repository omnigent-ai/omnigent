"""A stand-in Chrome process for the host-owned Chrome tests.

Run as ``python fake_chrome.py --remote-debugging-port=N --user-data-dir=DIR ...``.
Like Chrome it refuses a profile another process has locked, holds
``SingletonLock`` while running, and serves ``/json/version``,
``/json/close/<id>`` and a browser-level DevTools WebSocket that answers the
Target and Page commands the runner bridge sends.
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


def _flag(name: str) -> str:
    prefix = f"--{name}="
    return next(arg[len(prefix) :] for arg in sys.argv[1:] if arg.startswith(prefix))


class _Browser:
    def __init__(self, port: int) -> None:
        self.port = port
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
        try:
            async for raw in connection:
                command = json.loads(raw)
                result = self._result(command["method"], command.get("params", {}))
                await connection.send(json.dumps({"id": command["id"], "result": result}))
        finally:
            self.connections.discard(connection)

    def _result(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "Target.getTargets":
            return {"targetInfos": list(self.targets.values())}
        if method == "Target.createTarget":
            # openerId is a test hook: it stands in for a page's window.open.
            url = str(params.get("url", "about:blank"))
            return {"targetId": self.create(url, params.get("openerId"))}
        if method == "Target.attachToTarget":
            return {"sessionId": f"S-{params['targetId']}"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main"}}}
        if method == "Page.getNavigationHistory":
            return {"currentIndex": 0, "entries": [{"id": 1, "url": "about:blank", "title": ""}]}
        return {}


async def _main() -> None:
    port = int(_flag("remote-debugging-port"))
    profile = Path(_flag("user-data-dir"))
    lock = profile / "SingletonLock"
    if lock.is_symlink():
        # Real Chrome hands off to the process holding the lock; the tests
        # expect the host to have cleared a stale one first.
        print("profile is locked", file=sys.stderr)
        sys.exit(21)
    os.symlink(f"{socket.gethostname()}-{os.getpid()}", lock)
    browser = _Browser(port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        async with serve(browser.devtools, "127.0.0.1", port, process_request=browser.http):
            await stop.wait()
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(_main())
