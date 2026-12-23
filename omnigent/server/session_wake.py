"""Start a session's runner in the background, once, when a delivery finds it asleep."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from typing import Any

import cachetools
from starlette.requests import Request

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.planes.role_session_lifecycle import clear_role_stop
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import FACTORY_STOPPED_BY_LABEL_KEY

_logger = logging.getLogger(__name__)

# One background start per session that a delivery found without a connected runner.
wake_starts: WorkspaceScopedCache[str, asyncio.Task[None]] = WorkspaceScopedCache()
# Failed starts in a row per session, and when the next may run (relaunch backoff).
# Bounded like this module's other per-session caches; an evicted session just starts again.
wake_start_failures: WorkspaceScopedCache[str, tuple[int, float]] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=2048)
)
# The clock those backoffs run on.
wake_clock = time.monotonic


STOPPED_ROLE_MESSAGE = (
    "This role is stopped. A person must message it or press Start in Team settings to resume it."
)


def require_session_not_stopped(conv: Conversation) -> None:
    """Refuse execution on an explicitly stopped role without changing its marker."""
    if conv.labels.get(FACTORY_STOPPED_BY_LABEL_KEY):
        raise OmnigentError(STOPPED_ROLE_MESSAGE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE)


async def resume_role_for_human_input(
    request: Any, conv: Conversation, conversation_store: ConversationStore
) -> Conversation:
    """Resume an authorized person's input; agent and internal callers remain stopped."""
    from omnigent.server.routes._agent_origin import is_agent_connection

    if not conv.labels.get(FACTORY_STOPPED_BY_LABEL_KEY):
        return conv
    if (
        not isinstance(request, Request)
        or is_agent_connection(request)
        or request.scope.get("agent_runner_confirmation") is not None
    ):
        require_session_not_stopped(conv)
    if not await clear_role_stop(conversation_store, conv.id):
        raise OmnigentError(STOPPED_ROLE_MESSAGE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
    labels = dict(conv.labels)
    labels.pop(FACTORY_STOPPED_BY_LABEL_KEY, None)
    return dataclasses.replace(conv, labels=labels)


def wake_due(session_id: str) -> bool:
    """Whether a wake may start this session now: no start of it is running or backing off."""
    running = wake_starts.get(session_id)
    if running is not None and not running.done():
        return False
    failed = wake_start_failures.get(session_id)
    return failed is None or wake_clock() >= failed[1]


def start_session_wake(
    conv: Conversation,
    app_state: Any,
    conversation_store: Any,
    runner_router: Any,
    *,
    request: Any = None,
    failure_message: str,
) -> None:
    """Start *conv*'s runner in the background unless a start is running or backing off.

    The caller doesn't wait; a delivery retries once the runner is up. *request* keeps the
    wake on the route a person's request came by, and is ``None`` for server-internal callers.
    *failure_message* is the log line for a failed start, with one ``%s`` for the session id.
    """
    if conv.labels.get(FACTORY_STOPPED_BY_LABEL_KEY) or not wake_due(conv.id):
        return
    failed = wake_start_failures.get(conv.id)

    async def start() -> None:
        from omnigent.server.routes._sessions.orchestration import WAKE_LABEL_KEYS
        from omnigent.server.routes.sessions import (
            _query_host_runner_status,
            ensure_runner_connected,
        )

        started = False
        try:
            # Wake labels come from the store; other caller labels, like MCP selections, stay.
            current = await asyncio.to_thread(
                conversation_store.get_conversation, conv.id, label_keys=WAKE_LABEL_KEYS
            )
            if (
                current is None
                or current.archived
                or current.labels.get(FACTORY_STOPPED_BY_LABEL_KEY)
            ):
                return  # Nothing to wake, and not a failed start.
            labels = {
                key: value for key, value in conv.labels.items() if key not in WAKE_LABEL_KEYS
            }
            labels.update(current.labels)
            current = dataclasses.replace(current, labels=labels)
            host_registry = getattr(app_state, "host_registry", None)
            host_conn = (
                host_registry.get(current.host_id)
                if host_registry is not None and current.host_id is not None
                else None
            )
            if (
                host_registry is not None
                and host_conn is not None
                and current.runner_id is not None
            ):
                # Relaunch only a runner its host says is gone. One that's alive, signing in,
                # or not reported on may still be coming, and is never replaced.
                status = await _query_host_runner_status(
                    host_conn, host_registry, current.runner_id
                )
                if status not in ("dead", "unknown"):
                    return
            runner_client, _ = await ensure_runner_connected(
                session_id=conv.id,
                conv=current,
                app_state=app_state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                request=request,
                unattended=True,
            )
            started = runner_client is not None
        except Exception as error:
            if isinstance(error, OmnigentError) and error.code == ErrorCode.WRONG_REPLICA:
                return  # Another replica starts it; this one hasn't failed.
            _logger.info(failure_message, conv.id, exc_info=True)
        if started:
            wake_start_failures.pop(conv.id, None)
        else:
            from omnigent.server.managed_hosts import unattended_relaunch_backoff_s

            # A runner that keeps exiting isn't relaunched on every poll.
            failures = (failed[0] if failed is not None else 0) + 1
            retry_at = wake_clock() + unattended_relaunch_backoff_s(failures)
            wake_start_failures[conv.id] = (failures, retry_at)

    task = asyncio.create_task(start(), name=f"session-wake-{conv.id}")
    wake_starts[conv.id] = task

    def forget(done: asyncio.Task[None]) -> None:
        if wake_starts.get(conv.id) is done:
            wake_starts.pop(conv.id, None)

    task.add_done_callback(forget)
