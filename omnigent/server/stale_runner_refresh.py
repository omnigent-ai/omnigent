"""Relaunch a native session once so it picks up edited project text.

A runner without the project-instruction refresh capability keeps a running session
on the text it launched with. The server resets that session's runner state and
forgets its initialization, so the next turn initializes the session again with the
current text and relaunches its harness.

A session is reset only while it is idle. A busy session keeps its current text until
its next launch, as it would without this path. A session that is already waiting for
its re-initialization is not reset again, so a repeated edit sends nothing.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from omnigent.entities import Conversation

_logger = logging.getLogger(__name__)
_STATE_ATTRIBUTE = "stale_runner_relaunches"
_RESET_TIMEOUT_S = 15.0
_MID_TURN_STATUSES = ("running", "waiting")


@dataclass
class _RelaunchState:
    """The sessions this server process is resetting or has reset.

    :param reserved: Sessions whose reset is in flight; released whether it succeeds or not.
    :param relaunched: Sessions whose reset succeeded, with the tunnel generation it ran on.
        Each is dropped once the session initializes there, or its tunnel is replaced.
    """

    reserved: set[str] = field(default_factory=set)
    relaunched: dict[str, int] = field(default_factory=dict)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)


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
    # A reported background shell may come without a count, or outlive this process's tally.
    if conversation.background_work_running:
        return False
    return not _session_background_task_count_cache.get(session_id)


async def relaunch_once(
    app: Any, conversation: Conversation, *, generation: int | None = None
) -> bool:
    """Reset an idle session's runner state so its next turn relaunches it on the current text.

    A busy session, or one already reset and still waiting for its re-initialization, is
    skipped. A failed reset leaves no trace, so the next edit tries again. The session is
    reserved before the first await, so concurrent edits send at most one reset.

    :param generation: The tunnel generation the caller checked; a replaced tunnel refuses it.
    :returns: ``True`` when a reset request was sent, successful or not.
    """
    session_id = conversation.id
    state = _state(app)
    if session_id in state.reserved or conversation.runner_id is None:
        return False
    runner_router = getattr(app.state, "runner_router", None)
    initializer = getattr(app.state, "runner_session_initializer", None)
    if runner_router is None or initializer is None:
        return False
    state.reserved.add(session_id)
    try:
        try:
            routed = await asyncio.to_thread(
                runner_router.client_for_session_control, session_id, conversation=conversation
            )
        except (LookupError, RuntimeError):
            return False
        current = initializer.generation_for(conversation.runner_id, routed.client)
        if (reset_on := state.relaunched.get(session_id)) is not None:
            if reset_on == current and not initializer.is_initialized(conversation, routed.client):
                # Still waiting for its first init after the reset, which reads the new text.
                return False
            # It has relaunched since, or its tunnel was replaced and its terminal kept.
            del state.relaunched[session_id]
        if not _idle(session_id, conversation):
            return False
        extensions = {"runner_tunnel_generation": generation} if generation is not None else {}
        try:
            response = await initializer.reset(
                conversation,
                routed.client,
                lambda: routed.client.post(
                    f"/v1/sessions/{quote(session_id, safe='')}/reset-state",
                    timeout=_RESET_TIMEOUT_S,
                    extensions=extensions,
                ),
            )
            if response is None:
                # Initializing or already resetting: left alone, so its init isn't broken.
                return False
            response.raise_for_status()
        except Exception:
            _logger.warning(
                "Could not relaunch session %s on its runner", session_id, exc_info=True
            )
        else:
            state.relaunched[session_id] = current
        return True
    finally:
        state.reserved.discard(session_id)


def keep_task(app: Any, task: asyncio.Task[Any]) -> None:
    """Hold *task* until it finishes, so the event loop cannot drop it early."""
    tasks = _state(app).tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)
