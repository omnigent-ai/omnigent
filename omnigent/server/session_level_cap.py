"""Keep a session's level cap from reaching other sessions.

Server code can create a session with a level cap (see ``_TURN_LEVEL_CAP_LABEL``),
so that it does less in its project than its user could. Every other session the user
has runs at the user's own level. So a capped session can't create sessions, be copied
into one, or message one: children, sub-agents, forks, side chats, siblings, workers
and automations are all refused. A cap that can't be read refuses too, since the
label alone marks the session as capped.

The one exception is a continuation of the session itself, made by ``/clear`` or
``/rewind``. It replaces the session, so it keeps the session's cap, written in its
own insert.

The checks on a session read the label of a row the caller has already loaded with
its labels, so they run no query of their own, and they hold whether or not Factory
is on.

A runner also makes requests of its own for its sessions' agents, carrying only its
token, such as ``sys_scheduled_task_delete``. Such a request doesn't say which of the
runner's sessions asked, so a runner that hosts a capped session is treated as that
session: see :func:`refuse_capped_runner`.

Factory applies the cap, so a capped session runs only while Factory is on for its
owner (see :func:`capped_session_run_refusal`). Turning Factory back on lets it run
again; its cap is never removed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from starlette.requests import HTTPConnection

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import IncompleteRunnerBindingsError


def has_level_cap(labels: Mapping[str, str] | None) -> bool:
    """Whether a session's *labels* give it a level cap, whether or not it can be read."""
    return labels is not None and _TURN_LEVEL_CAP_LABEL in labels


def refuse_capped_source(source: Conversation | None, action: str) -> None:
    """Refuse *action* for *source* when it has a level cap.

    :param source: The session the request comes from or names, loaded with its
        labels, or ``None``.
    :param action: What the session would do, completing "A session with a level cap
        can't ...", e.g. ``"start other sessions"``.
    :raises OmnigentError: ``FORBIDDEN`` when *source* has a level cap.
    """
    if source is not None and has_level_cap(source.labels):
        raise OmnigentError(f"A session with a level cap can't {action}", code=ErrorCode.FORBIDDEN)


def refuse_capped_identity_session(project_identity_id: str | None) -> None:
    """Refuse a level cap on a project identity's session.

    An identity's session takes the identity's work and messages from the whole
    project, and it starts its own sessions, so it can't work under a cap.

    :raises OmnigentError: ``INVALID_INPUT`` when *project_identity_id* names one.
    """
    if project_identity_id is not None:
        raise OmnigentError(
            "An identity's session can't have a level cap", code=ErrorCode.INVALID_INPUT
        )


def continuation_level_cap(source: Conversation, requested: int | None = None) -> int | None:
    """The level cap of a session that continues *source*: the lower of *source*'s cap
    and *requested*, or ``None`` when neither has one.

    :param source: The session being continued, loaded with its labels.
    :param requested: A cap the creator asks for as well, or ``None``.
    :raises OmnigentError: ``FORBIDDEN`` when *source*'s cap can't be read, so the
        continuation never runs at its user's own level instead.
    """
    from omnigent.factory.notifications import read_level_cap

    written = source.labels.get(_TURN_LEVEL_CAP_LABEL)
    if written is None:
        return requested
    try:
        cap = read_level_cap(written)
    except OmnigentError as exc:
        raise OmnigentError(
            "This session's level cap can't be read, so it can't continue in a new session",
            code=ErrorCode.FORBIDDEN,
        ) from exc
    return cap if requested is None else min(cap, requested)


#: Why a capped session doesn't launch, resume or take input while Factory is off.
FACTORY_OFF_REFUSAL = "A session with a level cap can't run while Factory is off"
#: The launch error code for a session that can't run at all right now, such as a
#: capped session while Factory is off. Trying again won't help until that changes.
SESSION_CANNOT_RUN_ERROR_CODE = "session_cannot_run"


def capped_session_run_refusal(factory: Any, session: Conversation) -> str | None:
    """Why *session* can't run now, or ``None`` when it can.

    Factory applies a session's level cap, so a capped session runs only while
    Factory is on: the server-wide flag, and the flag for the session's owner. A
    session without a cap reads nothing here. For a capped session this may read
    its owner, so async code calls :func:`capped_run_refusal` or
    :func:`refuse_running_capped_session` instead.

    :param factory: The server's Factory runtime, or ``None`` when it has none.
    :param session: The session, loaded with its labels.
    """
    if not has_level_cap(session.labels):
        return None
    if factory is not None and factory.enabled_for_session_owner(session):
        return None
    return FACTORY_OFF_REFUSAL


