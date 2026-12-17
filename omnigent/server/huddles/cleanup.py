"""Runner, file and relay cleanup for Huddle session trees."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import httpx

from omnigent.errors import OmnigentError
from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

_RUNNER_DELETE_TIMEOUT_S = 60.0


async def release_participant_runners(session_ids: list[str], runner_router: Any) -> None:
    """
    Run runner-side cleanup for sessions that each own a runner.

    A regular sub-agent shares its parent's runner, so deleting the parent
    cleans it up; every huddle participant has a runner of its own. Best
    effort: an offline runner's resources are gone with it.

    :param session_ids: The sessions to clean up, e.g. a huddle's participants.
    :param runner_router: The server's runner router, or ``None`` in tests.
    """
    from omnigent.runtime import get_terminal_registry
    from omnigent.server.routes._sessions.helpers import _get_runner_client

    async def release(session_id: str) -> None:
        runner_client = None
        with contextlib.suppress(OmnigentError):
            runner_client = await _get_runner_client(session_id, runner_router, for_control=True)
        if runner_client is None:
            with contextlib.suppress(RuntimeError):
                await get_terminal_registry().cleanup_conversation(session_id)
            return
        try:
            await runner_client.delete(
                f"/v1/sessions/{session_id}", timeout=_RUNNER_DELETE_TIMEOUT_S
            )
        except (httpx.HTTPError, ConnectionError):
            _logger.warning("Runner cleanup failed for huddle participant %s", session_id)

    await asyncio.gather(*(release(session_id) for session_id in session_ids))


async def delete_session_tree(
    session_id: str,
    *,
    conversation_store: ConversationStore,
    runner_router: Any,
    file_store: Any,
    artifact_store: Any,
) -> None:
    """
    Delete a session and its descendants the way ``DELETE /v1/sessions/{id}`` does.

    Stops what is running, cleans up each session's runner, removes the
    tree's files, deletes the rows, then drops relay and live-status state.
    Used where the coordinator removes sessions itself: a dissolved Forum's
    wrapper and peers, and sessions created by a request that failed.
    """
    from omnigent.server.routes._sessions.helpers import _delete_session_tree_files
    from omnigent.server.routes._sessions.orchestration import (
        _best_effort_stop,
        _cancel_runner_relays,
    )
    from omnigent.server.session_live_state import forget_live_status

    descendant_ids = await _best_effort_stop(session_id, conversation_store, runner_router)
    tree_ids = [session_id, *descendant_ids]
    await release_participant_runners(tree_ids, runner_router)
    if file_store is not None and artifact_store is not None:
        await _delete_session_tree_files(
            conversation_store, file_store, artifact_store, session_id
        )
    await conversation_store.delete_conversation(session_id)
    _cancel_runner_relays(tree_ids)
    for deleted_id in tree_ids:
        forget_live_status(deleted_id)
