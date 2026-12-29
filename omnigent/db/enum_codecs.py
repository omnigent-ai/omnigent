"""Name↔int codecs for enum-like columns stored as ``SMALLINT``.

Several low-cardinality closed-set columns (``conversations.kind``,
``conversation_items.type``/``status``, ``comments.status``,
``account_tokens.kind``, ``policies.type``, ``policies.scope``,
``hosts.status``, ``agents.kind``, ``scheduled_tasks.state``,
``scheduled_tasks.execution_target``,
``scheduled_task_runs.status``, ``session_journal_entries.kind``,
``inbox_items.status``, ``memories.actor_type``) are stored as integer codes
rather than their string names — smaller rows and a tighter ``CHECK`` than a free ``VARCHAR``.
The string names remain the
contract for entities, the HTTP API, the web client, and the SDKs; the
integer form never leaves the store row↔entity boundary. These codecs are
the single place that translates between the two.

Codes are STABLE and append-only: never renumber or reuse a shipped code,
and leave gaps rather than reordering, so old rows keep their meaning.
This mirrors :data:`omnigent.server.auth.LEVEL_READ` and friends, the
existing int-coded ``session_permissions.level``.
"""

from __future__ import annotations

from omnigent.entities.conversation import ITEM_TYPE_TO_DATA_CLS

# ── Code tables (name → stable int code) ───────────────

CONVERSATION_KIND: dict[str, int] = {
    "default": 1,
    "sub_agent": 2,
}

# Item type codes. The key set is kept in lock-step with
# ITEM_TYPE_TO_DATA_CLS (the app-layer source of truth) by
# _assert_item_type_codes_cover_data_classes below, so a newly added item
# type cannot ship without a code. Codes are append-only.
ITEM_TYPE: dict[str, int] = {
    "message": 1,
    "function_call": 2,
    "function_call_output": 3,
    "reasoning": 4,
    "error": 5,
    "compaction": 6,
    "native_tool": 7,
    "resource_event": 8,
    "routing_decision": 9,
    "slash_command": 10,
    "terminal_command": 11,
}

# Item status codes. Only "completed" is written today (items are final on
# append), but the field is semantically an OpenAI-style status that may
# widen, so codes for the rest of that vocabulary are reserved up front and
# the column CHECK admits all of them.
ITEM_STATUS: dict[str, int] = {
    "completed": 1,
    "in_progress": 2,
    "incomplete": 3,
    "failed": 4,
}

COMMENT_STATUS: dict[str, int] = {
    "draft": 1,
    "addressed": 2,
}

# Last relay-observed turn status persisted on the conversation's metadata
# row (``omnigent_conversation_metadata.live_status``) so any server replica
# can serve the sidebar's activity state, not just the pod holding the
# runner tunnel.
SESSION_LIVE_STATUS: dict[str, int] = {
    "idle": 1,
    "running": 2,
    "waiting": 3,
    "failed": 4,
}

ACCOUNT_TOKEN_KIND: dict[str, int] = {
    "invite": 1,
    "magic": 2,
}

POLICY_TYPE: dict[str, int] = {
    "python": 1,
    "url": 2,
}

DEVICE_GRANT_STATUS: dict[str, int] = {
    "pending": 1,
    "approved": 2,
    "denied": 3,
    "redeemed": 4,
    "revoked": 5,
}

HOST_STATUS: dict[str, int] = {
    "online": 1,
    "offline": 2,
}

AGENT_KIND: dict[str, int] = {
    "server": 1,
    "user": 2,
}

POLICY_SCOPE: dict[str, int] = {
    "default": 1,
    "session": 2,
}

SCHEDULED_TASK_STATE: dict[str, int] = {
    "active": 1,
    "paused": 2,
    "deleted": 3,
    "completed": 4,
}

SCHEDULED_TASK_EXECUTION_TARGET: dict[str, int] = {
    "connected_host": 1,
    "managed_sandbox": 2,
}

