"""Runner-owned MCP executions that survive a server-tunnel replacement.

The Omnigent server reaches local MCP processes through a tunneled runner
request.  A server restart cancels that request, but it must not cancel and
then replay an external tool that may already have side effects.  This
registry shields the actual execution and lets the next server generation
reattach with the same operation id and step. The originating proxy reserves
the operation until its call ends, so completed steps cannot expire mid-retry.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

from omnigent.util.json_types import JsonObject

_COMPLETED_TTL_S = 300.0
_MAX_COMPLETED = 1024
_executing_operation: ContextVar[tuple[str, str] | None] = ContextVar(
    "executing_mcp_operation", default=None
)

# Private runner/server protocol fields. The detached error is only actionable
# when the caller can prove it still owns the matching operation locally.
MCP_OPERATION_ID_PARAM = "_omnigent_operation_id"
RUNNER_MCP_EXECUTION_NOT_ATTACHED_CODE = -32097
RUNNER_MCP_EXECUTION_NOT_ATTACHED_MESSAGE = "MCP execution not attached; not run"
RUNNER_MCP_EXECUTION_DETACHED_CODE = -32098
RUNNER_MCP_EXECUTION_DETACHED_MESSAGE = "Runner MCP execution detached."


class McpExecutionNotStarted(RuntimeError):
    """An attach-only request cannot find an execution to join."""


class McpExecutionConflict(RuntimeError):
    """An operation id was retried with different execution parameters."""


@dataclass(frozen=True)
class McpExecutionResult:
    """Serializable response produced by one runner MCP execution."""

    status_code: int
    content: JsonObject


@dataclass
class _Execution:
    """One in-flight or recently completed operation step."""

    fingerprint: str
    task: asyncio.Task[McpExecutionResult]
    completed_at: float | None = None


def _fingerprint(params: JsonObject) -> str:
    """Return a stable digest for JSON request parameters."""
    encoded = json.dumps(params, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class McpExecutionRegistry:
    """Deduplicate runner MCP work across tunneled request lifetimes."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str], _Execution] = {}
        self._operation_leases: dict[tuple[str, str], int] = {}
        self._released_at: dict[tuple[str, str], float] = {}
        self._operation_guards: dict[tuple[str, str], Callable[[], bool]] = {}

    def retain_operation(
        self, session_id: str, operation_id: str, *, can_execute: Callable[[], bool] | None = None
    ) -> None:
        """Keep an operation reattachable while its originating call is live."""
        key = (session_id, operation_id)
        self._operation_leases[key] = self._operation_leases.get(key, 0) + 1
        if can_execute is not None:
            self._operation_guards[key] = can_execute
        self._released_at.pop(key, None)
        self._prune()

    def release_operation(self, session_id: str, operation_id: str) -> None:
        """Release one live caller's retention lease."""
        key = (session_id, operation_id)
        leases = self._operation_leases.get(key, 0)
        if leases > 1:
            self._operation_leases[key] = leases - 1
            return
        if leases == 0:
            return
        self._operation_leases.pop(key, None)
        self._operation_guards.pop(key, None)
        if any(entry_key[:2] == key for entry_key in self._entries):
            self._released_at[key] = monotonic()
        self._prune()

    def has_operation(self, session_id: str, operation_id: str) -> bool:
        """Return whether an operation is reserved or has a retained step."""
        self._prune()
        if (session_id, operation_id) in self._operation_leases:
            return True
        return any(
            stored_session == session_id and stored_operation == operation_id
            for stored_session, stored_operation, _step in self._entries
        )

    def has_started_execution(self, session_id: str, operation_id: str) -> bool:
        """Require a server-forwarded execution, rather than a proxy reservation."""
        self._prune()
        return any(key[:2] == (session_id, operation_id) for key in self._entries)

    async def attach(
        self,
        *,
        session_id: str,
        operation_id: str,
        step: str,
        params: JsonObject,
    ) -> McpExecutionResult:
        """Join a matching task or retained result without ever starting work."""
        self._prune()
        entry = self._entries.get((session_id, operation_id, step))
        if entry is None:
            raise McpExecutionNotStarted(RUNNER_MCP_EXECUTION_NOT_ATTACHED_MESSAGE)
        if entry.fingerprint != _fingerprint(params):
            raise McpExecutionConflict("MCP execution not attached; not run: parameters changed")
        return await asyncio.shield(entry.task)

    def current_operation_can_execute(self, session_id: str) -> bool:
        """Recheck a retained call's admission guard at its mutation boundary."""
        operation = _executing_operation.get()
        if operation is None:
            return True
        if operation[0] != session_id or operation not in self._operation_leases:
            return False
        guard = self._operation_guards.get(operation)
        return guard is None or guard()

    async def execute(
        self,
        *,
        session_id: str,
        operation_id: str,
        step: str,
        params: JsonObject,
        run: Callable[[], Awaitable[McpExecutionResult]],
    ) -> McpExecutionResult:
        """Run one logical step once, or attach to its retained task/result."""
        self._prune()
        key = (session_id, operation_id, step)
        fingerprint = _fingerprint(params)
        entry = self._entries.get(key)
        if entry is not None:
            if entry.fingerprint != fingerprint:
                raise McpExecutionConflict(
                    "MCP operation parameters changed while reconnecting; "
                    "refusing to execute the external tool again"
                )
        else:

            async def _run() -> McpExecutionResult:
                token = _executing_operation.set((session_id, operation_id))
                try:
                    return await run()
                finally:
                    _executing_operation.reset(token)

            task = asyncio.create_task(
                _run(),
                name=f"mcp-execution:{session_id}:{operation_id}:{step}",
            )
            entry = _Execution(fingerprint=fingerprint, task=task)
            self._entries[key] = entry

            def _mark_completed(_task: asyncio.Task[McpExecutionResult]) -> None:
                entry.completed_at = monotonic()

            task.add_done_callback(_mark_completed)

        # The surrounding ASGI dispatch belongs to one tunnel generation.
        # Its cancellation must not propagate into the external operation.
        return await asyncio.shield(entry.task)

    async def cancel_session(self, session_id: str) -> None:
        """Cancel and forget retained operations for a deleted session."""
        for key in tuple(self._operation_leases):
            if key[0] == session_id:
                self._operation_leases.pop(key, None)
                self._operation_guards.pop(key, None)
        for key in tuple(self._released_at):
            if key[0] == session_id:
                self._released_at.pop(key, None)

        tasks: list[asyncio.Task[McpExecutionResult]] = []
        for key, entry in tuple(self._entries.items()):
            if key[0] != session_id:
                continue
            self._entries.pop(key, None)
            if not entry.task.done():
                entry.task.cancel()
                tasks.append(entry.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _prune(self) -> None:
        """Bound unleased completed results; never evict live caller work."""
        now = monotonic()
        completed: list[tuple[tuple[str, str, str], _Execution, float]] = []
        for key, entry in tuple(self._entries.items()):
            if entry.completed_at is None:
                continue
            operation_key = key[:2]
            if operation_key in self._operation_leases:
                continue
            retained_at = max(
                entry.completed_at,
                self._released_at.get(operation_key, entry.completed_at),
            )
            if now - retained_at >= _COMPLETED_TTL_S:
                self._entries.pop(key, None)
                continue
            completed.append((key, entry, retained_at))
        if len(completed) > _MAX_COMPLETED:
            completed.sort(key=lambda item: item[2])
            for key, _entry, _retained_at in completed[: len(completed) - _MAX_COMPLETED]:
                self._entries.pop(key, None)

        retained_operations = {key[:2] for key in self._entries}
        for key in tuple(self._released_at):
            if key not in retained_operations:
                self._released_at.pop(key, None)
