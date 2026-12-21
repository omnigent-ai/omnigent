"""Restore interrupted child sessions after their parent has initialized."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import ParamSpec, TypeVar
from weakref import WeakValueDictionary

import httpx

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.harness_plugins import is_parent_owned_subagent_labels
from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
from omnigent.server.runner_session_init import (
    RunnerSessionInitializer,
    is_session_agent_removed,
    runner_sub_agent_unresolved,
)
from omnigent.stores.conversation_store import ConversationNotFoundError, ConversationStore
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)
RECOVERY_STORE_CONCURRENCY = 8
_P = ParamSpec("_P")
_T = TypeVar("_T")
_child_recovery_locks: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache(
    WeakValueDictionary
)

_restoration_tasks: WorkspaceScopedCache[tuple[str, str, int], asyncio.Task[None]] = (
    WorkspaceScopedCache()
)


def schedule_child_restoration(
    parent: Conversation,
    client: httpx.AsyncClient,
    store: ConversationStore,
    initializer: RunnerSessionInitializer,
) -> None:
    """Restore children after parent readiness without delaying its next message."""
    if parent.runner_id is None:
        return
    generation = initializer.generation_for(parent.runner_id, client)
    key = (parent.id, parent.runner_id, generation)
    existing = _restoration_tasks.get(key)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(
        restore_active_children(parent, client, store, initializer, generation=generation),
        name=f"restore-children-{parent.id}",
    )
    _restoration_tasks[key] = task

    def finished(done: asyncio.Task[None]) -> None:
        if _restoration_tasks.get(key) is done:
            _restoration_tasks.pop(key, None)
        if not done.cancelled() and (error := done.exception()) is not None:
            _logger.error("Failed to restore children of %s", parent.id, exc_info=error)

    task.add_done_callback(finished)


def is_parent_owned_subagent(conv: Conversation) -> bool:
    """Native mirrors belong to their parent's runtime, not a separate terminal."""
    return conv.kind == "sub_agent" and is_parent_owned_subagent_labels(conv.labels)


def _restorable(conv: Conversation) -> bool:
    from omnigent.server.routes._sessions.common import (
        _intentional_stop_sessions,
        _interrupt_fenced_sessions,
    )

    return (
        conv.agent_id is not None
        and not conv.archived
        and not is_session_closed(conv.labels, conv.title)
        and (conv.runner_id is None or _intentional_stop_sessions.get(conv.id) != conv.runner_id)
        and conv.id not in _interrupt_fenced_sessions
    )


def _running(conv: Conversation) -> bool:
    from omnigent.server.routes._sessions.common import _session_status_cache

    return _session_status_cache.get(conv.id, conv.live_status) in {"running", "waiting"}


async def _fail_unresolved_child(
    child: Conversation,
    client: httpx.AsyncClient,
    store: ConversationStore,
    runner_id: str | None,
    error: OmnigentError,
) -> None:
    """
    End an interrupted child's outstanding turn as a refused failure.

    A child cannot resume when its sub-agent is no longer declared or its
    harness is no longer allowed. Without a terminal result its parent's work
    for the child would stay open. The runner is told first; the failure is
    recorded only once it acknowledges, so a lost notification leaves the child
    interrupted and the next recovery delivers it again.

    :param child: The interrupted child that was refused.
    :param client: The runner the child was just bound to; it holds the
        parent's work entry for the child.
    :param store: Conversation store for the child's failure labels.
    :param runner_id: That runner's id.
    :param error: The typed refusal, e.g. an unresolved sub-agent or a disallowed harness.
    """
    from omnigent.server.routes._sessions.common import (
        _EXTERNAL_SESSION_STATUS_TYPE,
        _session_active_response_cache,
    )
    from omnigent.server.routes.sessions import (
        _persist_session_status_error_labels,
        _publish_status,
    )
    from omnigent.server.schemas import ErrorDetail
    from omnigent.server.subagent_activity import record_subagent_activity

    # The same edge a failed child boot sends: the runner marks the parent's
    # work terminal with this message and wakes the parent. A delivered
    # terminal status is final there, so a repeat after a lost reply is harmless.
    try:
        response = await client.post(
            f"/v1/sessions/{child.id}/events",
            json={
                "type": _EXTERNAL_SESSION_STATUS_TYPE,
                "data": {"status": "failed", "turn_outcome": "failed", "output": error.message},
            },
            timeout=10.0,
        )
        response.raise_for_status()
    except (httpx.HTTPError, ConnectionError):
        _logger.warning(
            "Refused child %s stays interrupted: its parent's runner wasn't told",
            child.id,
            exc_info=True,
            extra={"session_id": child.id},
        )
        return
    detail = ErrorDetail(code=error.code, message=error.message)
    turn_id = _session_active_response_cache.get(child.id)
    _publish_status(child.id, "failed", detail, failure_origin="sub_agent_unresolved")
    await record_subagent_activity(child.id, "returned", store, turn_id=turn_id, status="failed")
    await _persist_session_status_error_labels(child.id, detail, store, owner_runner_id=runner_id)