SCHEDULED_TASK_KIND: dict[str, int] = {
    "automation": 1,
    "reminder": 2,
    "timer": 3,
}

SCHEDULED_TASK_SESSION_MODE: dict[str, int] = {
    "new": 1,
    "continue": 2,
}

# What a due occurrence does while the task's previous run is still going.
SCHEDULED_TASK_OVERLAP_MODE: dict[str, int] = {
    "allow": 1,
    "skip": 2,
    "queue": 3,
}

SCHEDULED_TASK_RUN_STATUS: dict[str, int] = {
    "scheduled": 1,
    "running": 2,
    "succeeded": 3,
    "failed": 4,
    "skipped": 5,
    "starting": 6,
}

# What started a run: the prefix of its trigger key, as a code an index can seek.
SCHEDULED_TASK_RUN_TRIGGER_KIND: dict[str, int] = {
    "schedule": 1,
    "manual": 2,
    "retry": 3,
}

# Whether a claimed run's prompt has left the executor that claimed it.
SCHEDULED_TASK_RUN_PROMPT_DISPATCH: dict[str, int] = {
    "not_started": 1,
    "started": 2,
}

# How a run's turn or startup ended (omnigent.server.scheduled.run_outcome). The column has
# no CHECK, so a new outcome needs no migration.
SCHEDULED_TASK_RUN_EXECUTION_OUTCOME: dict[str, int] = {
    "completed": 1,
    "idle_unconfirmed": 2,
    "interrupted": 3,
    "policy_denied": 4,
    "turn_failed": 5,
    "runner_lost": 6,
    "auth_required": 7,
    "sandbox_boot_failed": 8,
    "startup_failed": 9,
}

# The last transition a run's row recorded. No CHECK, like the outcome.
SCHEDULED_TASK_RUN_DELIVERY_STAGE: dict[str, int] = {
    "session_running": 1,
    "prompt_delivered": 2,
    "startup_failed": 3,
    "turn_ended": 4,
}

# Journal entry kinds. The column has no CHECK, so a new kind needs no migration.
JOURNAL_ENTRY_KIND: dict[str, int] = {
    "status": 1,
    "note": 2,
    "dispatch": 3,
    "dispatch_result": 4,
    "plan": 5,
    "plan_status": 6,
}

# Proactive-agent Inbox items (``inbox_items``).
INBOX_ITEM_STATUS: dict[str, int] = {
    "unread": 1,
    "read": 2,
    "done": 3,
    "dismissed": 4,
}

# Whose memory a ``memories`` row is. The column's CHECK lists these codes, so a
# new type also needs a migration.
MEMORY_ACTOR_TYPE: dict[str, int] = {
    "user": 1,
}


def _assert_item_type_codes_cover_data_classes() -> None:
    """
    Guard that :data:`ITEM_TYPE` matches the app's item-type registry.

    Raised at import time (and asserted by a unit test) so a new item type
    added to ``ITEM_TYPE_TO_DATA_CLS`` without a corresponding code fails
    loudly instead of silently breaking persistence.

    :raises RuntimeError: If the two key sets diverge.
    """
    missing = set(ITEM_TYPE_TO_DATA_CLS) - set(ITEM_TYPE)
    extra = set(ITEM_TYPE) - set(ITEM_TYPE_TO_DATA_CLS)
    if missing or extra:
        raise RuntimeError(
            "ITEM_TYPE codes are out of sync with ITEM_TYPE_TO_DATA_CLS "
            f"(missing codes for {sorted(missing)}, "
            f"unknown types {sorted(extra)})."
        )


_assert_item_type_codes_cover_data_classes()


# ── Encode / decode ────────────────────────────────────


def _invert(table: dict[str, int]) -> dict[int, str]:
    """Return the code→name inverse of a name→code table."""
    return {code: name for name, code in table.items()}


_CODE_TO_NAME: dict[int, dict[int, str]] = {}


