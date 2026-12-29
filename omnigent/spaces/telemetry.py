"""Space attributes for the request audit row.

A Space route or service calls :func:`note` with the facts it knows. Each value
lands on the request's audit end row (see
:func:`omnigent.debug_logging.add_audit_attrs`), and the row is written only when
the debug-log sink is on. Nothing here changes a response.

Only the keys in this module are accepted. A key is checked against its kind:

* an enum (a fixed set of words, such as ``agent`` or ``republish``);
* a boolean, written as ``true`` or ``false``;
* a count, a non-negative integer;
* an identifier (a space or action ID) that matches the ID form.

A value of the wrong kind is dropped, or mapped to the enum's ``other`` value. A
value never comes from request content, so a title, HTML, a record, a prompt, an
action name or params cannot reach the row: those fields are not in the allowlist,
and an enum rejects any string it does not name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from opentelemetry import metrics

from omnigent.debug_logging import add_audit_attrs
from omnigent.runtime.telemetry import telemetry_guarded
from omnigent.spaces.actions import ACTION_STATES

VIEWER_CREATE_SOURCES: Final[frozenset[str]] = frozenset(
    {
        "new_dialog_custom",
        "new_dialog_builtin_template",
        "session_rail",
    }
)
CREATE_SOURCES: Final[frozenset[str]] = VIEWER_CREATE_SOURCES | frozenset(
    {
        "shared_template",
        "copy",
        "session_agent",
        "factory_lead",
        "viewer_api",
    }
)
BUILTIN_SPACE_TEMPLATES: Final[frozenset[str]] = frozenset(
    {
        "where-was-i",
        "data-story",
        "hill-climber",
        "bug-burndown",
        "kpi-keeper",
        "blank",
    }
)
SPACE_LINK_TARGETS: Final[frozenset[str]] = frozenset({"session", "factory_project"})
SPACE_LINK_ACTIONS: Final[frozenset[str]] = frozenset({"link", "unlink", "replace"})

_IDENTIFIER: Final = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_MAX_COUNT: Final = 1_000_000

_RPC_METHODS: Final = frozenset(
    {
        "data.v1.get",
        "data.v1.list",
        "data.v1.changes",
        "data.v1.create",
        "data.v1.replace",
        "data.v1.delete",
    }
)

# Error codes the space routes answer with, and the reasons their details carry. An
# error outside these sets is recorded as ``OTHER`` or ``other``.
_ERROR_CODES: Final = frozenset(
    {
        "NOT_FOUND",
        "CONFLICT",
        "CONSTRAINT_VIOLATION",
        "PERMISSION_DENIED",
        "UNAVAILABLE",
        "UNAUTHENTICATED",
        "INVALID_ARGUMENT",
        "RESOURCE_EXHAUSTED",
        "DATA_LOSS",
        "UNSUPPORTED",
    }
)
_ERROR_REASONS: Final = frozenset(
    {
        "already_exists",
        "busy",
        "concurrent_write",
        "constraint_violation",
        "grants_exist",
        "incomplete_change",
        "operation_reuse",
        "version_mismatch",
        "too_many_open_actions",
        "rule_state_full",
        "runner_offline",
        "session_unavailable",
        "sessions_not_all_read",
    }
)

_ENUMS: Final[dict[str, frozenset[str]]] = {
    "space_caller": frozenset({"viewer", "agent"}),
    "space_create_source": CREATE_SOURCES,
    "space_builtin_template": BUILTIN_SPACE_TEMPLATES | {"other"},
    "space_link_target": SPACE_LINK_TARGETS,
    "space_link_action": SPACE_LINK_ACTIONS,
    "space_publish_kind": frozenset({"first", "republish"}),
    "space_action_state": frozenset(ACTION_STATES),
    "space_action_prior_state": frozenset(ACTION_STATES),
    "space_rpc_method": _RPC_METHODS | {"other"},
    "space_rpc_scope": frozenset({"shared", "viewer"}),
    "space_rpc_result": frozenset({"ok", "error"}),
    "space_comment_status": frozenset({"draft", "addressed"}),
    "space_error_code": _ERROR_CODES | {"OTHER"},
    "space_error_reason": _ERROR_REASONS | {"other"},
    "space_html_size": frozenset({"under_16_kb", "under_256_kb", "under_1_mb", "over_1_mb"}),
}
# The value an out-of-set entry takes. Enums without one drop the entry instead.
_FALLBACK: Final[dict[str, str]] = {
    "space_builtin_template": "other",
    "space_rpc_method": "other",
    "space_error_code": "OTHER",
    "space_error_reason": "other",
}
_BOOLEANS: Final = frozenset(
    {
        "space_draft",
        "space_as_template",
        "space_link_changed",
        "space_derived",
        "space_has_guide",
        "space_merged",
        "space_delivered",
        "space_action_created",
    }
)
_COUNTS: Final = frozenset(
    {
        "space_capability_count",
        "space_collection_count",
        "space_action_count",
        "space_constraint_count",
    }
)
_IDENTIFIERS: Final = frozenset({"space_id", "space_action_id"})
_KNOWN: Final = frozenset(_ENUMS) | _BOOLEANS | _COUNTS | _IDENTIFIERS


def note(**attributes: object) -> None:
    """Record Space attributes on the current request's audit row.

    A no-op outside a request, and when the debug-log sink is off (the audit helper
    then ignores them). A value that does not fit its field is dropped, so a request
    never fails over telemetry.

    :param attributes: Fields named in this module, e.g. ``space_publish_kind="first"``.
    :raises ValueError: For a key this module does not define. Keys are fixed in the
        code, so this is a programming error that the tests catch.
    """
    cleaned = clean_attributes(attributes)
    if cleaned:
        add_audit_attrs(**cleaned)


def clean_attributes(attributes: Mapping[str, object]) -> dict[str, str]:
    """The audit attributes *attributes* turns into; the fields :func:`note` records.

    :raises ValueError: For a key this module does not define.
    """
    unknown = [key for key in attributes if key not in _KNOWN]
    if unknown:
        raise ValueError(f"not a Space telemetry field: {', '.join(sorted(unknown))}")
    cleaned: dict[str, str] = {}
    for key, value in attributes.items():
        text = _clean(key, value)
        if text is not None:
            cleaned[key] = text
    return cleaned


def _clean(key: str, value: object) -> str | None:
    if key in _BOOLEANS:
        return ("true" if value else "false") if isinstance(value, bool) else None
    if key in _COUNTS:
        if type(value) is int and 0 <= value <= _MAX_COUNT:
            return str(value)
        return None
    if key in _IDENTIFIERS:
        if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
            return value
        return None
    allowed = _ENUMS[key]
    if isinstance(value, str) and value in allowed:
        return value
    return _FALLBACK.get(key)


def html_size_bucket(size: int) -> str:
    """The bucket a revision's HTML size (in bytes) is recorded as."""
    if size < 16 * 1024:
        return "under_16_kb"
    if size < 256 * 1024:
        return "under_256_kb"
    if size < 1024 * 1024:
        return "under_1_mb"
    return "over_1_mb"