def _interrupted(conv: Conversation) -> bool:
    from omnigent.server.routes._sessions.common import _session_status_cache
    from omnigent.server.routes._sessions.helpers import _last_task_error_from_labels

    status = _session_status_cache.get(conv.id, conv.live_status)
    error = _last_task_error_from_labels(conv.labels)
    return status in {"running", "waiting"} or (
        status == "failed"
        and error is not None
        and error.get("code")
        in {"runner_disconnected", "runner_failed_to_start", RUNNER_PROCESS_CRASH}
    )


async def restore_active_children(
    parent: Conversation,
    client: httpx.AsyncClient,
    store: ConversationStore,
    initializer: RunnerSessionInitializer,
    *,
    generation: int | None = None,
    store_slots: asyncio.Semaphore | None = None,
) -> None:
    """Rebind and initialize interrupted descendants on their recovered parent's runner."""
    from omnigent.runtime import get_runner_router
    from omnigent.server.routes.sessions import _ensure_runner_relay

    if parent.runner_id is None or not _restorable(parent):
        return
    runner_id = parent.runner_id
    if generation is None:
        generation = initializer.generation_for(runner_id, client)
    if initializer.generation_for(runner_id, client) != generation:
        _logger.info("Stopped restoring children of %s: runner tunnel changed", parent.id)
        return
    router = get_runner_router()
    runner_owner = router.runner_owner(parent.runner_id) if router is not None else None

    # A reconnect can share this database budget across its independent trees.
    if store_slots is None:
        store_slots = asyncio.Semaphore(RECOVERY_STORE_CONCURRENCY)

    async def store_call(fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        async with store_slots:
            return await asyncio.to_thread(fn, *args, **kwargs)

    async def ownership_allows(row: Conversation) -> bool:
        if runner_owner is None:
            return True
        session_owner = await store_call(store.get_session_owner, row.id, owner_only=True)
        # Internal children without an owner grant inherit from their restored ancestor.
        return session_owner is None or session_owner == runner_owner

    if not await ownership_allows(parent):
        return
    # Include idle ancestors only when needed to host an interrupted descendant.
    tree: dict[str, Conversation] = {parent.id: parent}
    frontier = [parent.id]
    while frontier:
        children = await store_call(store.list_child_conversation_ids_by_parent, frontier)
        rows = await store_call(
            store.get_conversations, [child for ids in children.values() for child in ids]
        )
        frontier = []
        for row in rows.values():
            if (
                row.id in tree
                or row.host_id is not None
                or row.runner_id is None
                or row.parent_conversation_id not in tree
                or (
                    row.runner_id != parent.runner_id
                    and router is not None
                    and router.runner_is_online(row.runner_id)
                )
                or not _restorable(row)
                or is_side_chat_child(row.labels)
            ):
                continue
            tree[row.id] = row
            frontier.append(row.id)
    if initializer.generation_for(runner_id, client) != generation:
        _logger.info("Stopped restoring children of %s: runner tunnel changed", parent.id)
        return
    active = {row.id for row in tree.values() if row.id != parent.id and _interrupted(row)}
    needed = set(active)
    for row in reversed(list(tree.values())):
        if row.id in needed and row.parent_conversation_id in tree:
            needed.add(row.parent_conversation_id)

    # Same-runner mirror subtrees only need relays, fresh bindings, and ownership checks.
    protocol_needed = {
        row.id
        for row in tree.values()
        if row.id in needed and (row.runner_id != runner_id or not is_parent_owned_subagent(row))
    }
    for row in reversed(list(tree.values())):
        if row.id in protocol_needed and row.parent_conversation_id in tree:
            protocol_needed.add(row.parent_conversation_id)

    restorations: dict[str, asyncio.Task[bool]] = {}
    mirror_batch: tuple[set[str], asyncio.Future[dict[str, Conversation]]] | None = None

    async def read_mirror_batch(
        ids: set[str], result: asyncio.Future[dict[str, Conversation]]
    ) -> None:
        nonlocal mirror_batch
        await asyncio.sleep(0)
        mirror_batch = None
        try:
            rows = await store_call(store.get_conversations, list(ids))
        except Exception as error:  # noqa: BLE001 - raised by the waiting restorations.
            if not result.done():
                result.set_exception(error)
        else:
            if not result.done():
                result.set_result(rows)

    async def fresh_mirror_rows(snapshot: Conversation) -> dict[str, Conversation]:
        nonlocal mirror_batch
        # Coalesce mirrors that are ready after their ancestor and ownership waits.
        if mirror_batch is None:
            mirror_batch = (set(), asyncio.get_running_loop().create_future())
            group.create_task(read_mirror_batch(*mirror_batch))
        ids, result = mirror_batch
        ids.add(snapshot.id)
        assert snapshot.parent_conversation_id is not None
        ids.add(snapshot.parent_conversation_id)
        return await result

    def log_restore_failure(session_id: str, level: int) -> None:
        if initializer.generation_for(runner_id, client) != generation:
            _logger.info("Stopped restoring child session %s: runner tunnel changed", session_id)
        else:
            _logger.log(level, "Failed to restore child session %s", session_id, exc_info=True)

    async def restore(snapshot: Conversation) -> bool:
        ancestor = restorations.get(snapshot.parent_conversation_id or "")
        if ancestor is not None and not await ancestor:
            return False
        initializer.require_generation(runner_id, client, generation)
        # Re-read and initialize under one lock so competing restores share readiness.
        async with _child_recovery_locks.setdefault(snapshot.id, asyncio.Lock()):
            assert snapshot.parent_conversation_id is not None
            mirror_only = snapshot.id not in protocol_needed
            if mirror_only:
                if not await ownership_allows(snapshot):
                    return False
                rows = await fresh_mirror_rows(snapshot)
                owner = rows.get(snapshot.parent_conversation_id)
                child = rows.get(snapshot.id)
            else:
                owner = await store_call(store.get_conversation, snapshot.parent_conversation_id)
                child = await store_call(store.get_conversation, snapshot.id)
            if (
                owner is None
                or owner.runner_id != parent.runner_id
                or not _restorable(owner)
                or child is None
                or child.runner_id is None
                or child.runner_id != snapshot.runner_id
                or child.parent_conversation_id != owner.id
                or child.host_id is not None
                or is_side_chat_child(child.labels)
                or not _restorable(child)
                or (snapshot.id in active and not _interrupted(child))
                or (mirror_only and not is_parent_owned_subagent(child))
            ):
                return False
            if not mirror_only and not await ownership_allows(child):
                return False
            initializer.require_generation(runner_id, client, generation)
            try:
                moved = child.runner_id != parent.runner_id
                mirrored = is_parent_owned_subagent(child)
                # A running child this tunnel set up, and that recovery didn't just move here,
                # has a live turn there: resuming it would run the turn again.
                live = (
                    not moved
                    and _running(child)
                    and await initializer.initialized_on(child, generation)
                )
                loaded_agent = None
                if not mirrored and not live:
                    # Admit before any rebind; a refused child fails as an unresolved one does.
                    try:
                        loaded_agent = await initializer.admit_harness(
                            child, store_slots=store_slots
                        )
                    except OmnigentError as refusal:
                        if _interrupted(child):
                            await _fail_unresolved_child(
                                child, client, store, parent.runner_id, refusal
                            )
                        return False
                if moved:
                    if router is not None and router.runner_is_online(child.runner_id):
                        return False
                    previous_runner_id = child.runner_id
                    child = await store_call(
                        store.replace_runner_id,
                        child.id,
                        parent.runner_id,
                        expected_runner_id=previous_runner_id,
                    )
                    if child.runner_id != parent.runner_id:
                        return False
                    await asyncio.gather(
                        *initializer.invalidate_session(child.id, runner_id=previous_runner_id),
                        return_exceptions=True,
                    )
                if not mirrored and not live:
                    response = await initializer.initialize(
                        child,
                        client,
                        timeout=10.0,
                        suppress_recovery_turn=not _interrupted(child),
                        resume_interrupted_turn=_interrupted(child),
                        generation=generation,
                        store_slots=store_slots,
                        trigger="child_recovery",
                        loaded_agent=loaded_agent,
                    )
                    if is_session_agent_removed(response):
                        return False  # nothing to restore; already logged as expected
                    if (
                        unresolved := runner_sub_agent_unresolved(response, child.sub_agent_name)
                    ) is not None:
                        if _interrupted(child):
                            await _fail_unresolved_child(
                                child, client, store, parent.runner_id, unresolved
                            )
                        return False
                    response.raise_for_status()
                initializer.require_generation(runner_id, client, generation)
                _ensure_runner_relay(child.id, parent.runner_id, client, store, conversation=child)
                # Only execution status can clear the interruption. Initialization
                # may return before a native continuation emits its first running edge.
                return True
            except (httpx.HTTPError, ConnectionError, ConversationNotFoundError):
                log_restore_failure(snapshot.id, logging.WARNING)
                return False

    async def restore_safely(snapshot: Conversation) -> bool:
        try:
            return await restore(snapshot)
        except ConnectionError:
            log_restore_failure(snapshot.id, logging.ERROR)
            return False
        except Exception:
            # A failed branch must not cancel sibling restoration in the TaskGroup.
            _logger.exception("Failed to restore child session %s", snapshot.id)
            return False

    # Each child waits only for its ancestor. Slow siblings cannot strand a tree,
    # and TaskGroup joins all descendants on cancellation of the owning recovery.
    async with asyncio.TaskGroup() as group:
        for snapshot in tree.values():
            if snapshot.id != parent.id and snapshot.id in needed:
                restorations[snapshot.id] = group.create_task(
                    restore_safely(snapshot), name=f"restore-child-{snapshot.id}"
                )