def _encode(table: dict[str, int], name: str, *, field: str) -> int:
    """
    Map an enum *name* to its stable integer code.

    :param table: The name→code table for the field.
    :param name: The string enum name, e.g. ``"sub_agent"``.
    :param field: Field label used in the error message, e.g.
        ``"conversations.kind"``.
    :returns: The integer code.
    :raises ValueError: If *name* is not a known value for the field.
    """
    try:
        return table[name]
    except KeyError:
        raise ValueError(f"unknown {field} value: {name!r}") from None


def _decode(table: dict[str, int], code: int, *, field: str) -> str:
    """
    Map an integer *code* back to its enum name.

    :param table: The name→code table for the field.
    :param code: The stored integer code.
    :param field: Field label used in the error message, e.g.
        ``"conversations.kind"``.
    :returns: The string enum name.
    :raises ValueError: If *code* is not a known code for the field.
    """
    inverse = _CODE_TO_NAME.get(id(table))
    if inverse is None:
        inverse = _invert(table)
        _CODE_TO_NAME[id(table)] = inverse
    try:
        return inverse[code]
    except KeyError:
        raise ValueError(f"unknown {field} code: {code!r}") from None


def encode_conversation_kind(name: str) -> int:
    """Encode a ``conversations.kind`` name to its int code."""
    return _encode(CONVERSATION_KIND, name, field="conversations.kind")


def decode_conversation_kind(code: int) -> str:
    """Decode a ``conversations.kind`` int code to its name."""
    return _decode(CONVERSATION_KIND, code, field="conversations.kind")


def encode_item_type(name: str) -> int:
    """Encode a ``conversation_items.type`` name to its int code."""
    return _encode(ITEM_TYPE, name, field="conversation_items.type")


def decode_item_type(code: int) -> str:
    """Decode a ``conversation_items.type`` int code to its name."""
    return _decode(ITEM_TYPE, code, field="conversation_items.type")


def encode_item_status(name: str) -> int:
    """Encode a ``conversation_items.status`` name to its int code."""
    return _encode(ITEM_STATUS, name, field="conversation_items.status")


def decode_item_status(code: int) -> str:
    """Decode a ``conversation_items.status`` int code to its name."""
    return _decode(ITEM_STATUS, code, field="conversation_items.status")


def encode_comment_status(name: str) -> int:
    """Encode a ``comments.status`` name to its int code."""
    return _encode(COMMENT_STATUS, name, field="comments.status")


def decode_comment_status(code: int) -> str:
    """Decode a ``comments.status`` int code to its name."""
    return _decode(COMMENT_STATUS, code, field="comments.status")


def encode_session_live_status(name: str) -> int:
    """Encode an ``omnigent_conversation_metadata.live_status`` name to its int code."""
    return _encode(SESSION_LIVE_STATUS, name, field="omnigent_conversation_metadata.live_status")


def decode_session_live_status(code: int) -> str:
    """Decode an ``omnigent_conversation_metadata.live_status`` int code to its name."""
    return _decode(SESSION_LIVE_STATUS, code, field="omnigent_conversation_metadata.live_status")


def encode_account_token_kind(name: str) -> int:
    """Encode an ``account_tokens.kind`` name to its int code."""
    return _encode(ACCOUNT_TOKEN_KIND, name, field="account_tokens.kind")


def decode_account_token_kind(code: int) -> str:
    """Decode an ``account_tokens.kind`` int code to its name."""
    return _decode(ACCOUNT_TOKEN_KIND, code, field="account_tokens.kind")


def encode_device_grant_status(name: str) -> int:
    """Encode a ``device_grants.status`` name to its int code."""
    return _encode(DEVICE_GRANT_STATUS, name, field="device_grants.status")


def decode_device_grant_status(code: int) -> str:
    """Decode a ``device_grants.status`` int code to its name."""
    return _decode(DEVICE_GRANT_STATUS, code, field="device_grants.status")


def encode_policy_type(name: str) -> int:
    """Encode a ``policies.type`` name to its int code."""
    return _encode(POLICY_TYPE, name, field="policies.type")


