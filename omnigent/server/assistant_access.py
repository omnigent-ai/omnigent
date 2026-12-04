"""Otto's session refusals on placement and sharing, beyond the access rule.

Who may reach Otto's session at all is decided by the access checks in
:mod:`omnigent.server.permissions`, via :mod:`omnigent.server.assistant_ownership`. This
module refuses what the access checks do not cover: sharing Otto with anyone other than
its owner (a grant policy), and filing it into a project or nesting it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_ownership import assistant_label_owner
from omnigent.server.assistant_sessions import assistant_owner_id
from omnigent.server.auth import AuthProvider


def refuse_grant_outside_assistant_owner(
    app: Any,
    session_id: str,
    grantee: str,
    auth_provider: AuthProvider | None,
) -> None:
    """Refuse a grant on Otto's session to anyone but its owner, public links included.

    :raises OmnigentError: 403 when the grantee is not the owner.
    """
    from omnigent.server.assistant_sessions import assistant_sessions

    owner = assistant_sessions(app).owner_of(session_id, include_former=True)
    if owner is None:
        return
    if assistant_owner_id(auth_provider, grantee) != owner:
        raise OmnigentError(
            "Otto's session can't be shared; it belongs to its owner",
            code=ErrorCode.FORBIDDEN,
        )


def refuse_placing_assistant_session(labels: Mapping[str, str] | None) -> None:
    """Refuse to file or nest Otto's session: it lives outside every project.

    :raises OmnigentError: 400 when *labels* mark the session as Otto's.
    """
    if assistant_label_owner(labels) is not None:
        raise OmnigentError(
            "Otto's session can't be filed into a project or nested under another session",
            code=ErrorCode.INVALID_INPUT,
        )
