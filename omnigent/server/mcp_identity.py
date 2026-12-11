"""Resolve MCP policy attribution without changing credential ownership."""

from fastapi import Request

from omnigent.entities import Conversation
from omnigent.factory.notifications import LEVEL_CAP_ACTOR_KEY
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL, _TURN_LEVEL_CAP_LABEL
from omnigent.server.routes._sessions.helpers import _build_actor


def runner_authorized_for_runner(
    request: Request, runner_id: str | None, *, bound_only: bool = False
) -> bool:
    """Check a runner tunnel token against a session's bound runner id.

    Server allow-listed tokens also pass unless *bound_only* is set.
    """
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    allowed = getattr(request.app.state, "runner_tunnel_tokens", None)
    return bool(token) and (
        token_bound_runner_id(token) == runner_id
        or (not bound_only and allowed is not None and token in allowed)
    )


def runner_authorized(
    request: Request, conversation: Conversation, *, bound_only: bool = False
) -> bool:
    """Check the session's runner binding, allowing server tokens unless bound_only is set."""
    return runner_authorized_for_runner(request, conversation.runner_id, bound_only=bound_only)


def mcp_policy_actor(
    request: Request, conversation: Conversation, caller: str | None
) -> dict[str, str] | None:
    """Use the recorded turn actor, and the session's level cap, only for a
    server-authorized runner. The cap is passed as written, so the tools refuse one they
    can't read."""
    if runner_authorized(request, conversation):
        actor = _build_actor(conversation.labels.get(_TURN_ACTOR_LABEL) or caller)
        cap = conversation.labels.get(_TURN_LEVEL_CAP_LABEL)
        if cap is not None:
            actor = {**(actor or {}), LEVEL_CAP_ACTOR_KEY: cap}
        return actor
    return _build_actor(caller)
