"""Live MCP status and controls for claude-native sessions, via Claude Code's ``/mcp``."""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from collections.abc import Callable
from itertools import chain
from pathlib import Path
from typing import Any

import httpx
from fastapi.responses import JSONResponse, Response

from omnigent.harness_aliases import native_terminal_name
from omnigent.harnesses.claude_native.mcp_controls import (
    McpAction,
    McpCommandReply,
    McpCommandUnconfirmed,
    McpPaneBusy,
    McpServerNameInvalid,
    read_disabled_mcp_servers,
    run_mcp_command,
)
from omnigent.inner._subprocess_lifecycle import await_cleanup_task, await_joined, to_thread_joined
from omnigent.live_mcp_limits import (
    LIVE_MCP_LIMIT_DETAIL,
    MAX_LIVE_MCP_RESPONSE_BYTES,
    LiveMcpInventoryTooLarge,
    bounded_live_mcp_names,
    live_mcp_text_bytes,
)
from omnigent.runner.app_support import _client_safe_error_detail
from omnigent.runner.native import (
    _claude_native_bridge_id_for_session,
    _readvertise_live_claude_tmux_target,
)
from omnigent.runner.native_controls import _claude_pane_blocked_detail, _claude_waits_on_person
from omnigent.runner.resource_registry import SessionResourceRegistry

CLAUDE_NATIVE_HARNESS = "claude-native"
# Under the server's 70 s forward timeout; a reconnect waits on the server's own connect.
_RECONNECT_REPLY_TIMEOUT_S = 50.0
_TOGGLE_REPLY_TIMEOUT_S = 15.0
_PROMPT_WAIT_S = 9.0
_BUSY_STATUSES = frozenset({"running", "waiting"})
_BUSY_DETAIL = (
    "Claude Code is working on a turn or waiting for an answer. "
    "Try again once the session is idle."
)
_UNCONFIRMED_DETAIL = (
    "Couldn't read Claude Code's saved MCP choices to confirm the change. Reopen /mcp to check."
)


