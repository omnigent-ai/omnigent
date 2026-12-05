"""Resolve MCP policy attribution without changing credential ownership."""

from fastapi import Request

from omnigent.entities import Conversation
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.server.routes._sessions.helpers import _build_actor
from omnigent.server.session_credentials import CredentialCheck, cached_credential_check


def runner_authorized(request: Request, conversation: Conversation) -> bool:
    """Whether the caller is the session's own runner, or one the server authorized.

    The session's own credential, checked earlier in the request, proves its runner;
    a refused one never passes.
    """
    credential = cached_credential_check(request, conversation.id)
    if credential is CredentialCheck.REFUSED:
        return False
    if credential is CredentialCheck.PROVEN:
        return True
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    allowed = getattr(request.app.state, "runner_tunnel_runner_ids", None)
    return bool(token) and (
        token_bound_runner_id(token) == conversation.runner_id
        or (allowed is not None and token_bound_runner_id(token) in allowed)
    )


def mcp_policy_actor(
    request: Request, conversation: Conversation, caller: str | None
) -> dict[str, str] | None:
    """Use the recorded turn actor only for a server-authorized runner."""
    if runner_authorized(request, conversation):
        return _build_actor(conversation.labels.get(_TURN_ACTOR_LABEL) or caller)
    return _build_actor(caller)
