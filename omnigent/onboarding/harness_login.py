"""Supported harness login and logout process integrations."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import urlparse

_RPC_TIMEOUT_S = 10.0
# Enough of a harness's stderr to quote the line it exited with.
_STDERR_TAIL_BYTES = 8192


@dataclass(frozen=True)
class CodexDeviceLogin:
    """Public device-code fields returned by Codex app-server."""

    login_id: str
    verification_url: str
    user_code: str


class AppServerError(RuntimeError):
    """A JSON-RPC error answer from a harness's app-server.

    The message stays generic; the harness's own text is kept in :attr:`detail`
    for callers that know it is safe to show.
    """

    def __init__(self, binary: str, method: str, code: int | None, detail: str | None) -> None:
        super().__init__(f"{binary} app-server rejected {method}")
        self.method = method
        self.code = code
        self.detail = detail


class AppServerSession:
    """One ``<binary> app-server`` driven over stdio JSON-RPC (Codex's protocol)."""

    def __init__(self, binary: str = "codex") -> None:
        self._binary = binary
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._next_id = 1

    @property
    def pid(self) -> int | None:
        """Return the app-server PID while this session owns one."""
        return self._process.pid if self._process is not None else None

    async def stderr_text(self, *, wait_s: float = 1.0) -> str:
        """Return the end of the app-server's stderr, once it exits or after *wait_s*.

        :param wait_s: How long to wait for an exiting process to finish writing.
        :returns: The decoded tail, e.g. the line a harness printed before exiting.
        """
        task = self._stderr
        if task is not None and not task.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_s)
        return self._stderr_tail.decode(errors="replace")

    async def start_app_server(self) -> None:
        """Spawn and initialize the underlying app-server."""
        binary = shutil.which(self._binary)
        if binary is None:
            raise RuntimeError(f"{self._binary} is not installed")
        self._process = await asyncio.create_subprocess_exec(
            binary,
            "app-server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._reader = asyncio.create_task(self._reader_loop())
        self._stderr = asyncio.create_task(self._drain_stderr())
        await self.request(
            "initialize",
            {
                "clientInfo": {"name": "omnigent", "version": "0.1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        await self.notify("initialized")

    async def wait_completed(self, login_id: str) -> tuple[bool, str | None]:
        """Wait for the matching account/login/completed notification."""
        while True:
            event = await self._events.get()
            if event is None:
                return False, f"{self._binary} app-server disconnected"
            if event.get("method") != "account/login/completed":
                continue
            params = event.get("params")
            if not isinstance(params, dict) or params.get("loginId") != login_id:
                continue
            success = params.get("success") is True
            error = params.get("error")
            return success, error if isinstance(error, str) and error else None

    async def request(
        self, method: str, params: dict[str, object], *, timeout_s: float = _RPC_TIMEOUT_S
    ) -> dict[str, Any]:
        """Send one bounded JSON-RPC request.

        :param timeout_s: How long to wait for the answer; long-running methods pass more.
        :raises AppServerError: When the app-server answers with an error.
        """
        process = self._process
        if process is None or process.stdin is None:
            raise RuntimeError(f"{self._binary} app-server is not running")
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            process.stdin.write(
                (
                    json.dumps({"id": request_id, "method": method, "params": params}) + "\n"
                ).encode()
            )
            await process.stdin.drain()
            response = await asyncio.wait_for(future, timeout=timeout_s)
        finally:
            self._pending.pop(request_id, None)
        if error := response.get("error"):
            code = error.get("code") if isinstance(error, dict) else None
            detail = error.get("message") if isinstance(error, dict) else None
            raise AppServerError(
                self._binary,
                method,
                code if isinstance(code, int) else None,
                detail if isinstance(detail, str) and detail else None,
            )
        result = response.get("result")
        return cast(dict[str, Any], result) if isinstance(result, dict) else {}

    async def notify(self, method: str) -> None:
        """Send a JSON-RPC notification."""
        process = self._process
        if process is None or process.stdin is None:
            raise RuntimeError(f"{self._binary} app-server is not running")
        process.stdin.write((json.dumps({"method": method}) + "\n").encode())
        await process.stdin.drain()

    async def close(self) -> None:
        """Stop the app-server and settle every waiter."""
        process = self._process
        self._process = None
        if process is not None and process.returncode is None:
            process.terminate()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=2)
            if process.returncode is None:
                process.kill()
                await process.wait()
        for task in (self._reader, self._stderr):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._reader = None
        self._stderr = None

    async def _reader_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            while line := await process.stdout.readline():
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                request_id = message.get("id")
                if isinstance(request_id, int):
                    future = self._pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result(cast(dict[str, Any], message))
                elif isinstance(message.get("method"), str):
                    self._events.put_nowait(cast(dict[str, Any], message))
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(
                        ConnectionError(f"{self._binary} app-server disconnected")
                    )
            self._events.put_nowait(None)

    async def _drain_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while chunk := await process.stderr.read(65536):
            self._stderr_tail += chunk
            del self._stderr_tail[:-_STDERR_TAIL_BYTES]


class CodexLoginSession(AppServerSession):
    """One persistent Codex app-server used for a device login."""

    def __init__(self) -> None:
        super().__init__("codex")

    async def start(self) -> CodexDeviceLogin:
        """Spawn, initialize, and begin a ChatGPT device-code login."""
        await self.start_app_server()
        result = await self.request("account/login/start", {"type": "chatgptDeviceCode"})
        login_id = result.get("loginId")
        verification_url = result.get("verificationUrl")
        user_code = result.get("userCode")
        if (
            not isinstance(login_id, str)
            or not login_id
            or not isinstance(verification_url, str)
            or not verification_url
            or not isinstance(user_code, str)
            or not user_code
        ):
            raise RuntimeError("codex returned incomplete device login details")
        parsed_verification_url = urlparse(verification_url)
        if parsed_verification_url.scheme != "https" or not parsed_verification_url.netloc:
            raise RuntimeError("codex returned an invalid device login URL")
        return CodexDeviceLogin(login_id, verification_url, user_code)

    async def cancel(self, login_id: str) -> None:
        """Cancel this session's active login."""
        await self.request("account/login/cancel", {"loginId": login_id})


async def codex_logout() -> None:
    """Log Codex out through a short-lived initialized app-server."""
    session = CodexLoginSession()
    try:
        await session.start_app_server()
        await session.request("account/logout", {})
    finally:
        await session.close()


async def claude_logout() -> None:
    """Log Claude out through its supported CLI command."""
    claude = shutil.which("claude")
    if claude is None:
        raise RuntimeError("claude is not installed")
    process = await asyncio.create_subprocess_exec(
        claude,
        "auth",
        "logout",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return_code = await asyncio.wait_for(process.wait(), timeout=_RPC_TIMEOUT_S)
    except TimeoutError:
        raise RuntimeError("claude logout timed out") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if return_code != 0:
        raise RuntimeError("claude auth logout failed")
