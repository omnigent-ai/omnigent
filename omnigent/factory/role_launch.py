"""Permission and launch-argument policy for Factory identity sessions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
    created_session_launch_args,
)
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
)

ROLE_CONTINUATION_SOURCE_LABEL_KEY = "omnigent.role_continuation_source"

# User pass-through flags need an explicit policy before roles can accept them.
ROLE_LAUNCH_FLAGS: frozenset[str] = frozenset()
_DEFAULT_MODES = {"claude-native": "default", "codex-native": "approve-for-me"}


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


def role_permission_args(harness: str | None, mode: str | None) -> list[str] | None:
    """Generate explicit safe permission flags, refusing unsupported native modes."""
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise OmnigentError(
            "A Factory role's session can't use a mode that skips approval",
            code=ErrorCode.INVALID_INPUT,
        )
    if not harness or not harness.endswith("-native"):
        return None
    selected = role_launch_mode(harness, mode)
    try:
        if selected is None:
            raise ValueError(f"{harness!r} has no explicit approval-asking default")
        args = created_session_launch_args(harness, selected)
        if not args:
            raise ValueError(f"{harness!r} has no explicit flag for mode {selected!r}")
    except ValueError as exc:
        raise OmnigentError(
            f"A Factory role can't start: {exc}", code=ErrorCode.INVALID_INPUT
        ) from exc
    return args


def spec_declared_mode(harness: str | None, config: Mapping[str, Any]) -> Any:
    """The permission mode a spec's config declares for *harness*; Cursor also reads exec_mode."""
    if harness == "cursor-native":
        mode = str(config.get("permission_mode") or config.get("exec_mode") or "").strip().lower()
        # Launch treats "auto" and "auto-review" alike, so both name the same mode.
        return "auto-review" if mode == "auto" else mode
    return config.get("permission_mode")


def role_launch_mode(harness: str | None, mode: str | None) -> str | None:
    """The mode a role on *harness* launches with: the harness default for no mode or an alias."""
    if mode in (None, "default", "normal"):
        return _DEFAULT_MODES.get(harness or "")
    return mode


def role_offered_permission_modes(harness: str | None) -> list[str]:
    """The modes role_permission_args accepts for a role on *harness*."""
    if not harness or not harness.endswith("-native"):
        return []
    return [
        mode
        for mode, args in PERMISSION_LAUNCH_ARGS.get(harness, {}).items()
        if args and mode not in APPROVAL_SKIPPING_PERMISSION_MODES
    ]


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