def decode_policy_type(code: int) -> str:
    """Decode a ``policies.type`` int code to its name."""
    return _decode(POLICY_TYPE, code, field="policies.type")


def encode_host_status(name: str) -> int:
    """Encode a ``hosts.status`` name to its int code."""
    return _encode(HOST_STATUS, name, field="hosts.status")


def decode_host_status(code: int) -> str:
    """Decode a ``hosts.status`` int code to its name."""
    return _decode(HOST_STATUS, code, field="hosts.status")


def encode_agent_kind(name: str) -> int:
    """Encode an ``agents.kind`` name to its int code."""
    return _encode(AGENT_KIND, name, field="agents.kind")


def decode_agent_kind(code: int) -> str:
    """Decode an ``agents.kind`` int code to its name."""
    return _decode(AGENT_KIND, code, field="agents.kind")


def encode_policy_scope(name: str) -> int:
    """Encode a ``policies.scope`` name to its int code."""
    return _encode(POLICY_SCOPE, name, field="policies.scope")


def decode_policy_scope(code: int) -> str:
    """Decode a ``policies.scope`` int code to its name."""
    return _decode(POLICY_SCOPE, code, field="policies.scope")


def encode_scheduled_task_state(name: str) -> int:
    """Encode a ``scheduled_tasks.state`` name to its int code."""
    return _encode(SCHEDULED_TASK_STATE, name, field="scheduled_tasks.state")


def decode_scheduled_task_state(code: int) -> str:
    """Decode a ``scheduled_tasks.state`` int code to its name."""
    return _decode(SCHEDULED_TASK_STATE, code, field="scheduled_tasks.state")


def encode_scheduled_task_execution_target(name: str) -> int:
    """Encode a ``scheduled_tasks.execution_target`` name to its int code."""
    return _encode(SCHEDULED_TASK_EXECUTION_TARGET, name, field="scheduled_tasks.execution_target")


def decode_scheduled_task_execution_target(code: int) -> str:
    """Decode a ``scheduled_tasks.execution_target`` int code to its name."""
    return _decode(SCHEDULED_TASK_EXECUTION_TARGET, code, field="scheduled_tasks.execution_target")


def encode_scheduled_task_kind(name: str) -> int:
    """Encode a ``scheduled_tasks.kind`` name to its int code."""
    return _encode(SCHEDULED_TASK_KIND, name, field="scheduled_tasks.kind")


def decode_scheduled_task_kind(code: int) -> str:
    """Decode a ``scheduled_tasks.kind`` int code to its name."""
    return _decode(SCHEDULED_TASK_KIND, code, field="scheduled_tasks.kind")


def encode_scheduled_task_session_mode(name: str) -> int:
    """Encode a ``scheduled_tasks.session_mode`` name to its int code."""
    return _encode(SCHEDULED_TASK_SESSION_MODE, name, field="scheduled_tasks.session_mode")


def decode_scheduled_task_session_mode(code: int) -> str:
    """Decode a ``scheduled_tasks.session_mode`` int code to its name."""
    return _decode(SCHEDULED_TASK_SESSION_MODE, code, field="scheduled_tasks.session_mode")


def encode_scheduled_task_overlap_mode(name: str) -> int:
    """Encode a ``scheduled_tasks.overlap_mode`` name to its int code."""
    return _encode(SCHEDULED_TASK_OVERLAP_MODE, name, field="scheduled_tasks.overlap_mode")


def decode_scheduled_task_overlap_mode(code: int) -> str:
    """Decode a ``scheduled_tasks.overlap_mode`` int code to its name."""
    return _decode(SCHEDULED_TASK_OVERLAP_MODE, code, field="scheduled_tasks.overlap_mode")


def encode_scheduled_task_run_status(name: str) -> int:
    """Encode a ``scheduled_task_runs.status`` name to its int code."""
    return _encode(SCHEDULED_TASK_RUN_STATUS, name, field="scheduled_task_runs.status")


