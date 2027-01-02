"""Built-in session containment policy.

:func:`contain_session` denies five groups of system tools through which one
prompt could outlive its run or reach the rest of its owner's account:

- creating, changing or deleting scheduled tasks, setting reminders or timers, and
  changing a trigger's subscriptions;
- adding a policy to the session;
- writing or deleting long-term memory;
- messaging a session this one did not create, or reading its history or journal;
- starting a session on a host chosen by ID.

Each group can be allowed again by its own parameter. It suits a session whose
prompt includes text its owner did not write, such as an automation that answers
messages from a channel. Other session tools, such as sharing or renaming a
session, keep their own access checks and are not gated here.

The sessions a session created are remembered in ``session_state`` from the
results of ``sys_session_create``, so it can keep messaging and reading its own
workers: the :data:`MAX_CREATED_SESSIONS` it created most recently. An older one
can no longer be reached, which suits a long-running session that starts a worker
per item. A session can always read its own history.

YAML usage::

    policies:
      contained:
        type: function
        function:
          path: omnigent.policies.builtins.containment.contain_session
          arguments: {allow_memory_writes: true}
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from omnigent.policies.builtins._tool_calls import (
    deny,
    parse_result_payload,
    parse_tool_call,
)
from omnigent.policies.schema import PolicyEvent, PolicyResponse

# Session-state key for the IDs of sessions this session created.
CREATED_SESSIONS_STATE_KEY = "contained_created_session_ids"
# Created sessions remembered per session, newest last; older ones are forgotten.
MAX_CREATED_SESSIONS = 200

_SCHEDULED_TASK_TOOLS = frozenset(
    {
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_scheduled_task_delete",
        "sys_reminder_set",
        # A timer is a scheduled task that wakes the session later, once or repeatedly.
        "sys_timer_set",
        # A watcher runs a background check and wakes the session later when it triggers.
        "sys_watch_set",
        "sys_wait_set",
        # Changes which events keep triggering the automation that continues the session.
        "sys_trigger_subscription_update",
    }
)
_POLICY_TOOLS = frozenset({"sys_add_policy"})
_MEMORY_WRITE_TOOLS = frozenset({"memory_write", "memory_delete"})
_SESSION_CREATE_TOOL = "sys_session_create"
# The status of a create that made the session but could not deliver its first message.
_CREATED_WITHOUT_FIRST_MESSAGE = "created_initial_message_failed"
_SESSION_MESSAGE_TOOL = "sys_session_message"
# Tools that read a session named by ``conversation_id``: any session its owner can
# read. With none named, the journal tool reads the session's own.
_SESSION_READ_TOOLS = frozenset({"sys_session_get_history", "sys_journal_read"})
# Result fields that carry a created session's ID.
_CREATED_SESSION_ID_KEYS = ("conversation_id", "session_id")
# Server prefixes a harness may put before a system tool's name.
_TOOL_PREFIXES: tuple[str, ...] = ("mcp__omnigent__",)


@dataclass(frozen=True)
class _ContainmentConfig:
    """
    Resolved configuration passed to the decision helper.

    :param allow_scheduled_task_changes: Whether scheduled tasks, reminders and timers
        may be set or changed.
    :param allow_policy_changes: Whether policies may be added to the session.
    :param allow_memory_writes: Whether long-term memory may be written or deleted.
    :param allow_other_sessions: Whether sessions this one did not create may be
        messaged and have their history and journal read.
    :param allow_host_placement: Whether a session may be started on a host chosen by ID.
    :param deny_reason: Reason prefix for DENY decisions.
    """

    allow_scheduled_task_changes: bool
    allow_policy_changes: bool
    allow_memory_writes: bool
    allow_other_sessions: bool
    allow_host_placement: bool
    deny_reason: str


def _created_session_ids(event: PolicyEvent) -> set[str]:
    """
    The IDs of sessions this session created, from ``session_state``.

    :param event: The policy event.
    :returns: The created session IDs (empty when none are recorded).
    """
    recorded = (event.get("session_state") or {}).get(CREATED_SESSIONS_STATE_KEY)
    return set(recorded) if isinstance(recorded, list) else set()


def _decide_tool_call(event: PolicyEvent, config: _ContainmentConfig) -> PolicyResponse | None:
    """
    Apply the containment rules to one ``tool_call`` event.

    :param event: The ``tool_call`` policy event.
    :param config: Resolved configuration.
    :returns: A DENY response, or ``None`` to abstain.
    """
    parsed = parse_tool_call(event, _TOOL_PREFIXES)
    if parsed is None:
        return None
    tool, args = parsed.canonical, parsed.args
    if tool in _SCHEDULED_TASK_TOOLS and not config.allow_scheduled_task_changes:
        return deny(f"{config.deny_reason} Changing scheduled tasks is not permitted.")
    if tool in _POLICY_TOOLS and not config.allow_policy_changes:
        return deny(f"{config.deny_reason} Adding policies is not permitted.")
    if tool in _MEMORY_WRITE_TOOLS and not config.allow_memory_writes:
        return deny(f"{config.deny_reason} Writing memory is not permitted.")
    if (
        tool == _SESSION_CREATE_TOOL
        and not config.allow_host_placement
        and args.get("placement") == "host"
    ):
        return deny(
            f"{config.deny_reason} Starting a session on a host chosen by ID is not permitted."
        )
    if (
        tool == _SESSION_MESSAGE_TOOL
        and not config.allow_other_sessions
        and args.get("session_id") not in _created_session_ids(event)
    ):
        return deny(f"{config.deny_reason} Messaging is limited to sessions this session created.")
    if tool in _SESSION_READ_TOOLS and not config.allow_other_sessions:
        own = (event.get("context") or {}).get("conversation_id")
        target = args.get("conversation_id")
        if target is not None and target != own and target not in _created_session_ids(event):
            return deny(
                f"{config.deny_reason} Reading a session's history or journal is limited "
                "to this session and the sessions it created."
            )
    return None


def _record_created_session(event: PolicyEvent) -> PolicyResponse | None:
    """
    Record the ID of a session that ``sys_session_create`` reports it created.

    :param event: A ``tool_result`` event.
    :returns: ALLOW with a SET ``state_updates`` entry holding the newest IDs, or
        ``None`` when the result names no new session.
    """
    raw_tool = event.get("target")
    if not isinstance(raw_tool, str) or raw_tool.removeprefix(_TOOL_PREFIXES[0]) != (
        _SESSION_CREATE_TOOL
    ):
        return None
    result = parse_result_payload(event.get("data"))
    if not isinstance(result, dict):
        return None
    # A create whose first message failed still made the session, and says so.
    if result.get("error") and result.get("status") != _CREATED_WITHOUT_FIRST_MESSAGE:
        return None
    created = {
        value
        for key in _CREATED_SESSION_ID_KEYS
        if isinstance(value := result.get(key), str) and value
    }
    recorded = (event.get("session_state") or {}).get(CREATED_SESSIONS_STATE_KEY)
    known = (
        [entry for entry in recorded if isinstance(entry, str)]
        if isinstance(recorded, list)
        else []
    )
    new = sorted(created.difference(known))
    if not new:
        return None
    kept = (known + new)[-MAX_CREATED_SESSIONS:]
    return {
        "result": "ALLOW",
        "state_updates": [{"key": CREATED_SESSIONS_STATE_KEY, "action": "set", "value": kept}],
    }


def contain_session(
    *,
    allow_scheduled_task_changes: bool = False,
    allow_policy_changes: bool = False,
    allow_memory_writes: bool = False,
    allow_other_sessions: bool = False,
    allow_host_placement: bool = False,
    deny_reason: str = "Blocked by the session containment policy.",
) -> Callable[[PolicyEvent], PolicyResponse | None]:
    """
    Build a session containment policy callable.

    :param allow_scheduled_task_changes: Allow creating, updating and deleting
        scheduled tasks and setting reminders and timers. Default ``False``.
    :param allow_policy_changes: Allow adding policies to the session. Default ``False``.
    :param allow_memory_writes: Allow writing and deleting long-term memory.
        Default ``False``.
    :param allow_other_sessions: Allow messaging sessions this session did not
        create and reading their history and journal. Default ``False``.
    :param allow_host_placement: Allow starting a session on a host chosen by ID.
        Default ``False``.
    :param deny_reason: Reason text attached to DENY decisions.
    :returns: A one-argument policy callable.
    """
    config = _ContainmentConfig(
        allow_scheduled_task_changes=allow_scheduled_task_changes,
        allow_policy_changes=allow_policy_changes,
        allow_memory_writes=allow_memory_writes,
        allow_other_sessions=allow_other_sessions,
        allow_host_placement=allow_host_placement,
        deny_reason=deny_reason,
    )

    def _evaluate(event: PolicyEvent) -> PolicyResponse | None:
        """
        Route an event: remember created sessions on results, gate tool calls.

        :param event: The policy event.
        :returns: A :class:`PolicyResponse`, or ``None`` to abstain.
        """
        phase = event.get("type")
        if phase == "tool_result":
            return _record_created_session(event)
        if phase == "tool_call":
            return _decide_tool_call(event, config)
        return None

    return _evaluate


def _allow_param(description: str) -> dict[str, object]:
    """A boolean ``allow_*`` parameter's schema, off by default."""
    return {"type": "boolean", "description": description, "default": False}


