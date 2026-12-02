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
from omnigent.harness_aliases import canonicalize_harness
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
)
from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores import ConversationStore
    from omnigent.stores.project_store import ProjectStore

_logger = logging.getLogger(__name__)

ROLE_SESSION_MODE_HINT = (
    "Lead and role sessions can't use a mode that skips approvals; "
    "the most hands-off mode they can use is auto"
)

# Each harness's own args for its modes that keep approvals, longest first.
_KEEPING_MODE_ARGS: tuple[tuple[str, ...], ...] = tuple(
    sorted(
        {
            tuple(args)
            for modes in PERMISSION_LAUNCH_ARGS.values()
            for mode, args in modes.items()
            if mode not in APPROVAL_SKIPPING_PERMISSION_MODES and args
        },
        key=len,
        reverse=True,
    )
)
# The only other args a Lead or role session may carry, each with a value.
_ALLOWED_VALUE_FLAGS = frozenset({"--model", "--effort"})
# The mode a Lead or role session starts in when nothing chose one: its harness's own
# default, named explicitly so the host CLI's settings can't choose another. Other
# harnesses have no launch flag that pins their default.
_EXPLICIT_DEFAULT_MODE_ARGS: dict[str, tuple[str, ...]] = {
    "claude-native": tuple(PERMISSION_LAUNCH_ARGS["claude-native"]["default"]),
    "codex-native": tuple(PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"]),
}


def _split_keeping_mode_args(args: list[str]) -> tuple[list[str], bool]:
    """*args* without a harness's own runs for modes that keep approvals, and whether any ran."""
    remaining: list[str] = []
    found = False
    index = 0
    while index < len(args):
        run = next(
            (
                needle
                for needle in _KEEPING_MODE_ARGS
                if tuple(args[index : index + len(needle)]) == needle
            ),
            None,
        )
        if run is None:
            remaining.append(args[index])
            index += 1
        else:
            found = True
            index += len(run)
    return remaining, found


def disallowed_role_launch_arg(launch_args: Sequence[str]) -> str | None:
    """The first arg a Lead or role session can't carry, or ``None``.

    Only a harness's own args for a mode that keeps approvals, and ``--model`` or
    ``--effort`` with a value, are allowed. Any other flag might choose a mode,
    trust tools or load settings that approve on a person's behalf.

    :param launch_args: The session's CLI args, e.g. ``["--trust-all-tools"]``.
    :returns: The first arg that isn't allowed, e.g. ``"--trust-all-tools"``.
    """
    remaining, _ = _split_keeping_mode_args([str(arg) for arg in launch_args])
    index = 0
    while index < len(remaining):
        arg = remaining[index]
        name, _, attached = arg.partition("=")
        if name not in _ALLOWED_VALUE_FLAGS:
            return arg
        if attached:
            index += 1
            continue
        if index + 1 >= len(remaining) or remaining[index + 1].startswith("-"):
            return arg
        index += 2
    return None


def with_explicit_default_mode(
    harness: str | None, launch_args: list[str] | None
) -> list[str] | None:
    """*launch_args* with the harness's default mode named, when they choose no mode.

    :param harness: The session's canonical harness, e.g. ``"claude-native"``.
    :param launch_args: The args the session would start with, or ``None``.
    :returns: The args to start with; unchanged when they already choose a mode or the
        harness has no flag that pins its default.
    """
    default = _EXPLICIT_DEFAULT_MODE_ARGS.get(canonicalize_harness(harness) or "")
    if default is None:
        return launch_args
    _, chooses_mode = _split_keeping_mode_args([str(arg) for arg in launch_args or []])
    return list(launch_args or []) if chooses_mode else [*(launch_args or []), *default]


def approval_skipping_choice(
    *,
    permission_mode: str | None = None,
    terminal_launch_args: Sequence[str] | None = None,
    labels: Mapping[str, str] | None = None,
) -> str | None:
    """The launch setting among these that a Lead or role session can't use, or ``None``.

    :param permission_mode: A native permission mode or Codex approval mode, e.g.
        ``"bypassPermissions"``.
    :param terminal_launch_args: CLI args, limited to what
        :func:`disallowed_role_launch_arg` allows.
    :param labels: Labels the session starts or is edited with; Codex's bypass rides one.
    :returns: The offending mode or arg, e.g. ``"bypassPermissions"``.
    """
    if permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return permission_mode
    flag = disallowed_role_launch_arg(terminal_launch_args or [])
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
            f"{choice!r} isn't allowed. {ROLE_SESSION_MODE_HINT}. Their launch args may "
            "only choose that mode, the model and the effort.",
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
    flag = disallowed_role_launch_arg(args) if isinstance(args, list) else None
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
    conversation: Conversation,
    projects: ProjectStore | None,
    conversations: ConversationStore,
    *,
    user_id: str | None,
) -> bool:
    """Whether *conversation* is a project's Lead or one of its role sessions.

    :param conversation: The session to classify.
    :param projects: Store used to read the project's Lead pointer. Without one there
        are no projects, so only the role label counts.
    :param conversations: Store used to find the session's owner.
    :param user_id: The caller. The project is read as the caller, then as the
        session's owner, so a caller who can't see the project still counts its Lead.
    """
    if (conversation.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY):
        return True
    if projects is None or not conversation.project_id:
        return False
    owner = await asyncio.to_thread(conversations.get_session_owner, conversation.id)
    for reader in dict.fromkeys((user_id, owner)):
        project = await asyncio.to_thread(projects.get, conversation.project_id, user_id=reader)
        if project is not None:
            return project.main_session_id == conversation.id
    return False
