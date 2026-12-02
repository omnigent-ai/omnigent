"""Lead and project-role sessions never run in a mode that skips approvals.

Whoever starts or edits one, the project owner included, may pick at most an auto
mode, such as Claude's ``auto``. Ordinary sessions outside projects' roles are
unaffected.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from omnigent.entities.project import PROJECT_IDENTITY_LABEL_KEY
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    approval_skipping_launch_flag,
)
from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.project_store import ProjectStore

_logger = logging.getLogger(__name__)

ROLE_SESSION_MODE_HINT = (
    "Lead and role sessions can't use a mode that skips approvals; "
    "the most hands-off mode they can use is auto"
)


def approval_skipping_choice(
    *,
    permission_mode: str | None = None,
    terminal_launch_args: Sequence[str] | None = None,
    labels: Mapping[str, str] | None = None,
) -> str | None:
    """The launch setting among these that skips approvals, or ``None``.

    :param permission_mode: A native permission mode or Codex approval mode, e.g.
        ``"bypassPermissions"``.
    :param terminal_launch_args: CLI args, e.g. ``["--dangerously-skip-permissions"]``.
    :param labels: Labels the session starts or is edited with; Codex's bypass rides one.
    :returns: The offending mode or flag, e.g. ``"bypassPermissions"``.
    """
    if permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return permission_mode
    flag = approval_skipping_launch_flag(list(terminal_launch_args or []))
    if flag is not None:
        return flag
    if (labels or {}).get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1":
        return "bypass"
    return None


def refuse_role_session_skip_mode(choice: str | None) -> None:
    """Refuse *choice* for a Lead or role session.

    :param choice: What :func:`approval_skipping_choice` found, or ``None``.
    :raises OmnigentError: 400 when *choice* is set.
    """
    if choice is not None:
        raise OmnigentError(
            f"{choice!r} skips approvals. {ROLE_SESSION_MODE_HINT}.",
            code=ErrorCode.INVALID_INPUT,
        )


#: ``request.state`` flag set while the server starts an identity's session.
ROLE_SESSION_CREATE_STATE = "project_role_session_create"


def is_role_session_create(request: Any, body: Any) -> bool:
    """Whether this create starts a project's Lead or one of its role sessions."""
    return bool(getattr(body, "project_main_session", False)) or bool(
        getattr(request.state, ROLE_SESSION_CREATE_STATE, False)
    )


def refuse_role_session_start(body: Any) -> None:
    """Refuse a Lead or role session start that asks for a mode that skips approvals.

    :param body: The create request: its ``permission_mode``, ``terminal_launch_args``
        and ``labels`` are checked.
    :raises OmnigentError: 400 for any approval-skipping choice.
    """
    refuse_role_session_skip_mode(
        approval_skipping_choice(
            permission_mode=getattr(body, "permission_mode", None),
            terminal_launch_args=getattr(body, "terminal_launch_args", None),
            labels=getattr(body, "labels", None),
        )
    )


def drop_stored_skip_modes(payload: dict[str, Any], *, project_id: str) -> None:
    """Remove stored launch settings that skip approvals from a role session's start.

    Projects may hold such settings from before this rule. The session starts in its
    agent's default mode instead of failing, and the drop is logged.

    :param payload: The session-create payload built from the project's settings.
    :param project_id: The project, for the log line.
    """
    if payload.get("permission_mode") in APPROVAL_SKIPPING_PERMISSION_MODES:
        _logger.warning(
            "Project %s: not starting a role session in its stored permission mode %r",
            project_id,
            payload.pop("permission_mode"),
        )
    args = payload.get("terminal_launch_args")
    flag = approval_skipping_launch_flag(list(args)) if isinstance(args, list) else None
    if flag is not None:
        payload.pop("terminal_launch_args")
        _logger.warning(
            "Project %s: not starting a role session with its stored launch args (%s)",
            project_id,
            flag,
        )


def refuse_stored_skip_modes(
    requested: Mapping[str, Any] | None, current: Mapping[str, Any] | None
) -> None:
    """A project's saved Lead and role launch settings can't newly skip approvals.

    A value already stored before this rule may be resent unchanged, so saving other
    settings still works; it's dropped when a session starts.

    :raises OmnigentError: 400 for a changed ``permission_mode`` or
        ``terminal_launch_args`` that skips approvals.
    """
    if requested is None:
        return
    current = current or {}
    for key in ("permission_mode", "terminal_launch_args"):
        value = requested.get(key)
        if value is None or value == current.get(key):
            continue
        if key == "permission_mode":
            choice = approval_skipping_choice(
                permission_mode=value if isinstance(value, str) else None
            )
        else:
            choice = approval_skipping_choice(
                terminal_launch_args=[str(arg) for arg in value] if isinstance(value, list) else []
            )
        refuse_role_session_skip_mode(choice)


async def is_role_session(
    conversation: Conversation, projects: ProjectStore | None, *, user_id: str | None
) -> bool:
    """Whether *conversation* is a project's Lead or one of its role sessions.

    :param conversation: The session to classify.
    :param projects: Store used to read the project's Lead pointer; ``None`` checks
        only the role label.
    :param user_id: The caller, who reads the project; a Lead's editor owns it.
    """
    if (conversation.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY):
        return True
    if projects is None or not conversation.project_id:
        return False
    project = await asyncio.to_thread(projects.get, conversation.project_id, user_id=user_id)
    return project is not None and project.main_session_id == conversation.id
