"""Relaunch a native session once so it picks up edited project text.

A runner without the project-instruction refresh capability keeps a running session
on the text it launched with. The server resets that session's runner state and
forgets its initialization, so the next turn initializes the session again with the
current text and relaunches its harness.

A reset happens at once when the session is idle, and otherwise at its next turn end,
which the Factory turn-end hook reports. Nothing polls. A session that is already
waiting for its re-initialization is not reset again, so a repeated edit schedules nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from omnigent.entities import Conversation

_logger = logging.getLogger(__name__)
_STATE_ATTRIBUTE = "stale_runner_relaunches"
_RESET_TIMEOUT_S = 15.0
_MID_TURN_STATUSES = ("running", "waiting")


# Held per process. A queued reset can be lost if another replica handles the turn end;
# the session then keeps its old text until its next launch, as it does without this path.
@dataclass
class _RelaunchState:
    """The sessions this server process has relaunched or is waiting to relaunch.

    :param pending: Busy sessions that get one reset at their next turn end.
    :param reserved: Sessions whose reset is in flight; released whether it succeeds or not.
    :param relaunched: Sessions whose reset succeeded; each stays until its re-initialization.
    """

    pending: set[str] = field(default_factory=set)
    reserved: set[str] = field(default_factory=set)
    relaunched: set[str] = field(default_factory=set)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    unsubscribe: Callable[[], None] = lambda: None


def _state(app: Any) -> _RelaunchState:
    state = getattr(app.state, _STATE_ATTRIBUTE, None)
    if state is None:
        state = _RelaunchState()
        setattr(app.state, _STATE_ATTRIBUTE, state)
    return state


def _idle(session_id: str, conversation: Conversation) -> bool:
    """Whether *session_id* has no turn, queued input or background work right now."""
    from omnigent.server.routes._sessions.common import (
        _session_background_task_count_cache,
        _session_status_cache,
    )
    from omnigent.server.routes._sessions.orchestration import _session_is_starting

    status = _session_status_cache.get(session_id, conversation.live_status)
    if status in _MID_TURN_STATUSES or _session_is_starting(session_id):
        return False
    return not _session_background_task_count_cache.get(session_id)


async def relaunch_once(
    app: Any, conversation: Conversation, *, generation: int | None = None
) -> bool:
    """Reset a session's runner state so its next turn relaunches it on the current text.

    The session is reset at once when it is idle. When it is busy, it is queued for its
    next turn end (see :func:`relaunch_at_turn_end`). A session already reset successfully
    and still waiting for its re-initialization is skipped. A failed reset leaves no trace,
    so the next edit tries again.

    :param generation: The tunnel generation the caller checked; a replaced tunnel refuses it.
    :returns: ``True`` when a reset request was sent, successful or not.
    """
    session_id = conversation.id
    state = _state(app)
    if session_id in state.pending or session_id in state.reserved:
        return False
    if conversation.runner_id is None:
        return False
    runner_router = getattr(app.state, "runner_router", None)
    initializer = getattr(app.state, "runner_session_initializer", None)
    if runner_router is None or initializer is None:
        return False
    try:
        routed = await asyncio.to_thread(
            runner_router.client_for_session_control, session_id, conversation=conversation
        )
    except (LookupError, RuntimeError):
        return False
    if session_id in state.relaunched and not initializer.is_initialized(
        conversation, routed.client
    ):
        return False
    if not _idle(session_id, conversation):
        state.pending.add(session_id)
        return False
    state.reserved.add(session_id)
    initializer.invalidate_session(session_id, runner_id=conversation.runner_id)
    try:
        extensions = {"runner_tunnel_generation": generation} if generation is not None else {}
        response = await routed.client.post(
            f"/v1/sessions/{quote(session_id, safe='')}/reset-state",
            timeout=_RESET_TIMEOUT_S,
            extensions=extensions,
        )
        response.raise_for_status()
    except Exception:
        _logger.warning("Could not relaunch session %s on its runner", session_id, exc_info=True)
        return True
    else:
        state.relaunched.add(session_id)
        return True
    finally:
        state.reserved.discard(session_id)


def relaunch_at_turn_end(app: Any, conversation: Conversation) -> None:
    """Relaunch a session queued for a reset once its turn has ended. Runs on the event loop."""
    if conversation.id not in _state(app).pending:
        return
    _state(app).pending.discard(conversation.id)
    task = asyncio.create_task(
        relaunch_once(app, conversation), name=f"relaunch-stale-runner:{conversation.id}"
    )
    keep_task(app, task)


def start_stale_runner_relaunches(app: Any) -> None:
    """Join the Factory turn-end hook, so a queued session is relaunched when it goes idle.

    The hook reads nothing until a session is queued, so an idle deployment pays nothing.
    """
    runtime = app.state.factory
    if runtime is None:
        return
    loop = asyncio.get_running_loop()
    state = _state(app)

    def remember(event: Any) -> None:
        loop.call_soon_threadsafe(relaunch_at_turn_end, app, event.conversation)

    state.unsubscribe = runtime.on_turn_end(
        remember,
        enabled=lambda: True,
        eligible=lambda: bool(state.pending),
    )


def keep_task(app: Any, task: asyncio.Task[Any]) -> None:
    """Hold *task* until it finishes, so the event loop cannot drop it early."""
    tasks = _state(app).tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)
