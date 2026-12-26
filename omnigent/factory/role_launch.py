"""Permission and launch-argument policy for Factory identity sessions."""

from __future__ import annotations

import json
import logging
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

logger = logging.getLogger(__name__)

ROLE_CONTINUATION_SOURCE_LABEL_KEY = "omnigent.role_continuation_source"
ROLE_PERMISSION_CONFIG_LABEL_KEY = "omnigent.role_permission_config"
ROLE_PERMISSION_MODE_LABEL_KEY = "omnigent.role_permission_mode"
ROLE_PERMISSION_MODE_LABELS = {
    "claude-native": "omnigent.claude_native.permission_mode",
    "codex-native": "omnigent.codex_native.approval_mode",
}

# User pass-through flags need an explicit policy before roles can accept them.
ROLE_LAUNCH_FLAGS: frozenset[str] = frozenset()
# Explicit defaults and re-launches without stored flags keep their original policy.
_DEFAULT_MODES = {
    "claude-native": "default",
    "codex-native": "approve-for-me",
    "pi-native": "ask",
}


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


def require_role_runner_launch(labels: Mapping[str, Any], body: Mapping[str, Any]) -> None:
    """Reject a role's native-terminal create that would run the client's command line."""
    # Only the runner's ensure path applies the role's validated launch args.
    if role_requires_approval(labels) and (
        body.get("spec") or not body.get("ensure_native_terminal")
    ):
        raise OmnigentError(
            "A Factory role's terminal can't start from a launch command the client sends; "
            "its runner starts it with the role's approval mode. To restart it, run "
            "`omnigent resume` with the session's id, or send the session a message in the web UI",
            code=ErrorCode.INVALID_INPUT,
        )


def require_role_terminal_source(
    source_labels: Mapping[str, Any], target_labels: Mapping[str, Any]
) -> None:
    """Reject moving a terminal into a role's session from a session that isn't one."""
    # A role's pane comes from its runner's validated launch; a /clear or /fork keeps it.
    if role_requires_approval(target_labels) and not role_requires_approval(source_labels):
        raise OmnigentError(
            "A Factory role's session can only take a terminal from another role's session",
            code=ErrorCode.INVALID_INPUT,
        )


def role_create_permission_args(harness: str | None, mode: str) -> list[str] | None:
    """A role override must be a valid session-create choice and preserve approval."""
    try:
        created_session_launch_args(harness, mode)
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


def agent_approval_launch_args(harness: str | None, args: list[str] | None) -> list[str] | None:
    """Pi has no approval gate unless its extension's ask flag is explicit."""
    if harness != "pi-native":
        return args
    options = list(args or [])
    if any(arg.startswith("--no-omnigent-approval") for arg in options):
        raise ValueError("Pi sessions require --omnigent-approval=ask")
    end = options.index("--") if "--" in options else len(options)
    for index, arg in enumerate(options[:end]):
        if arg == "--omnigent-approval":
            value = options[index + 1] if index + 1 < end else None
        elif arg.startswith("--omnigent-approval="):
            value = arg.partition("=")[2]
        else:
            continue
        if value != "ask":
            raise ValueError("Pi sessions require --omnigent-approval=ask")
    # Keep the server's flag ahead of value-taking user options.
    if not options or options[0] != "--omnigent-approval=ask":
        options[:0] = role_permission_args(harness, None) or []
    return options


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


def role_session_permission_args(
    harness: str, labels: Mapping[str, Any], args: list[str] | None
) -> list[str] | None:
    """Restore only the validated arguments shared by old and new replicas."""
    return role_relaunch_args(harness, labels, args)


def role_observed_permission_args(
    harness: str, labels: Mapping[str, Any], args: list[str] | None, mode: str
) -> list[str] | None:
    """Persist observations only when they narrow the stored permission choice."""
    stored = role_relaunch_args(harness, labels, args)
    observed = role_permission_args(harness, mode)
    ordered_modes = {
        "claude-native": ("plan", "default", "acceptEdits", "auto"),
        "codex-native": ("read-only", "ask-for-approval", "approve-for-me"),
    }[harness]
    stored_mode = next(
        name for name in ordered_modes if PERMISSION_LAUNCH_ARGS[harness][name] == stored
    )
    return observed if ordered_modes.index(mode) < ordered_modes.index(stored_mode) else args


