"""Carry an edited Factory mandate or persona into the live sessions that use it.

The edit routes call :func:`refresh_after_project_text_edit` once their write commits.
With the ``factory`` flag off for the project owner it does nothing. Otherwise it runs in
the background, and each affected native session is then:

- pushed its current instructions, when its runner carries project-text updates; or
- relaunched once, when it doesn't (see :mod:`omnigent.server.stale_runner_refresh`).

At most :data:`MAX_SESSIONS_PER_EDIT` sessions are handled per pass. One refresh runs per
project in this process; edits that arrive meanwhile cost one rerun, not one each.
Sessions on an offline runner get nothing now. Their next launch reads the current text.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from omnigent.runtime.project_instructions_notice import CAP_PROJECT_INSTRUCTION_REFRESH
from omnigent.server.stale_runner_refresh import keep_task, relaunch_once
from omnigent.stores.conversation_store import TEXT_REFRESH_COUNT_BOUND

_logger = logging.getLogger(__name__)

#: Harnesses that receive Factory's project text when they launch.
MANDATE_HARNESSES = frozenset(
    {
        "claude-native",
        "codex-native",
        "pi-native",
        "antigravity-native",
        "devin-native",
        "opencode-native",
    }
)
#: Harnesses whose running session takes a pushed update. opencode-native only relaunches.
PUSH_HARNESSES = MANDATE_HARNESSES - {"opencode-native"}
#: Most sessions one pass pushes or relaunches. Sessions past it keep their old text until
#: their next launch, as they do today.
MAX_SESSIONS_PER_EDIT = 50
_PUSH_TIMEOUT_S = 15.0


@dataclass
class _ProjectRefresh:
    """A project's refresh in progress.

    :param dirty: Identity scopes edited while it runs; ``None`` means the whole project.
    """

    dirty: set[str | None] = field(default_factory=set)


def _running(app: Any) -> dict[str, _ProjectRefresh]:
    refreshes = getattr(app.state, "project_text_refreshes", None)
    if refreshes is None:
        refreshes = {}
        app.state.project_text_refreshes = refreshes
    return refreshes


def refresh_after_project_text_edit(
    app: Any, project: Any, *, identity_id: str | None = None
) -> None:
    """Carry an edited mandate or persona into the project's live sessions in the background.

    This is the only place the edit paths check the ``factory`` flag, and it returns
    before any database or runner work when the flag is off for the project owner.
    An edit that arrives while the project's refresh runs marks it dirty instead.

    :param app: The server app, whose state holds the runtime, runner router and initializer.
    :param project: The edited project, whose owner's flag decides.
    :param identity_id: The stored id of the edited persona, so only that role's sessions
        refresh; ``None`` refreshes every session in the project, after a mandate edit.
    """
    enabled_for = getattr(app.state, "factory_enabled_for", None)
    if enabled_for is None or not enabled_for(project.user_id):
        return
    running = _running(app)
    if (refresh := running.get(project.id)) is not None:
        refresh.dirty.add(identity_id)
        return
    refresh = _ProjectRefresh()
    running[project.id] = refresh
    task = asyncio.create_task(
        _run_project_refresh(app, project.id, identity_id, refresh),
        name=f"project-text-refresh:{project.id}",
    )
    keep_task(app, task)


async def _run_project_refresh(
    app: Any, project_id: str, identity_id: str | None, refresh: _ProjectRefresh
) -> None:
    """One pass, then one rerun if edits arrived meanwhile. Nothing runs between the last
    dirty check and the removal below, so no edit can slip in unseen."""
    try:
        scope = identity_id
        while True:
            await _refresh_project_sessions(app, project_id, scope)
            if not refresh.dirty:
                return
            # One dirty scope covers the rerun; several cover the whole project.
            scope = next(iter(refresh.dirty)) if len(refresh.dirty) == 1 else None
            refresh.dirty = set()
    finally:
        _running(app).pop(project_id, None)


async def _refresh_project_sessions(app: Any, project_id: str, identity_id: str | None) -> None:
    from omnigent.server.routes._sessions.helpers import _native_coding_agent_for_session

    factory = getattr(app.state, "factory", None)
    conversations = factory.conversation_store if factory is not None else None
    registry = getattr(app.state, "tunnel_registry", None)
    runner_router = getattr(app.state, "runner_router", None)
    initializer = getattr(app.state, "runner_session_initializer", None)
    if conversations is None or registry is None or runner_router is None or initializer is None:
        return
    candidates, skipped, at_bound = await asyncio.to_thread(
        conversations.project_text_refresh_candidates,
        project_id,
        identity_id=identity_id,
        limit=MAX_SESSIONS_PER_EDIT,
    )
    if skipped:
        shown = f"{TEXT_REFRESH_COUNT_BOUND}+" if at_bound else str(skipped)
        _logger.info(
            "Project %s text refresh: %s session(s) past the cap of %d keep their previous "
            "text until their next launch",
            project_id,
            shown,
            MAX_SESSIONS_PER_EDIT,
        )
    if not candidates:
        return
    found = await asyncio.to_thread(conversations.get_conversations, candidates)
    for session_id in candidates:
        conversation = found.get(session_id)
        if conversation is None:
            continue
        agent = _native_coding_agent_for_session(conversation)
        if agent is None or agent.harness not in MANDATE_HARNESSES:
            continue
        connection = registry.get(conversation.runner_id)
        if connection is None:
            continue
        capabilities = connection.hello.capabilities or []
        try:
            if CAP_PROJECT_INSTRUCTION_REFRESH in capabilities and agent.harness in PUSH_HARNESSES:
                # A session this process hasn't initialized gets its current text at its
                # next init. A reset would kill its terminal, so it is skipped here.
                routed = await asyncio.to_thread(
                    runner_router.client_for_session_control,
                    conversation.id,
                    conversation=conversation,
                )
                if initializer.is_initialized(conversation, routed.client):
                    response = await initializer.push_session_instructions(
                        conversation, routed.client, timeout=_PUSH_TIMEOUT_S
                    )
                    if response.status_code >= 300:
                        _logger.warning(
                            "Runner refused project text for session %s with HTTP %d",
                            conversation.id,
                            response.status_code,
                        )
                continue
            await relaunch_once(app, conversation)
        except Exception:
            _logger.warning(
                "Could not refresh project text for session %s", conversation.id, exc_info=True
            )
