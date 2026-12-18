"""Permission and launch-argument policy for Factory identity sessions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    AUTOMATIC_REVIEW_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
    automatic_review_launch_args,
    created_session_launch_args,
    manual_review_launch_args,
)
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
)

ROLE_CONTINUATION_SOURCE_LABEL_KEY = "omnigent.role_continuation_source"

# User pass-through flags need an explicit policy before roles can accept them.
ROLE_LAUNCH_FLAGS: frozenset[str] = frozenset()
# Explicit defaults and re-launches without stored flags keep their original policy.
_DEFAULT_MODES = {"claude-native": "default", "codex-native": "approve-for-me"}


class MissingRolePermissionDefault(OmnigentError):
    """The harness needs an explicit mode to keep role approvals enabled."""


class UnsupportedRolePermissionMode(OmnigentError):
    """The harness cannot express this role mode with explicit permission flags."""


def factory_default_launch_args(
    harness: str | None, *, source: Conversation | None = None, headless: bool = False
) -> list[str] | None:
    """Default for a fresh, unconfigured session in an active Factory project."""
    if harness not in _DEFAULT_MODES:
        return None
    if source is None:
        return automatic_review_launch_args(harness)

    from omnigent.server.scheduled.harness_settings import source_permission_mode

    # A known mode can intentionally produce no inherited flags (plan, default).
    mode = source_permission_mode(source)
    if mode is None or mode in AUTOMATIC_REVIEW_PERMISSION_MODES.values():
        return automatic_review_launch_args(harness)
    if harness == "codex-native":
        # Without flags Codex roles select auto and uploaded workers select bypass.
        role = role_requires_approval(source.labels)
        if role or headless:
            return manual_review_launch_args(harness)
    return None


def role_requires_approval(labels: Mapping[str, Any]) -> bool:
    """Whether a role or its descendant must preserve approval prompts."""
    return PROJECT_IDENTITY_LABEL_KEY in labels or ROLE_APPROVAL_REQUIRED_LABEL_KEY in labels


def require_role_labels(labels: Mapping[str, Any]) -> None:
    """Reject effective label overrides that disable role approvals."""
    if labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1":
        raise OmnigentError(
            "A Factory role's session can't use a label that skips approval",
            code=ErrorCode.INVALID_INPUT,
        )


def require_role_launch_flags(args: object) -> None:
    """Reject user-supplied flags outside the role allowlist."""
    if args and (
        not isinstance(args, (list, tuple))
        or any(not isinstance(arg, str) or arg not in ROLE_LAUNCH_FLAGS for arg in args)
    ):
        raise OmnigentError(
            "A Factory role's session can't take launch args; set permission_mode instead. "
            "A mode that skips approval is never allowed.",
            code=ErrorCode.INVALID_INPUT,
        )


def role_create_permission_args(
    harness: str | None, mode: str, *, inherited: bool = False
) -> list[str] | None:
    """A role mode must be a valid session-create choice and preserve approval."""
    try:
        args = created_session_launch_args(harness, mode)
        # A project's Manual choice must not become Codex's automatic role default.
        if inherited and not args:
            raise ValueError(f"Project permission_mode {mode!r} is unavailable for {harness!r}")
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    return role_permission_args(harness, mode)


def role_permission_args(harness: str | None, mode: str | None) -> list[str] | None:
    """Generate explicit safe permission flags, refusing unsupported native modes."""
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise OmnigentError(
            "A Factory role's session can't use a mode that skips approval",
            code=ErrorCode.INVALID_INPUT,
        )
    if not harness or not harness.endswith("-native"):
        return None
    selected = _DEFAULT_MODES.get(harness) if mode in (None, "default", "normal") else mode
    if selected is None:
        raise MissingRolePermissionDefault(
            f"A Factory role can't start: {harness!r} has no explicit approval-asking default",
            code=ErrorCode.INVALID_INPUT,
        )
    try:
        args = created_session_launch_args(harness, selected)
        if not args:
            raise ValueError(f"{harness!r} has no explicit flag for mode {selected!r}")
    except ValueError as exc:
        raise UnsupportedRolePermissionMode(
            f"A Factory role can't start: {exc}", code=ErrorCode.INVALID_INPUT
        ) from exc
    return args


def role_relaunch_args(
    harness: str, labels: Mapping[str, Any], args: list[str] | None
) -> list[str] | None:
    """Validate stored arguments; only generated safe permission flags may persist."""
    if not role_requires_approval(labels):
        return args
    require_role_labels(labels)
    if not args:
        return role_permission_args(harness, None)
    for mode, canonical in PERMISSION_LAUNCH_ARGS.get(harness, {}).items():
        if mode not in APPROVAL_SKIPPING_PERMISSION_MODES and canonical == list(args):
            return role_permission_args(harness, mode)
    require_role_launch_flags(args)
    return role_permission_args(harness, None)


def role_codex_report_args(labels: Mapping[str, Any], args: list[str]) -> list[str] | None:
    """Expand reported permission settings before role validation."""
    # The forwarder omits workspace-write/on-request selectors. Reconstruct the
    # reported reviewer, rather than applying a new session's default to a live one.
    if role_requires_approval(labels):
        require_role_labels(labels)
        profile = ["-c", 'default_permissions=":workspace"', "-c", 'approval_policy="on-request"']
        for mode in ("ask-for-approval", "approve-for-me"):
            canonical = PERMISSION_LAUNCH_ARGS["codex-native"][mode]
            if args in (canonical[4:], [*profile, *canonical[4:]]):
                return role_permission_args("codex-native", mode)
        if args in ([], profile):
            return role_permission_args("codex-native", "ask-for-approval")
        read_only = PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"]
        read_only_profile = [
            "-c",
            'default_permissions=":read-only"',
            "-c",
            'approval_policy="on-request"',
        ]
        user_reviewer = ["-c", 'approvals_reviewer="user"']
        if args in (
            [*read_only, *user_reviewer],
            read_only_profile,
            [*read_only_profile, *user_reviewer],
        ):
            return role_permission_args("codex-native", "read-only")
    return role_relaunch_args("codex-native", labels, args)