class ClaudeNativeMcpControls:
    """Answer the runner's live-MCP routes for claude-native sessions.

    Status comes from Claude Code's saved choices; every control types an inline
    ``/mcp`` command into the session's existing pane and never starts one.
    """

    def __init__(
        self,
        *,
        session_harness_name: Callable[[str], str | None],
        native_pane_status: dict[str, str],
        resource_registry: SessionResourceRegistry,
        server_client: httpx.AsyncClient,
        admit_input: Callable[[str], contextlib.AbstractAsyncContextManager[bool]],
    ) -> None:
        self._session_harness_name = session_harness_name
        self._native_pane_status = native_pane_status
        self._resource_registry = resource_registry
        self._server_client = server_client
        self._admit_input = admit_input
        # Weak values drop idle sessions, so a holder must keep its lock in a local.
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        # Servers this session has listed or confirmed, kept after they are re-enabled
        # because the host inventory omits project servers.
        self._known_servers: dict[str, set[str]] = {}

    def handles(self, session_id: str) -> bool:
        return self._session_harness_name(session_id) == CLAUDE_NATIVE_HARNESS

    async def status(self, session_id: str) -> Response:
        bridge_dir = await self._live_bridge_dir(session_id)
        if bridge_dir is None:
            self._known_servers.pop(session_id, None)
            return JSONResponse({"running": False, "servers": []})
        try:
            return await self._snapshot(session_id, bridge_dir)
        except LiveMcpInventoryTooLarge:
            return _oversized_inventory_response()

    async def reconnect(self, session_id: str, name: str) -> Response:
        return await self._run(session_id, "reconnect", name)

    async def set_enabled(self, session_id: str, name: str, *, enabled: bool) -> Response:
        return await self._run(session_id, "enable" if enabled else "disable", name)

    async def _run(self, session_id: str, action: McpAction, name: str) -> Response:
        try:
            return await self._run_bounded(session_id, action, name)
        except LiveMcpInventoryTooLarge:
            return _oversized_inventory_response()

    async def _run_bounded(self, session_id: str, action: McpAction, name: str) -> Response:
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            bridge_dir = await self._live_bridge_dir(session_id)
            if bridge_dir is None:
                return JSONResponse({"error": "harness_not_running"}, status_code=409)
            # Mid-turn, Claude applies the command but shows the reply only in its footer.
            epoch = self._resource_registry.session_activity_epoch(session_id)
            if self._is_busy(session_id, epoch):
                return _busy_response()
            reply_timeout_s = (
                _RECONNECT_REPLY_TIMEOUT_S if action == "reconnect" else _TOGGLE_REPLY_TIMEOUT_S
            )
            if action == "enable":
                # A silent enable is confirmed only for a server already seen disabled.
                before = await asyncio.to_thread(read_disabled_mcp_servers, bridge_dir)
                known = self._known_servers.setdefault(session_id, set())
                candidate = bounded_live_mcp_names(chain(known, before or ()))
                _snapshot_response(before or frozenset(), candidate)
                known.update(candidate)
            reply: McpCommandReply | None
            try:
                reply = await self._run_admitted_command(
                    session_id, bridge_dir, action, name, epoch, reply_timeout_s
                )
            except McpPaneBusy:
                return _busy_response()
            except McpServerNameInvalid as exc:
                return JSONResponse(
                    {"error": "invalid_request", "detail": str(exc)}, status_code=400
                )
            except McpCommandUnconfirmed:
                reply = None
            except (RuntimeError, ValueError, OSError) as exc:
                safe_detail = _client_safe_error_detail(
                    exc, context=f"claude-native /mcp {action}"
                )
                return _bounded_json_response(
                    {
                        "error": f"mcp_{action}_failed",
                        "detail": _claude_pane_blocked_detail(exc, retry="try again")
                        or safe_detail,
                        **({"waiting_on_person": True} if _claude_waits_on_person(exc) else {}),
                    },
                    status_code=503,
                )
            return await self._answer(session_id, bridge_dir, action, name, reply)

    def _is_busy(self, session_id: str, epoch: int) -> bool:
        return (
            self._native_pane_status.get(session_id) in _BUSY_STATUSES
            or self._resource_registry.session_turn_is_active(session_id)
            or self._resource_registry.session_activity_epoch(session_id) != epoch
        )

    async def _run_admitted_command(
        self,
        session_id: str,
        bridge_dir: Path,
        action: McpAction,
        name: str,
        epoch: int,
        reply_timeout_s: float,
    ) -> McpCommandReply:
        def ensure_idle() -> None:
            if self._is_busy(session_id, epoch):
                raise McpPaneBusy()

        command: asyncio.Task[McpCommandReply] | None = None
        try:
            async with self._admit_input(session_id) as admitted:
                if not admitted:
                    raise McpPaneBusy()
                ensure_idle()
                loop = asyncio.get_running_loop()
                input_finished: asyncio.Future[None] = loop.create_future()

                def mark_finished() -> None:
                    if not input_finished.done():
                        input_finished.set_result(None)

                def input_done() -> None:
                    loop.call_soon_threadsafe(mark_finished)

                command = asyncio.create_task(
                    to_thread_joined(
                        run_mcp_command,
                        bridge_dir,
                        action,
                        name,
                        reply_timeout_s=reply_timeout_s,
                        ready_timeout_s=_PROMPT_WAIT_S,
                        before_input=ensure_idle,
                        on_input_finished=input_done,
                    )
                )
                command.add_done_callback(lambda _task: mark_finished())
                try:
                    await asyncio.shield(input_finished)
                except asyncio.CancelledError:
                    # Keep the input ticket until the worker stops typing.
                    await await_cleanup_task(input_finished)
                    raise
            # The input ticket is free while Claude connects, but the control lock stays held.
            return await await_joined(command)
        except asyncio.CancelledError:
            if command is not None:
                with contextlib.suppress(Exception):
                    await await_cleanup_task(command)
            raise

    async def _answer(
        self,
        session_id: str,
        bridge_dir: Path,
        action: McpAction,
        name: str,
        reply: McpCommandReply | None,
    ) -> Response:
        known = self._known_servers.setdefault(session_id, set())
        if reply is not None:
            live_mcp_text_bytes(reply.text)
        if reply is not None and reply.unknown_server:
            known.discard(name)
            return JSONResponse({"error": "mcp_server_unknown"}, status_code=404)
        if action == "reconnect":
            if reply is None:
                return JSONResponse({"error": "mcp_reconnect_timeout"}, status_code=504)
            refusal = None if reply.reconnected else reply.text or "Reconnect failed."
            return await self._snapshot(
                session_id, bridge_dir, reconnect_error=refusal, extra_known=(name,)
            )
        disabled = await asyncio.to_thread(read_disabled_mcp_servers, bridge_dir)
        if disabled is None:
            return JSONResponse(
                {"error": f"mcp_{action}_unconfirmed", "detail": _UNCONFIRMED_DETAIL},
                status_code=503,
            )
        # The saved choice is the outcome; the reply only explains a refusal. A name
        # absent from the list proves nothing until Claude answers or it was seen before.
        applied = (name in disabled) == (action == "disable")
        if applied and (action == "disable" or name in known or reply is not None):
            candidate = bounded_live_mcp_names(chain(known, disabled, (name,)))
            response = _snapshot_response(disabled, candidate)
            known.update(candidate)
            return response
        if reply is None:
            return JSONResponse({"error": f"mcp_{action}_timeout"}, status_code=504)
        return _bounded_json_response(
            {"error": f"mcp_{action}_refused", "detail": reply.text or f"Could not {action}."},
            status_code=502,
        )

    async def _snapshot(
        self,
        session_id: str,
        bridge_dir: Path,
        *,
        reconnect_error: str | None = None,
        extra_known: tuple[str, ...] = (),
    ) -> Response:
        disabled = await asyncio.to_thread(read_disabled_mcp_servers, bridge_dir)
        known = self._known_servers.setdefault(session_id, set())
        candidate = bounded_live_mcp_names(chain(known, disabled or (), extra_known))
        if disabled is None:
            body: dict[str, Any] = {"running": True, "servers": [], "status_unavailable": True}
            if reconnect_error is not None:
                body["reconnect_error"] = reconnect_error
            response = _bounded_json_response(body)
        else:
            response = _snapshot_response(disabled, candidate, reconnect_error=reconnect_error)
        known.update(candidate)
        return response

    async def _live_bridge_dir(self, session_id: str) -> Path | None:
        """Return the session's bridge directory when its Claude pane is alive, else ``None``."""
        from omnigent.harnesses.claude_native.bridge import bridge_dir_for_bridge_id

        terminal_registry = self._resource_registry.terminal_registry
        terminal_name = native_terminal_name(CLAUDE_NATIVE_HARNESS)
        if terminal_registry is None or terminal_name is None:
            return None
        instance = terminal_registry.get(session_id, terminal_name, "main")
        if instance is None or not await instance.is_alive():
            return None
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=self._server_client, session_id=session_id
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        # A live pane can lack its tmux advertisement; restore it before typing.
        await asyncio.to_thread(
            _readvertise_live_claude_tmux_target,
            bridge_dir,
            instance,
            terminal_registry=terminal_registry,
            session_id=session_id,
        )
        return bridge_dir


