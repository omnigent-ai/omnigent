"""Otto's sessions belong to their owner: no other person shares, messages or answers for them.

The checks take the request's auth provider and identity, and compare canonical owner
ids. They run at the routes that share a session, write to it, answer its approval
prompts or read its transcript. A person with a grant that was made directly in the
database is refused too. Background and runner paths keep their own checks.
"""

from __future__ import annotations

from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_sessions import assistant_owner_id, assistant_sessions
from omnigent.server.auth import AuthProvider


def assistant_owner_of_session(app: Any, session_id: str) -> str | None:
    """The owner of *session_id* when it is Otto's, including a former Otto session."""
    return assistant_sessions(app).owner_of(session_id, include_former=True)


def refuse_non_owner_of_assistant(
    app: Any,
    session_id: str,
    user_id: str | None,
    auth_provider: AuthProvider | None,
    *,
    action: str,
) -> None:
    """Refuse *user_id* when *session_id* is Otto's and they are not its owner.

    :param action: What is refused, for the message, e.g. ``"Sending messages to Otto"``.
    :raises OmnigentError: 403 when the caller is not the owner of Otto's session.
    """
    owner = assistant_owner_of_session(app, session_id)
    if owner is None:
        return
    if assistant_owner_id(auth_provider, user_id) != owner:
        raise OmnigentError(f"{action} is only for Otto's owner", code=ErrorCode.FORBIDDEN)


def refuse_grant_outside_assistant_owner(
    app: Any,
    session_id: str,
    grantee: str,
    user_id: str | None,
    auth_provider: AuthProvider | None,
) -> None:
    """Refuse sharing Otto's session with anyone but its owner, public links included.

    :raises OmnigentError: 403 when the caller is not the owner, or the grantee is not.
    """
    owner = assistant_owner_of_session(app, session_id)
    if owner is None:
        return
    if assistant_owner_id(auth_provider, user_id) != owner:
        raise OmnigentError(
            "Sharing Otto's session is only for its owner", code=ErrorCode.FORBIDDEN
        )
    if assistant_owner_id(auth_provider, grantee) != owner:
        raise OmnigentError(
            "Otto's session can't be shared; it belongs to its owner",
            code=ErrorCode.FORBIDDEN,
        )