def decode_scheduled_task_run_status(code: int) -> str:
    """Decode a ``scheduled_task_runs.status`` int code to its name."""
    return _decode(SCHEDULED_TASK_RUN_STATUS, code, field="scheduled_task_runs.status")


def encode_scheduled_task_run_trigger_kind(name: str) -> int:
    """Encode a ``scheduled_task_runs.trigger_kind`` name to its int code."""
    return _encode(SCHEDULED_TASK_RUN_TRIGGER_KIND, name, field="scheduled_task_runs.trigger_kind")


def decode_scheduled_task_run_trigger_kind(code: int) -> str:
    """Decode a ``scheduled_task_runs.trigger_kind`` int code to its name."""
    return _decode(SCHEDULED_TASK_RUN_TRIGGER_KIND, code, field="scheduled_task_runs.trigger_kind")


def encode_scheduled_task_run_prompt_dispatch(name: str) -> int:
    """Encode a ``scheduled_task_runs.prompt_dispatch`` name to its int code."""
    return _encode(
        SCHEDULED_TASK_RUN_PROMPT_DISPATCH, name, field="scheduled_task_runs.prompt_dispatch"
    )


def decode_scheduled_task_run_prompt_dispatch(code: int) -> str:
    """Decode a ``scheduled_task_runs.prompt_dispatch`` int code to its name."""
    return _decode(
        SCHEDULED_TASK_RUN_PROMPT_DISPATCH, code, field="scheduled_task_runs.prompt_dispatch"
    )


def encode_scheduled_task_run_execution_outcome(name: str) -> int:
    """Encode a ``scheduled_task_runs.execution_outcome`` name to its int code."""
    return _encode(
        SCHEDULED_TASK_RUN_EXECUTION_OUTCOME, name, field="scheduled_task_runs.execution_outcome"
    )


def decode_scheduled_task_run_execution_outcome(code: int) -> str:
    """Decode a ``scheduled_task_runs.execution_outcome`` int code to its name."""
    return _decode(
        SCHEDULED_TASK_RUN_EXECUTION_OUTCOME, code, field="scheduled_task_runs.execution_outcome"
    )


def encode_scheduled_task_run_delivery_stage(name: str) -> int:
    """Encode a ``scheduled_task_runs.delivery_stage`` name to its int code."""
    return _encode(
        SCHEDULED_TASK_RUN_DELIVERY_STAGE, name, field="scheduled_task_runs.delivery_stage"
    )


def decode_scheduled_task_run_delivery_stage(code: int) -> str:
    """Decode a ``scheduled_task_runs.delivery_stage`` int code to its name."""
    return _decode(
        SCHEDULED_TASK_RUN_DELIVERY_STAGE, code, field="scheduled_task_runs.delivery_stage"
    )


def encode_journal_entry_kind(name: str) -> int:
    """Encode a ``session_journal_entries.kind`` name to its int code."""
    return _encode(JOURNAL_ENTRY_KIND, name, field="session_journal_entries.kind")


def decode_journal_entry_kind(code: int) -> str:
    """Decode a ``session_journal_entries.kind`` int code to its name."""
    return _decode(JOURNAL_ENTRY_KIND, code, field="session_journal_entries.kind")


def encode_inbox_item_status(name: str) -> int:
    """Encode an ``inbox_items.status`` name to its int code."""
    return _encode(INBOX_ITEM_STATUS, name, field="inbox_items.status")


def decode_inbox_item_status(code: int) -> str:
    """Decode an ``inbox_items.status`` int code to its name."""
    return _decode(INBOX_ITEM_STATUS, code, field="inbox_items.status")


def encode_memory_actor_type(name: str) -> int:
    """Encode a ``memories.actor_type`` name to its int code."""
    return _encode(MEMORY_ACTOR_TYPE, name, field="memories.actor_type")


def decode_memory_actor_type(code: int) -> str:
    """Decode a ``memories.actor_type`` int code to its name."""
    return _decode(MEMORY_ACTOR_TYPE, code, field="memories.actor_type")
