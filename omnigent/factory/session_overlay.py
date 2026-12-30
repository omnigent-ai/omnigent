"""An identity's session overrides as session-create fields.

The overrides use the ``projects.config`` vocabulary; this maps them onto the
create request's fields, so the server's usual create-time validators check
every value. A field the request sets itself always wins.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Collection, Mapping
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.server.feature_flags import automation_compact_window_enabled
from omnigent.server.launch_resolver import AUTO_HARNESS_SENTINEL
from omnigent.stores.conversation_store import (
    AUTO_COMPACT_WINDOW_LABEL_KEY,
    AUTO_COMPACT_WINDOW_MAX,
    AUTO_COMPACT_WINDOW_MIN,
    PROJECT_IDENTITY_LABEL_KEY,
    auto_compact_window_label_value,
    takes_auto_compact_window,
)

# Token count a role session auto-compacts at unless its identity or project sets one.
AUTO_COMPACT_WINDOW_DEFAULT = 250_000

_FIELD_FOR_KEY = {
    "model": "model_override",
    "effort": "reasoning_effort",
    "harness": "harness_override",
    "host_id": "host_id",
    "workspace": "workspace",
    "permission_mode": "permission_mode",
    "cost_control": "cost_control_mode_override",
    "subagent_routing": "subagent_routing_override",
    "mcp_services": "mcp_registry_services",
}
_PERMISSION_FIELDS = frozenset({"permission_mode", "terminal_launch_args"})
# The host a web client saves for a project that runs on sandboxes
# (``SANDBOX_HOST_CHOICE`` in web/src/lib/hostPreferences.ts). It names no host.
SANDBOX_HOST_CHOICE = "__sandbox__"
# The project settings that place a session on a connected host.
_PLACEMENT_KEYS = frozenset({"host_id", "workspace", "use_worktree", "base_branch"})


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def uses_sandbox_placement(overrides: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
    """Whether a role's sessions get a new sandbox: the project runs on sandboxes and
    the role names no host of its own."""
    return not overrides.get("host_id") and (
        config.get("host_type") == "managed" or config.get("host_id") == SANDBOX_HOST_CHOICE
    )


def with_project_defaults(
    overrides: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    managed: bool = False,
    has_own_agent: bool = False,
    agent_harness: str | None = None,
    project_agent_harness: str | None = None,
    request_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """An identity's *overrides* over its project's saved launch settings in *config*.

    A sandbox project's saved host names no host, so it isn't inherited. A worktree is
    made on a host, so the project's worktree default applies only when there is one.
    A *managed* create makes its own host, so it inherits none of the project's
    placement.
    """
    if managed:
        config = {key: value for key, value in config.items() if key not in _PLACEMENT_KEYS}
    saved_harness = config.get("harness")
    project_harness = (
        canonicalize_harness(saved_harness) if isinstance(saved_harness, str) else None
    )
    if not project_harness:
        project_harness = canonicalize_harness(project_agent_harness)
    native = native_coding_agent_for_harness(agent_harness)
    if (
        has_own_agent
        and "harness" not in overrides
        and native is not None
        and project_harness
        and project_harness != AUTO_HARNESS_SENTINEL
        and native.harness != project_harness
    ):
        config = {key: value for key, value in config.items() if key != "harness"}
    effective_harness = (
        overrides.get("harness", config.get("harness")) or agent_harness or project_harness
    )
    if request_fields is not None and "harness_override" in request_fields:
        effective_harness = request_fields["harness_override"] or agent_harness
    if (
        project_harness
        and project_harness != AUTO_HARNESS_SENTINEL
        and isinstance(effective_harness, str)
        and canonicalize_harness(effective_harness) != project_harness
    ):
        # Model and effort defaults belong to the project's concrete harness.
        config = {key: value for key, value in config.items() if key not in {"model", "effort"}}
    merged = {**config, **overrides}
    # A project mode travels only with the project's own agent and concrete harness.
    if "permission_mode" not in overrides and (
        has_own_agent
        or "harness" in overrides
        or not config.get("harness")
        or config["harness"] == AUTO_HARNESS_SENTINEL
    ):
        merged.pop("permission_mode", None)
    if merged.get("host_id") == SANDBOX_HOST_CHOICE:
        del merged["host_id"]
    if merged.get("host_id") is None and "use_worktree" not in overrides:
        merged.pop("use_worktree", None)
    return merged


def identity_create_fields(
    overrides: Mapping[str, Any], *, explicit: Collection[str]
) -> dict[str, Any]:
    """The create-request values *overrides* supplies for fields not in *explicit*.

    An identity chooses how its sessions run only through ``permission_mode``, and
    never a mode that skips approval; launch args can't be checked for that, so an
    identity that sets them is refused. A request that sets its own permission mode
    or launch args decides how the session runs, so the identity's mode doesn't apply.

    :raises OmnigentError: ``INVALID_INPUT`` for identity launch args or a mode that
        skips approval.
    """
    if overrides.get("terminal_launch_args"):
        raise _invalid(
            "An identity's sessions can't take launch args; set its permission_mode instead"
        )
    fields = {
        field: overrides[key]
        for key, field in _FIELD_FOR_KEY.items()
        if key in overrides and field not in explicit
    }
    if _PERMISSION_FIELDS & set(explicit):
        fields.pop("permission_mode", None)
    if overrides.get("use_worktree") is True and "git" not in explicit:
        base_branch = overrides.get("base_branch")
        fields["git"] = {"branch_name": f"worktree-{uuid.uuid4().hex[:12]}"}
        if base_branch:
            fields["git"]["base_branch"] = base_branch
    mode = fields.get("permission_mode")
    if mode is not None and not isinstance(mode, str):
        raise _invalid("An identity session permission_mode must be a string or null")
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise _invalid("An identity's sessions can't use a mode that skips approval")
    return fields


def auto_compact_window_value(value: object) -> int:
    """*value* as an auto-compaction token count; anything but a whole number in range is refused.

    :raises OmnigentError: ``INVALID_INPUT`` for a value that isn't a whole number in the
        store's range, :data:`AUTO_COMPACT_WINDOW_MIN` to :data:`AUTO_COMPACT_WINDOW_MAX`.
    """
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not AUTO_COMPACT_WINDOW_MIN <= value <= AUTO_COMPACT_WINDOW_MAX
    ):
        raise _invalid(
            f"auto_compact_window must be a whole number from {AUTO_COMPACT_WINDOW_MIN} "
            f"to {AUTO_COMPACT_WINDOW_MAX}"
        )
    return value


def identity_launch_labels(launch_settings: Mapping[str, Any]) -> dict[str, str]:
    """The session labels a role's launch settings set, from the merged role-over-project values.

    Every role session gets the auto-compaction window, the default when neither the role
    nor its project sets one.
    """
    window = auto_compact_window_value(
        launch_settings.get("auto_compact_window", AUTO_COMPACT_WINDOW_DEFAULT)
    )
    return {AUTO_COMPACT_WINDOW_LABEL_KEY: str(window)}


def identity_session_launch_window(
    labels: Mapping[str, Any], project_config: Mapping[str, Any], overrides: Mapping[str, Any]
) -> int | None:
    """The auto-compaction window an identity session launches with, from the current settings.

    Resolved at each runner init rather than read from the stored label, so sessions
    created before the label existed get the default, and override edits apply at the
    next restart. ``None`` for a session that isn't an identity's.
    """
    if PROJECT_IDENTITY_LABEL_KEY not in labels:
        return None
    merged = with_project_defaults(overrides, project_config)
    return auto_compact_window_label_value(
        identity_launch_labels(merged)[AUTO_COMPACT_WINDOW_LABEL_KEY]
    )


def automation_session_launch_window(labels: Mapping[str, Any]) -> int | None:
    """The window an automation session launches with while its flag is on, or ``None``.

    A role session resolves its own window, so only a session without the identity binding
    gets this one, and only where :func:`takes_auto_compact_window` names it an automation's.
    """
    if PROJECT_IDENTITY_LABEL_KEY in labels or not takes_auto_compact_window(labels):
        return None
    return AUTO_COMPACT_WINDOW_DEFAULT if automation_compact_window_enabled() else None


def identity_launch_label_updates(labels: Mapping[str, Any] | None) -> dict[str, str]:
    """Only server-generated launch settings from a role's prepared labels."""
    from omnigent.factory.role_launch import ROLE_PERMISSION_CONFIG_LABEL_KEY

    window = (
        auto_compact_window_label_value(labels.get(AUTO_COMPACT_WINDOW_LABEL_KEY))
        if labels
        else None
    )
    updates = {} if window is None else {AUTO_COMPACT_WINDOW_LABEL_KEY: str(window)}
    if labels and isinstance(record := labels.get(ROLE_PERMISSION_CONFIG_LABEL_KEY), str):
        updates[ROLE_PERMISSION_CONFIG_LABEL_KEY] = record
    return updates


def identity_start_key(
    identity_id: str,
    active_session_id: str | None,
    fields: Mapping[str, Any],
    *,
    generated_worktree: bool = False,
) -> str:
    """Join only starts with the same binding and resolved launch settings."""
    stable = dict(fields)
    if generated_worktree and isinstance(stable.get("git"), dict):
        stable["git"] = {
            key: value for key, value in stable["git"].items() if key != "branch_name"
        }
    encoded = json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    return (
        f"{identity_id}:{active_session_id if active_session_id is not None else 'none'}:{digest}"
    )