POLICY_REGISTRY: list[dict[str, Any]] = [  # type: ignore[explicit-any]
    {
        "handler": "omnigent.policies.builtins.containment.contain_session",
        "kind": "factory",
        "name": "Session Containment",
        "description": (
            "Denies five groups of system tools: changing scheduled tasks, reminders "
            "and timers; adding policies; writing memory; messaging sessions it did not "
            "create or reading their history or journal; and starting sessions on a host "
            "chosen by ID. Each can be allowed "
            "again. It does not isolate an account: sharing and other session tools "
            "keep their own access checks."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "allow_scheduled_task_changes": _allow_param(
                    "Allow creating, updating and deleting scheduled tasks, reminders and timers."
                ),
                "allow_policy_changes": _allow_param("Allow adding policies to the session."),
                "allow_memory_writes": _allow_param(
                    "Allow writing and deleting long-term memory."
                ),
                "allow_other_sessions": _allow_param(
                    "Allow messaging sessions this session did not create and reading "
                    "their history and journal."
                ),
                "allow_host_placement": _allow_param(
                    "Allow starting a session on a host chosen by ID."
                ),
                "deny_reason": {
                    "type": "string",
                    "description": "Reason text attached to DENY decisions.",
                },
            },
        },
        "automation_default": {"name": "session_containment"},
    },
]