def _busy_response() -> JSONResponse:
    return JSONResponse({"error": "harness_busy", "detail": _BUSY_DETAIL}, status_code=409)


def _oversized_inventory_response() -> JSONResponse:
    return JSONResponse(
        {"error": "mcp_inventory_too_large", "detail": LIVE_MCP_LIMIT_DETAIL}, status_code=413
    )


def _bounded_json_response(body: dict[str, Any], *, status_code: int = 200) -> JSONResponse:
    for value in body.values():
        if isinstance(value, str):
            live_mcp_text_bytes(value)
    response = JSONResponse(body, status_code=status_code)
    if len(response.body) > MAX_LIVE_MCP_RESPONSE_BYTES:
        raise LiveMcpInventoryTooLarge()
    return response


def _snapshot_response(
    disabled: frozenset[str], known: set[str], *, reconnect_error: str | None = None
) -> JSONResponse:
    # Claude Code reports no connection state outside its menu, so the answer lists
    # disabled and already-seen servers, and every omitted server it loaded is on.
    names = bounded_live_mcp_names(chain(known, disabled))
    body: dict[str, Any] = {
        "running": True,
        "partial": True,
        "can_toggle": True,
        "servers": [
            {"name": name, "status": "disabled" if name in disabled else "enabled"}
            for name in sorted(names)
        ],
    }
    if reconnect_error is not None:
        body["reconnect_error"] = reconnect_error
    return _bounded_json_response(body)