@telemetry_guarded
def record_space_created(
    *,
    source: str,
    caller: str,
    as_template: bool = False,
    builtin_template: str | None = None,
) -> None:
    """Count Space creations with bounded source and caller labels."""
    clean_source = _clean("space_create_source", source)
    clean_caller = _clean("space_caller", caller)
    if clean_source is None or clean_caller is None:
        return
    attributes: dict[str, str] = {
        "source": clean_source,
        "caller": clean_caller,
        "as_template": "true" if as_template else "false",
    }
    if clean_source == "new_dialog_builtin_template":
        attributes["builtin_template"] = (
            _clean("space_builtin_template", builtin_template) or "other"
        )
    metrics.get_meter("omnigent.spaces").create_counter(
        "omnigent.spaces.created",
        description="Spaces created, by creation source and caller.",
    ).add(1, attributes=attributes)


@telemetry_guarded
def record_space_link(*, target: str, action: str, caller: str) -> None:
    """Count Space link, unlink, and replace transitions for sessions and Factory projects."""
    clean_target = _clean("space_link_target", target)
    clean_action = _clean("space_link_action", action)
    clean_caller = _clean("space_caller", caller)
    if clean_target is None or clean_action is None or clean_caller is None:
        return
    metrics.get_meter("omnigent.spaces").create_counter(
        "omnigent.spaces.link.changes",
        description=(
            "Space link, unlink, and replace transitions for sessions and Factory projects."
        ),
    ).add(
        1,
        attributes={
            "target": clean_target,
            "action": clean_action,
            "caller": clean_caller,
        },
    )