async def capped_run_refusal(
    refusal: Callable[[Conversation], str | None] | None, session: Conversation
) -> str | None:
    """Ask *refusal*, the server's :func:`capped_session_run_refusal`, about *session*.

    Only a capped session can be refused, so any other session is answered here,
    with no query; a capped one is asked off the event loop.
    """
    if refusal is None or not has_level_cap(session.labels):
        return None
    return await asyncio.to_thread(refusal, session)


async def refuse_running_capped_session(factory: Any, session: Conversation) -> None:
    """Refuse to launch, resume, continue or start a turn in *session* while it can't run.

    :raises OmnigentError: ``CONFLICT`` for a capped session while Factory is off.
    """
    if not has_level_cap(session.labels):
        return
    reason = await asyncio.to_thread(capped_session_run_refusal, factory, session)
    if reason is not None:
        raise OmnigentError(reason, code=ErrorCode.CONFLICT)


def level_caps_enabled_for(connection: HTTPConnection, owner_id: str | None) -> bool:
    """Whether Factory can apply caps for *owner_id*, without reading session storage."""
    factory = getattr(connection.app.state, "factory", None)
    return factory is not None and factory.may_be_enabled() and factory.enabled_for(owner_id)


def requesting_runner(connection: HTTPConnection) -> str | None:
    """The runner that sent *connection* when the request carries only that runner's
    token and names no session, or ``None``. Reads no store.

    A runner sends such requests for the tools of whichever of its sessions called them,
    so the request alone doesn't say which session asked.
    """
    if ORCHESTRATION_SOURCE_HEADER in connection.headers:
        return None
    token = (connection.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    return token_bound_runner_id(token) if token else None


def hosted_by_requesting_runner(connection: HTTPConnection, session: Conversation) -> bool:
    """Whether *session* is bound to the runner whose token alone *connection* carries.

    Such a request is that runner's own work for a session it hosts.
    """
    runner_id = requesting_runner(connection)
    return runner_id is not None and session.runner_id == runner_id


def _runner_hosts_capped_session(conversation_store: ConversationStore, runner_id: str) -> bool:
    """Whether a bound session is capped or its bounded page cannot prove absence."""
    from omnigent.server.routes._agent_origin import MAX_RUNNER_SESSIONS

    try:
        bound = conversation_store.list_conversations_by_runner_id(
            runner_id,
            limit=MAX_RUNNER_SESSIONS + 1,
            label_keys=(_TURN_LEVEL_CAP_LABEL,),
            require_complete=True,
        )
    except (IncompleteRunnerBindingsError, NotImplementedError, TypeError):
        # Older stores may not accept the completeness option; they cannot prove absence.
        return True
    return len(bound) > MAX_RUNNER_SESSIONS or any(
        has_level_cap(session.labels) for session in bound
    )


async def refuse_capped_runner(
    connection: HTTPConnection,
    conversation_store: ConversationStore,
    action: str,
    *,
    owner_id: str | None,
) -> None:
    """Refuse *action* for a request that carries only a runner's token, when that runner
    hosts a session with a level cap.

    The request may come from the capped session's agent, so it's treated as that
    session's. Requests with a source session, and requests from people, read nothing
    here. The runner's bindings are checked only while Factory, the only creator
    of capped sessions, is enabled for the caller.

    :param action: What the request would do, completing "A session with a level cap
        can't ...", e.g. ``"start other sessions"``.
    :raises OmnigentError: ``FORBIDDEN`` when the runner hosts a capped session
        or its bound sessions exceed the attribution limit.
    """
    runner_id = requesting_runner(connection)
    if runner_id is None:
        return
    if not level_caps_enabled_for(connection, owner_id):
        return
    if await asyncio.to_thread(_runner_hosts_capped_session, conversation_store, runner_id):
        raise OmnigentError(f"A session with a level cap can't {action}", code=ErrorCode.FORBIDDEN)