def role_permission_harness(conversation: Conversation) -> str | None:
    """Resolve the harness without trusting client-writable provenance labels."""
    from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label

    native = native_coding_agent_for_wrapper_label(conversation.labels.get("omnigent.wrapper"))
    return (
        conversation.harness_override
        or (native.harness if native is not None else None)
        or next(
            (
                candidate
                for candidate in ROLE_PERMISSION_MODE_LABELS
                if conversation.terminal_launch_args in PERMISSION_LAUNCH_ARGS[candidate].values()
            ),
            None,
        )
    )


def role_permission_config_labels(
    harness: str, configured_mode: str | None, default_args: list[str] | None
) -> dict[str, str]:
    """Record the configured choice separately from the session's running mode."""
    default_args = role_relaunch_args(harness, {PROJECT_IDENTITY_LABEL_KEY: ""}, default_args)
    default_mode = next(
        mode for mode, flags in PERMISSION_LAUNCH_ARGS[harness].items() if flags == default_args
    )
    return {
        ROLE_PERMISSION_CONFIG_LABEL_KEY: json.dumps(
            {"harness": harness, "configured_mode": configured_mode, "default_mode": default_mode},
            sort_keys=True,
        )
    }


def role_permission_launch_labels(
    conversation: Conversation, configured_mode: str | None
) -> dict[str, str]:
    """Choose launch labels using settings already read for this role's init."""
    labels = conversation.labels
    if PROJECT_IDENTITY_LABEL_KEY not in labels or conversation.parent_conversation_id is not None:
        return {}
    harness = role_permission_harness(conversation)
    if harness not in ROLE_PERMISSION_MODE_LABELS:
        return {}
    stored_args = role_relaunch_args(harness, labels, conversation.terminal_launch_args)
    # Foreign or rejected settings do not apply to an existing safe session.
    applicable = configured_mode is None or configured_mode in PERMISSION_LAUNCH_ARGS[harness]
    if applicable and configured_mode is not None:
        try:
            role_create_permission_args(harness, configured_mode)
        except OmnigentError:
            applicable = False
            if configured_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
                logger.info(
                    "Ignoring approval-skipping configured mode %r "
                    "for existing %s role session %s",
                    configured_mode,
                    harness,
                    conversation.id,
                )
    raw_record = labels.get(ROLE_PERMISSION_CONFIG_LABEL_KEY)
    try:
        record = json.loads(raw_record) if raw_record is not None else None
    except (TypeError, ValueError, RecursionError):
        record = None
    matching = (
        isinstance(record, dict)
        and record.get("harness") == harness
        and "configured_mode" in record
        and record["configured_mode"] == configured_mode
    )
    if matching:
        return {}
    # Provenance detects changes only; its harness, default and mode never grant permissions.
    args = stored_args
    if raw_record is not None and applicable:
        configured_args = role_permission_args(harness, configured_mode)
        configured_name = next(
            key
            for key, flags in PERMISSION_LAUNCH_ARGS[harness].items()
            if flags == configured_args
        )
        args = role_observed_permission_args(harness, labels, stored_args, configured_name)
    mode = next(key for key, flags in PERMISSION_LAUNCH_ARGS[harness].items() if flags == args)
    updates = role_permission_config_labels(
        harness, configured_mode, role_permission_args(harness, None)
    )
    updates[ROLE_PERMISSION_MODE_LABELS[harness]] = mode
    updates[ROLE_PERMISSION_MODE_LABEL_KEY] = mode
    if harness == "claude-native":
        # Launch memory follows the validated selection, never an observed escalation.
        updates["omnigent.claude_native.launch_permission_mode"] = mode
    return updates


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
