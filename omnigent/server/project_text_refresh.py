"""Carry an edited Factory mandate or persona into the live sessions that use it.

The edit routes call :func:`refresh_after_project_text_edit` once their write commits.
With the ``factory`` flag off for the project owner it does nothing. Otherwise it runs in
the background, and each affected native session on a runner of this server is then:

- sent its current instructions through the refresh-only runner route, when the runner
  carries project-text updates and this process has initialized the session; or
- reset once, when the runner doesn't (see :mod:`omnigent.server.stale_runner_refresh`).

A runner absent from this replica's tunnel registry is skipped here, so its sessions keep
their previous text until their next launch.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.runtime.project_instructions_notice import CAP_PROJECT_INSTRUCTION_REFRESH
from omnigent.server.session_instructions import with_session_instructions
from omnigent.server.stale_runner_refresh import keep_task, relaunch_once
from omnigent.stores.conversation_store import FORK_SOURCE_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY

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
#: Harnesses whose running session takes a pushed update. opencode-native only resets.
PUSH_HARNESSES = MANDATE_HARNESSES - {"opencode-native"}
#: Most sessions one pass sends an update or reset to. Sessions past it keep their old text
#: until their next launch, as they do today.
MAX_SESSIONS_PER_EDIT = 50
#: Project metadata rows one page examines, and how many pages one pass may read. A pass
#: examines at most ROWS_PER_PAGE * PAGES_PER_PASS rows, whatever the matches.
ROWS_PER_PAGE = 500
PAGES_PER_PASS = 4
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


def _enabled(app: Any, owner_id: str | None) -> bool:
    enabled_for = getattr(app.state, "factory_enabled_for", None)
    return enabled_for is not None and bool(enabled_for(owner_id))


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
    if not _enabled(app, project.user_id):
        return
    running = _running(app)
    if (refresh := running.get(project.id)) is not None:
        refresh.dirty.add(identity_id)
        return
    refresh = _ProjectRefresh()
    running[project.id] = refresh
    task = asyncio.create_task(
        _run_project_refresh(app, project.id, project.user_id, identity_id, refresh),
        name=f"project-text-refresh:{project.id}",
    )
    keep_task(app, task)


async def _run_project_refresh(
    app: Any,
    project_id: str,
    owner_id: str | None,
    identity_id: str | None,
    refresh: _ProjectRefresh,
) -> None:
    """Passes until no edit arrived during the last one. Each pass rechecks the owner's flag
    on entry, so a disabled project stops at its next pass. Nothing runs between the last
    dirty check and the removal below, so no edit slips in unseen."""
    try:
        scope = identity_id
        while _enabled(app, owner_id):
            await _refresh_project_sessions(app, project_id, owner_id, scope)
            if not refresh.dirty:
                return
            # One dirty scope covers the next pass; several cover the whole project.
            scope = next(iter(refresh.dirty)) if len(refresh.dirty) == 1 else None
            refresh.dirty = set()
    finally:
        _running(app).pop(project_id, None)


async def _push_text(
    conversation: Any, runner_client: Any, *, generation: int, timeout: float
) -> Any:
    """Send the session's current project text to its runner's refresh-only route.

    Returns ``None`` when no provider could read the text, so the runner keeps its saved text.
    The generation pins the request to the tunnel that was checked.
    """
    envelope = await with_session_instructions({SESSION_INIT_PAYLOAD_KEY: {}}, conversation)
    init = envelope.get(SESSION_INIT_PAYLOAD_KEY)
    text = init.get("session_instructions") if isinstance(init, dict) else None
    if not isinstance(text, str):
        return None
    return await runner_client.post(
        f"/v1/sessions/{quote(conversation.id, safe='')}/instructions",
        json={"session_instructions": text},
        timeout=timeout,
        extensions={"runner_tunnel_generation": generation},
    )


# The labels a refresh reads: the native harness wrapper, and the inputs of the session
# instruction providers (fork source, project identity). A provider reading another label
# must add it here, or its sessions are refreshed without it.
_REFRESH_LABEL_KEYS = (
    WRAPPER_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
)


def _native_harnesses(conversations: list[Any]) -> dict[str, str]:
    """The native harness of each candidate that takes project text, read off the loop."""
    from omnigent.server.routes._sessions.helpers import _native_coding_agent_for_session

    harnesses = {}
    for conversation in conversations:
        agent = _native_coding_agent_for_session(conversation)
        if agent is not None and agent.harness in MANDATE_HARNESSES:
            harnesses[conversation.id] = agent.harness
    return harnesses


async def _refresh_session(app: Any, conversation: Any, harness: str, *, initializer: Any) -> bool:
    """Refresh one candidate; returns whether it used a slot of the per-edit cap.

    A slot is used once a push is attempted or a reset is sent, whatever the outcome, so
    failures count toward the cap too.
    """
    registry = app.state.tunnel_registry
    connection = registry.get(conversation.runner_id)
    if connection is None:
        return False
    generation = connection.generation
    capabilities = connection.hello.capabilities or []
    charged = False
    try:
        if CAP_PROJECT_INSTRUCTION_REFRESH in capabilities and harness in PUSH_HARNESSES:
            # Only a session this process initialized on this tunnel is sent the route; its
            # next init carries the current text otherwise.
            routed = await asyncio.to_thread(
                app.state.runner_router.client_for_session_control,
                conversation.id,
                conversation=conversation,
            )
            if not initializer.is_initialized(conversation, routed.client):
                return False
            charged = True
            response = await _push_text(
                conversation, routed.client, generation=generation, timeout=_PUSH_TIMEOUT_S
            )
            if response is not None and response.status_code >= 300:
                _logger.warning(
                    "Runner refused project text for session %s with HTTP %d",
                    conversation.id,
                    response.status_code,
                )
            return True
        # Only an admitted reset uses a slot; a busy session is left as it is.
        return await relaunch_once(app, conversation, generation=generation)
    except Exception:
        _logger.warning(
            "Could not refresh project text for session %s", conversation.id, exc_info=True
        )
        return charged


async def _refresh_project_sessions(
    app: Any, project_id: str, owner_id: str | None, identity_id: str | None
) -> None:
    """One pass over the project's sessions. The owner's flag is rechecked before each page
    and each session, so a project disabled mid-pass starts no further work."""
    factory = getattr(app.state, "factory", None)
    conversations = factory.conversation_store if factory is not None else None
    initializer = getattr(app.state, "runner_session_initializer", None)
    if conversations is None or initializer is None:
        return
    handled = skipped = examined = 0
    after: str | None = None
    for _ in range(PAGES_PER_PASS):
        if not _enabled(app, owner_id):
            return
        page = await asyncio.to_thread(
            conversations.project_text_refresh_page,
            project_id,
            identity_id=identity_id,
            after=after,
            examined_budget=ROWS_PER_PAGE,
        )
        examined += page.examined
        if page.candidates:
            found = await asyncio.to_thread(
                conversations.get_conversations, page.candidates, label_keys=_REFRESH_LABEL_KEYS
            )
            candidates = [found[sid] for sid in page.candidates if sid in found]
            # Resolved a cap's worth at a time, so candidates past the cap cost no agent read.
            for start in range(0, len(candidates), MAX_SESSIONS_PER_EDIT):
                chunk = candidates[start : start + MAX_SESSIONS_PER_EDIT]
                if handled >= MAX_SESSIONS_PER_EDIT:
                    skipped += len(chunk)
                    continue
                if not _enabled(app, owner_id):
                    return
                harnesses = await asyncio.to_thread(_native_harnesses, chunk)
                for conversation in chunk:
                    harness = harnesses.get(conversation.id)
                    if harness is None:
                        continue
                    if handled >= MAX_SESSIONS_PER_EDIT:
                        skipped += 1
                    elif not _enabled(app, owner_id):
                        return
                    elif await _refresh_session(
                        app, conversation, harness, initializer=initializer
                    ):
                        handled += 1
        if page.next_after is None:
            break
        after = page.next_after
    else:
        _logger.info(
            "Project %s text refresh stopped after examining %d project rows; sessions past "
            "that keep their previous text until their next launch",
            project_id,
            examined,
        )
    if skipped:
        _logger.info(
            "Project %s text refresh: %d matching session(s) past the cap of %d keep their "
            "previous text until their next launch",
            project_id,
            skipped,
            MAX_SESSIONS_PER_EDIT,
        )
