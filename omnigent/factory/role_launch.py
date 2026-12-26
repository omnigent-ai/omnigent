"""Permission and launch-argument policy for Factory identity sessions."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from omnigent.db.utils import now_epoch_us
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
from omnigent.server.launch_resolver import (
    _derive_terminal_launch_args_from_spec,
    _spec_harness,
)
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from omnigent.spec import AgentSpec

ROLE_CONTINUATION_SOURCE_LABEL_KEY = "omnigent.role_continuation_source"
ROLE_PERMISSION_CONFIG_LABEL_KEY = "omnigent.role_permission_config"
ROLE_PERMISSION_MODE_LABEL_KEY = "omnigent.role_permission_mode"
# `fresh` when neither the role nor the project chose a mode.
ROLE_FRESH_UNSET = "unset"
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


def _applicable_role_permission_mode(harness: str, mode: object) -> str | None:
    """Canonicalize one applicable choice while retaining role approval requirements."""
    if mode is None:
        return None
    modes = PERMISSION_LAUNCH_ARGS.get(harness, {})
    if isinstance(mode, str) and mode not in APPROVAL_SKIPPING_PERMISSION_MODES and mode in modes:
        try:
            args = role_create_permission_args(harness, mode)
        except OmnigentError:
            pass
        else:
            return next(name for name, flags in modes.items() if flags == args)
    logger.info("Ignoring inapplicable saved permission mode %r for %s role", mode, harness)
    return None


def role_chosen_permission_mode(
    harness: str,
    role_mode: str | None,
    project_mode: str | None,
    *,
    person_choice: Mapping[str, Any] | None = None,
    role_changed_at: int | None = None,
) -> str | None:
    """Resolve person, role and eligible project choices without requiring an agent spec."""
    person_fresh = person_choice.get("fresh") if person_choice is not None else None
    if person_fresh != ROLE_FRESH_UNSET:
        person_fresh = _applicable_role_permission_mode(harness, person_fresh)
    if person_fresh is not None:
        assert person_choice is not None
        fresh = role_chosen_permission_mode(harness, role_mode, project_mode)
        person_mode = _applicable_role_permission_mode(harness, person_choice.get("mode"))
        return (
            person_mode
            if (fresh if fresh is not None else ROLE_FRESH_UNSET) == person_fresh
            and person_mode is not None
            else fresh
        )
    # Missing times from an older writer always retain the saved-order policy.
    person_mode = None
    if (
        person_choice is not None
        and type(role_changed_at) is int
        and role_changed_at > 0
        and type(person_choice.get("at")) is int
        and person_choice["at"] > role_changed_at
    ):
        person_mode = person_choice.get("mode")
    for mode, saved_role in ((person_mode, False), (role_mode, True), (project_mode, False)):
        chosen = _applicable_role_permission_mode(harness, mode)
        if chosen is not None:
            return chosen
        if saved_role and mode is not None and mode not in APPROVAL_SKIPPING_PERMISSION_MODES:
            raise UnsupportedRolePermissionMode(
                f"The role's permission mode {mode!r} cannot launch a {harness!r} role",
                code=ErrorCode.INVALID_INPUT,
            )
    return None


def role_saved_permission_mode(
    harness: str,
    role_mode: str | None,
    project_mode: str | None,
    *,
    spec: AgentSpec | None = None,
    person_choice: Mapping[str, Any] | None = None,
    role_changed_at: int | None = None,
) -> str:
    """Resolve role, eligible project and agent choices before the Factory default."""
    person_fresh = person_choice.get("fresh") if person_choice is not None else None
    if person_fresh == ROLE_FRESH_UNSET:
        assert person_choice is not None
        tier = role_chosen_permission_mode(harness, role_mode, project_mode)
        person_mode = _applicable_role_permission_mode(harness, person_choice.get("mode"))
        if tier is None and person_mode is not None:
            return person_mode
        return role_saved_permission_mode(harness, role_mode, project_mode, spec=spec)
    person_fresh = _applicable_role_permission_mode(harness, person_fresh)
    if person_fresh is not None:
        assert person_choice is not None
        fresh = role_saved_permission_mode(harness, role_mode, project_mode, spec=spec)
        person_mode = _applicable_role_permission_mode(harness, person_choice.get("mode"))
        return person_mode if person_fresh == fresh and person_mode is not None else fresh
    chosen = role_chosen_permission_mode(
        harness,
        role_mode,
        project_mode,
        person_choice=person_choice,
        role_changed_at=role_changed_at,
    )
    if chosen is not None:
        return chosen
    modes = PERMISSION_LAUNCH_ARGS.get(harness, {})
    matching_spec = spec is not None and _spec_harness(spec) == harness
    spec_mode = (
        spec.executor.config.get("permission_mode") if spec is not None and matching_spec else None
    )
    chosen = _applicable_role_permission_mode(harness, spec_mode)
    if chosen is not None:
        return chosen
    if spec_mode is not None and not (
        isinstance(spec_mode, str) and spec_mode in APPROVAL_SKIPPING_PERMISSION_MODES
    ):
        raise UnsupportedRolePermissionMode(
            f"The agent's permission mode {spec_mode!r} cannot launch a {harness!r} role",
            code=ErrorCode.INVALID_INPUT,
        )
    if spec is not None and matching_spec:
        try:
            args = _derive_terminal_launch_args_from_spec(spec, headless_defaults=False)
            if args is not None:
                for mode, flags in modes.items():
                    if mode not in APPROVAL_SKIPPING_PERMISSION_MODES and flags == args:
                        args = role_create_permission_args(harness, mode)
                        return next(name for name, flags in modes.items() if flags == args)
                raise ValueError("Agent permission args have no safe canonical mode")
        except (ValueError, OmnigentError):
            logger.info("Ignoring inapplicable agent permission args for %s role", harness)
    args = factory_default_launch_args(harness)
    if args is None:
        args = role_permission_args(harness, None)
    return next(name for name, flags in modes.items() if flags == args)


def _role_permission_record(labels: Mapping[str, str]) -> dict[str, Any] | None:
    try:
        record = json.loads(labels.get(ROLE_PERMISSION_CONFIG_LABEL_KEY, "null"))
    except (TypeError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _valid_person_permission_choice(person: object, harness: object) -> dict[str, Any] | None:
    if (
        isinstance(person, dict)
        and isinstance(person.get("mode"), str)
        and type(person.get("at")) is int
        and 0 < person["at"] <= now_epoch_us() + 60_000_000
    ):
        if "fresh" in person:
            choice = dict(person)
            if choice["fresh"] == ROLE_FRESH_UNSET:
                return choice
            fresh = (
                _applicable_role_permission_mode(harness, choice["fresh"])
                if isinstance(harness, str)
                else None
            )
            if fresh is None:
                choice.pop("fresh")
            else:
                choice["fresh"] = fresh
            return choice
        return person
    return None


def role_person_permission_choice(labels: Mapping[str, str]) -> Mapping[str, Any] | None:
    """Read a timestamped person choice from the server-owned permission record."""
    record = _role_permission_record(labels)
    return (
        _valid_person_permission_choice(record.get("person"), record.get("harness"))
        if record is not None
        else None
    )


def is_top_level_role_session(conversation: Conversation) -> bool:
    """Whether the session belongs to a role rather than an inheriting child."""
    return (
        PROJECT_IDENTITY_LABEL_KEY in conversation.labels
        and conversation.parent_conversation_id is None
    )


def role_person_permission_labels(
    conversation: Conversation, mode: str, *, fresh: str | None = None
) -> dict[str, str]:
    """Record a confirmed person choice separately from pane observations."""
    if not is_top_level_role_session(conversation):
        return {}
    harness = role_permission_harness(conversation)
    if harness not in ROLE_PERMISSION_MODE_LABELS:
        return {}
    role_create_permission_args(harness, mode)
    record = _role_permission_record(conversation.labels)
    if record is None or record.get("harness") != harness:
        return {}
    person: dict[str, Any] = {"mode": mode, "at": now_epoch_us()}
    if fresh == ROLE_FRESH_UNSET:
        person["fresh"] = fresh
    elif (fresh_mode := _applicable_role_permission_mode(harness, fresh)) is not None:
        person["fresh"] = fresh_mode
    return {
        ROLE_PERMISSION_CONFIG_LABEL_KEY: json.dumps({**record, "person": person}, sort_keys=True)
    }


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
    harness: str,
    configured_mode: str | None,
    default_args: list[str] | None,
    *,
    person: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Record the configured choice separately from the session's running mode."""
    default_args = role_relaunch_args(harness, {PROJECT_IDENTITY_LABEL_KEY: ""}, default_args)
    default_mode = next(
        mode for mode, flags in PERMISSION_LAUNCH_ARGS[harness].items() if flags == default_args
    )
    record: dict[str, Any] = {
        "harness": harness,
        "configured_mode": configured_mode,
        "default_mode": default_mode,
    }
    if (choice := _valid_person_permission_choice(person, harness)) is not None:
        record["person"] = choice
    return {ROLE_PERMISSION_CONFIG_LABEL_KEY: json.dumps(record, sort_keys=True)}


def role_permission_launch_labels(
    conversation: Conversation,
    configured_mode: str | None,
    project_mode: str | None = None,
    *,
    resolved_mode: str,
) -> dict[str, str]:
    """Build next-start labels from the resolved mode and live saved settings."""
    labels = conversation.labels
    if PROJECT_IDENTITY_LABEL_KEY not in labels or conversation.parent_conversation_id is not None:
        return {}
    harness = role_permission_harness(conversation)
    if harness not in ROLE_PERMISSION_MODE_LABELS:
        return {}
    # Still refuses stored flags or labels that skip approval.
    role_relaunch_args(harness, labels, conversation.terminal_launch_args)
    args = role_permission_args(harness, resolved_mode)
    updates = role_permission_config_labels(
        harness,
        configured_mode if configured_mode is not None else project_mode,
        role_permission_args(harness, None),
        person=role_person_permission_choice(labels),
    )
    if harness == "claude-native":
        # Launch memory follows the validated selection, never an observed escalation.
        updates["omnigent.claude_native.launch_permission_mode"] = resolved_mode
    if conversation.terminal_launch_args == args and all(
        labels.get(key) == value for key, value in updates.items()
    ):
        return {}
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
