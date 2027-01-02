"""Permission modes for saved automations and the sessions that sessions start."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation, ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label
from omnigent.native.permission_modes import (
    AGENT_DEFAULT_PERMISSION_MODE_HINT,
    APPROVAL_SKIPPING_PERMISSION_MODES,
    CLAUDE_PREAPPROVED_MODES,
    PERMISSION_LAUNCH_ARGS,
    PERMISSION_MODE_CONCEPTS,
    SPEC_PERMISSION_MODE_KEYS,
    created_session_launch_args,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.feature_flags import worker_task_chain_review_enabled
from omnigent.server.routes._sessions.common import (
    _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
)
from omnigent.spec import ExecutorSpec
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_SOURCE_LABEL_KEY,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

# Labels where a running session reports the mode it is in, including a switch made
# inside the CLI, in its harness's vocabulary. Anyone who may edit the session can
# write them too, so they never grant a mode that skips approval.
_REPORTED_PERMISSION_MODE_LABEL_KEYS: dict[str, str] = {
    "claude-native": _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    "codex-native": _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
}
SCHEDULED_PERMISSION_LABEL_KEYS = (
    *_REPORTED_PERMISSION_MODE_LABEL_KEYS.values(),
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
)

_CONTINUATION_LABEL_KEYS = (
    *_REPORTED_PERMISSION_MODE_LABEL_KEYS.values(),
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
)

# Every label scheduled_task_review and session_asks_before_pi_changes read.
REVIEW_SELECTION_LABEL_KEYS: tuple[str, ...] = (
    *_CONTINUATION_LABEL_KEYS,
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
)

# Native harnesses with no tool approval of their own: they ask a person only in a
# mode Omnigent enforces, such as Pi's ``ask``, and never without one.
_HARNESSES_WITHOUT_APPROVAL: frozenset[str] = frozenset({"pi-native"})

INHERITED_APPROVAL_SKIPPING_MESSAGE = (
    "The agent's spec sets permission mode {mode!r}, which skips approval, and an automation "
    "cannot inherit it; set a mode in the agent spec that asks for approval or uses the auto "
    "classifier"
)


def _permission_mode_choices(harness: str | None) -> str:
    """Name the values a task may send for ``harness``, or for every harness when unknown."""
    if harness is None:
        vocabularies = "; ".join(
            f"{name}: {', '.join(map(repr, modes))}"
            for name, modes in PERMISSION_LAUNCH_ARGS.items()
        )
        # The null hint leads because the runner truncates the server errors it relays.
        return (
            f"Use {AGENT_DEFAULT_PERMISSION_MODE_HINT}; other harnesses, such as claude-sdk, "
            f"have no automation permission modes. Native harness modes: {vocabularies}"
        )
    modes = PERMISSION_LAUNCH_ARGS.get(harness)
    if not modes:
        return (
            f"{harness!r} has no automation permission modes; "
            f"use {AGENT_DEFAULT_PERMISSION_MODE_HINT}"
        )
    return f"Use one of {', '.join(map(repr, modes))}, or {AGENT_DEFAULT_PERMISSION_MODE_HINT}"


def validate_scheduled_permission_mode(mode: str | None) -> str | None:
    """Validate the vocabulary before resolving the bound agent's harness."""
    if mode is None:
        return None
    if not any(mode in modes for modes in PERMISSION_LAUNCH_ARGS.values()):
        raise OmnigentError(
            f"Unsupported permission_mode: {mode!r}. {_permission_mode_choices(None)}",
            code=ErrorCode.INVALID_INPUT,
        )
    return mode


async def _scheduled_agent_executor(
    agent: Any, agent_cache: Any
) -> tuple[str | None, ExecutorSpec | None]:
    """Load the saved agent's executor; ``(None, None)`` when it cannot be loaded."""
    if agent is None or agent_cache is None or getattr(agent, "bundle_location", None) is None:
        return None, None
    try:
        loaded = await asyncio.to_thread(
            agent_cache.load,
            agent.id,
            agent.bundle_location,
            expand_env=agent.operator_authored,
        )
        executor = getattr(loaded.spec, "executor", None)
        raw = (executor.config.get("harness") or executor.type) if executor else None
        return canonicalize_harness(raw) or raw, executor
    except Exception:
        _logger.exception("Could not resolve harness for scheduled agent %s", agent.id)
        return None, None


async def scheduled_agent_harness(agent: Any, agent_cache: Any) -> str | None:
    """Resolve the saved agent; return None when its harness cannot be determined."""
    harness, _ = await _scheduled_agent_executor(agent, agent_cache)
    return harness


def permission_mode_launch_options(
    harness: str, permission_mode: str
) -> tuple[list[str] | None, dict[str, str]] | None:
    """Launch args and labels that start ``harness`` in ``permission_mode``.

    ``None`` when the harness has no such mode; ``None`` args keep the CLI's own default.
    """
    args = PERMISSION_LAUNCH_ARGS.get(harness, {}).get(permission_mode)
    if args is None:
        return None
    labels = {}
    if harness == "codex-native" and permission_mode == "bypass":
        labels[CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY] = "1"
    return list(args) or None, labels


def factory_scheduled_launch_args(
    harness: str | None, executor: ExecutorSpec | None, source: Conversation | None
) -> list[str] | None:
    """Keep a safe, supported spec mode or apply the Factory default for this run."""
    from omnigent.factory.role_launch import factory_default_launch_args

    if executor is None or harness not in ("claude-native", "codex-native"):
        return None
    mode = next(
        (executor.config[key] for key in SPEC_PERMISSION_MODE_KEYS if key in executor.config),
        None,
    )
    if isinstance(mode, str):
        try:
            return created_session_launch_args(harness, mode)
        except ValueError:
            # An inherited skip mode or a mode for another harness cannot govern this run.
            pass
    return factory_default_launch_args(harness, source=source)


async def role_source_launch_options(
    source: Conversation,
    agent: Any,
    permission_mode: str | None,
    agent_cache: Any,
    *,
    harness_override: str | None = None,
    preserve_source_permissions: bool = False,
    factory_active: bool = False,
) -> tuple[list[str] | None, dict[str, str]] | None:
    """Validate role-derived scheduled copies before persistence or dispatch.

    Source snapshots retain validated stored arguments; runs use the task mode.
    """
    from omnigent.factory.agent_rules import require_cached_agent_keeps_approval
    from omnigent.factory.role_launch import (
        ACP_ROLE_DEFAULT_MODES,
        require_role_labels,
        role_acp_mode,
        role_create_permission_args,
        role_permission_args,
        role_relaunch_args,
        role_requires_approval,
    )
    from omnigent.native.permission_modes import ACP_PERMISSION_MODE_LABEL_KEY
    from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

    if not role_requires_approval(source.labels):
        return None
    require_role_labels(source.labels)
    if agent is None:
        raise OmnigentError("The role's automation agent is missing", code=ErrorCode.INVALID_INPUT)
    spec = await asyncio.to_thread(
        require_cached_agent_keeps_approval,
        agent_cache,
        agent,
        "This role's automation",
        harness_override=harness_override,
    )
    raw = harness_override or spec.executor.config.get("harness") or spec.executor.type
    harness = canonicalize_harness(raw) or raw
    if harness is None:
        raise OmnigentError(
            "Cannot resolve the role's automation harness", code=ErrorCode.INVALID_INPUT
        )
    if preserve_source_permissions:
        args = role_relaunch_args(harness, source.labels, source.terminal_launch_args)
    else:
        args = (
            factory_scheduled_launch_args(harness, spec.executor, source)
            if factory_active and permission_mode is None
            else None
        )
        if args is None:
            args = role_permission_args(harness, permission_mode)
    labels = {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}
    label = _REPORTED_PERMISSION_MODE_LABEL_KEYS.get(harness)
    if label is not None:
        for mode, canonical in PERMISSION_LAUNCH_ARGS.get(harness, {}).items():
            if canonical == args:
                labels[label] = mode
                break
    if harness in ACP_ROLE_DEFAULT_MODES:
        # An ACP run's mode is a label; a source copy keeps its source's.
        if preserve_source_permissions:
            mode = source.labels.get(ACP_PERMISSION_MODE_LABEL_KEY)
        elif permission_mode is not None:
            role_create_permission_args(harness, permission_mode)
            mode = permission_mode
        else:
            mode = None
        acp_mode = role_acp_mode(harness, mode, spec)
        if acp_mode is not None:
            labels[ACP_PERMISSION_MODE_LABEL_KEY] = acp_mode
    return args, labels


def launch_args_contain(args: Sequence[str], needle: Sequence[str]) -> bool:
    """Whether *needle* appears in *args* as consecutive items."""
    width = len(needle)
    return any(tuple(args[i : i + width]) == tuple(needle) for i in range(len(args) - width + 1))


# Harnesses whose launch settings are read with the CLI's own parsing, so a session
# they start can take their creator's mode.
_INHERITED_MODE_HARNESSES = frozenset({"claude-native", "codex-native", "genie"})


# Codex's built-in permission profiles, as the sandbox each one selects.
_CODEX_PROFILE_SANDBOXES = {":danger-full-access": "danger-full-access", ":read-only": "read-only"}
# Codex reports Ask for approval and Approve for me under its workspace profile.
_CODEX_REPORTED_PROFILE_SANDBOXES = {**_CODEX_PROFILE_SANDBOXES, ":workspace": "workspace-write"}


def _codex_permission_settings(
    launch_args: Sequence[str], profile_sandboxes: Mapping[str, str] = _CODEX_PROFILE_SANDBOXES
) -> dict[str, Any] | None:
    """The approval and sandbox settings Codex resumes with for *launch_args*.

    :param launch_args: Codex launch args, e.g. ``["-a", "never", "-s", "danger-full-access"]``.
    :param profile_sandboxes: The permission profiles to read, as the sandbox each selects.
    :returns: The settings, e.g. ``{"approvalPolicy": "never", "sandbox": "danger-full-access"}``,
        or ``None`` when another permission profile or a config value takes part.
    """
    from omnigent.harnesses.codex_native.app_server import _codex_resume_permission_params

    try:
        settings = dict(_codex_resume_permission_params(launch_args))
    except ValueError:
        return None
    if "config" in settings:
        return None
    profile = settings.pop("permissions", None)
    if profile is not None:
        if profile not in profile_sandboxes:
            return None
        settings.setdefault("sandbox", profile_sandboxes[profile])
    if settings.get("approvalPolicy") == "never":
        # Nothing asks for approval, so no reviewer takes part.
        settings.pop("approvalsReviewer", None)
    return settings


def _launch_permission_mode(session: Conversation, harness: str) -> str | None:
    """The mode *session*'s launch settings select, which only its owner or runner set.

    :param session: A session running *harness*.
    :param harness: Its canonical harness, e.g. ``"codex-native"``.
    :returns: A mode of :data:`PERMISSION_LAUNCH_ARGS` for *harness*, or ``None``
        when the settings select none of them exactly. Harnesses other than
        Claude Code and Codex match a preset's args among the options.
    """
    options = _launch_options(session)
    modes = PERMISSION_LAUNCH_ARGS.get(harness, {})
    if harness == "genie":
        from omnigent.native.permission_modes import genie_permission_mode_from_launch_args

        return genie_permission_mode_from_launch_args(options)
    if harness == "claude-native":
        from omnigent.harnesses.claude_native.bridge import claude_launch_permission_mode

        mode = claude_launch_permission_mode(options)
        return mode if mode in modes else None
    if harness == "codex-native":
        from omnigent.harnesses.codex_native.launch_args import codex_config_profile

        if session.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1":
            return "bypass"
        # A file profile can set more than any preset, so none stands in for it.
        try:
            if codex_config_profile(options) is not None:
                return None
        except ValueError:
            return None
        effective = _codex_permission_settings(options)
        if effective is None:
            return None
        return next(
            (
                mode
                for mode, args in modes.items()
                if args and _codex_permission_settings(args) == effective
            ),
            None,
        )
    return next(
        (mode for mode, args in modes.items() if args and launch_args_contain(options, args)),
        None,
    )


def _launch_options(session: Conversation) -> list[str]:
    """*session*'s launch args up to ``--``, after which everything is prompt text."""
    launch_args = list(session.terminal_launch_args or [])
    return launch_args[: launch_args.index("--")] if "--" in launch_args else launch_args


def codex_confirmed_permission_mode(session: Conversation) -> str | None:
    """The Codex preset *session* runs in, when its launch settings don't contradict it.

    The reported preset keeps its last value when Codex switches to settings that match
    none, such as a custom profile, while the launch args follow the switch. So it counts
    only when every setting the args name agrees with it, and a mode that skips approval
    comes only from the launch settings, as :func:`session_permission_mode` reads it.

    :param session: A Codex session, e.g. a sub-agent's parent.
    :returns: A mode of :data:`PERMISSION_LAUNCH_ARGS` for Codex, e.g. ``"approve-for-me"``,
        or ``None`` when it cannot be confirmed.
    """
    from omnigent.harnesses.codex_native.launch_args import codex_config_profile

    presets = PERMISSION_LAUNCH_ARGS["codex-native"]
    reported = session.labels.get(_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY)
    launched = _launch_permission_mode(session, "codex-native")
    if reported is None or not presets.get(reported):
        return launched
    if launched is not None or reported in APPROVAL_SKIPPING_PERMISSION_MODES:
        return reported if launched == reported else None
    options = _launch_options(session)
    try:
        if codex_config_profile(options) is not None:
            return None
    except ValueError:
        return None
    named = _codex_permission_settings(options, _CODEX_REPORTED_PROFILE_SANDBOXES)
    expected = _codex_permission_settings(presets[reported]) or {}
    if named is None or any(expected.get(key, value) != value for key, value in named.items()):
        return None
    return reported


def session_permission_mode(session: Conversation, harness: str) -> str | None:
    """The permission mode *session* runs in, in *harness*'s vocabulary, or ``None``.

    A reported mode that keeps approval wins, since launch args can lag a switch made
    while the session runs; any session can already ask for such a mode for a session
    it starts. A mode that skips approval comes only from the launch settings.

    :param session: A session running *harness*.
    :param harness: Its canonical harness, e.g. ``"codex-native"``.
    :returns: A mode of :data:`PERMISSION_LAUNCH_ARGS` for *harness*, e.g.
        ``"full-access"``, or ``None`` when it cannot be told.
    """
    reported = session.labels.get(_REPORTED_PERMISSION_MODE_LABEL_KEYS.get(harness, ""))
    # An unreadable Claude Code pane reports no mode, since its saved args may not be what runs.
    if harness == "claude-native" and reported == "unknown":
        return None
    if (
        reported in PERMISSION_LAUNCH_ARGS.get(harness, {})
        and reported not in APPROVAL_SKIPPING_PERMISSION_MODES
    ):
        return reported
    return _launch_permission_mode(session, harness)


def source_permission_mode(source: Conversation) -> str | None:
    """Read a source's mode even when its child cannot inherit it, without loading its agent."""
    for key in _REPORTED_PERMISSION_MODE_LABEL_KEYS.values():
        if reported := source.labels.get(key):
            return reported
    if source.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1":
        return "bypass"
    if not source.terminal_launch_args:
        return None
    for harness in PERMISSION_LAUNCH_ARGS:
        if mode := _launch_permission_mode(source, harness):
            return mode
    from omnigent.harnesses.codex_native.launch_args import codex_config_profile

    # Partial or custom Codex settings, a file profile included, still represent an
    # explicit choice.
    try:
        if codex_config_profile(source.terminal_launch_args) is not None:
            return "custom"
    except ValueError:
        return "custom"
    return "custom" if _codex_permission_settings(source.terminal_launch_args) != {} else None


def session_asks_before_pi_changes(session: Conversation | None, harness: str | None) -> bool:
    """Whether *session* is a Pi session its owner or runner launched in ``ask`` mode.

    :param session: The session, freshly read, or ``None`` when there is none.
    :param harness: The harness it runs, e.g. ``"pi-native"``.
    :returns: Whether the server must ask before its Pi tools that aren't reads.
    """
    return (
        session is not None
        and canonicalize_harness(harness) == "pi-native"
        and _launch_permission_mode(session, "pi-native") == "ask"
    )


def started_by_an_agent(session: Conversation) -> bool:
    """Whether an agent or an automation, not a person, started *session*.

    :param session: A session, with its review-selection labels loaded.
    :returns: ``True`` for a child, or a session an automation or agent created.
    """
    return session.parent_conversation_id is not None or any(
        key in session.labels
        for key in (
            CREATED_BY_SESSION_LABEL_KEY,
            SCHEDULED_TASK_ORIGIN_LABEL_KEY,
            SCHEDULED_TASK_LAUNCH_LABEL_KEY,
        )
    )


# Labels that mark an automation's run, or a session it runs in, anywhere in a chain.
_AUTOMATION_MARKER_LABEL_KEYS: tuple[str, ...] = (
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_SOURCE_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
)

# Every label the watcher check reads from a session in the chain.
WATCH_CHAIN_LABEL_KEYS: tuple[str, ...] = (
    WRAPPER_LABEL_KEY,
    _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    *REVIEW_SELECTION_LABEL_KEYS,
    *_AUTOMATION_MARKER_LABEL_KEYS,
)

# Sessions a watcher's chain may hold, the worker included, before the check asks.
MAX_WATCH_APPROVAL_CHAIN_SESSIONS = 8


def _chain_member_harness(session: Conversation) -> str | None:
    """The harness a chain session runs, from its labels or override, without its agent."""
    wrapper = native_coding_agent_for_wrapper_label(session.labels.get(WRAPPER_LABEL_KEY))
    harness = wrapper.harness if wrapper is not None else session.harness_override
    return canonicalize_harness(harness)


def _confirmed_chain_mode(session: Conversation, harness: str) -> str | None:
    """*session*'s launch mode, or ``None`` when its editor-writable reported mode disagrees.

    A reported mode alone never confirms one, even for Codex, whose args may name none.
    """
    launched = _launch_permission_mode(session, harness)
    if harness == "cursor-native":
        from omnigent.harnesses.cursor_native.permissions import cursor_launch_args_enable_yolo

        # The runner auto-accepts whenever a yolo flag is present, even beside a preset.
        if cursor_launch_args_enable_yolo(_launch_options(session)):
            launched = "yolo"
    reported = session.labels.get(_REPORTED_PERMISSION_MODE_LABEL_KEYS.get(harness, ""))
    if launched is None or (reported is not None and reported != launched):
        return None
    return launched


def _chain_mode_concept(session: Conversation, harness: str) -> str | None:
    """The mode concept *session* runs, or ``None`` when it cannot be confirmed or denies.

    Only harnesses with named mode concepts qualify, so SDK and ACP sessions always ask.
    """
    concepts = PERMISSION_MODE_CONCEPTS.get(harness)
    if not concepts:
        return None
    mode = _confirmed_chain_mode(session, harness)
    if mode is None:
        return None
    concept = concepts.get(mode)
    # dontAsk is an approval-skipping mode that denies, so a chain holding it asks.
    return None if concept in (None, "deny") else concept


def _session_creator(session: Conversation) -> str | None:
    """The session that started *session*: its parent, or the session its label names.

    A workflow's worker is often a top-level session with only the label. Returns
    ``None`` for a session no session started, and ``""`` when the two records
    disagree or the label names no session id, so the chain cannot be traced.
    """
    parent = session.parent_conversation_id
    label = session.labels.get(CREATED_BY_SESSION_LABEL_KEY)
    if parent is None and label is None:
        return None
    if label is None:
        return parent
    created_by = parse_uuid(label)
    if created_by is None or (parent is not None and parse_uuid(parent) != created_by):
        return ""
    return parent or created_by


def _qualifying_chain(
    worker_id: str,
    worker_harness: str | None,
    conversation_store: ConversationStore,
    loaded_rows: Mapping[str, Conversation] | None = None,
) -> list[tuple[Conversation, str]] | None:
    """Walk up the worker's creators; return the chain, worker first, if it may skip the card.

    A session in *loaded_rows*, which the policy build read for this request with the watch
    labels, is used as loaded. Any other session is read by primary key here.
    """

    def chain_row(conversation_id: str) -> Conversation | None:
        if loaded_rows is not None and conversation_id in loaded_rows:
            return loaded_rows[conversation_id]
        return conversation_store.get_conversation(
            conversation_id, label_keys=WATCH_CHAIN_LABEL_KEYS
        )

    worker = chain_row(worker_id)
    if worker is None:
        return None
    chain: list[tuple[Conversation, str | None]] = [(worker, canonicalize_harness(worker_harness))]
    while (creator := _session_creator(chain[-1][0])) is not None:
        # The cap also stops a cycle of creator links.
        if not creator or len(chain) >= MAX_WATCH_APPROVAL_CHAIN_SESSIONS:
            return None
        parent = chain_row(creator)
        if parent is None:
            return None
        chain.append((parent, _chain_member_harness(parent)))
    root, root_harness = chain[-1]
    if started_by_an_agent(root) or root_harness is None:
        return None
    if scheduled_task_review(root, root_harness) == "ask":
        return None
    root_concept = _chain_mode_concept(root, root_harness)
    if root_concept is None:
        return None
    owners: set[str] = set()
    for member, harness in chain:
        if harness is None or any(key in member.labels for key in _AUTOMATION_MARKER_LABEL_KEYS):
            return None
        # A bounded scan that is cut short cannot prove who owns the session.
        bounded = conversation_store.get_session_owner_bounded(member.id)
        if not bounded.complete or bounded.user_id is None:
            return None
        owners.add(bounded.user_id)
        concept = _chain_mode_concept(member, harness)
        # Approval-skipping modes are full-access, so they pass only under a full-access root.
        if concept not in ("read-only", "manual", root_concept):
            return None
        # Genie's automatic reviewer never sees Omnigent's tools, so only its full-access
        # sessions can run in a chain.
        if harness == "genie" and concept != "full-access":
            return None
    if len(owners) != 1:
        return None
    return [(member, harness) for member, harness in chain if harness is not None]


def watcher_approval_skip_allowed(
    worker_id: str,
    worker_harness: str | None,
    conversation_store: ConversationStore,
    loaded_rows: Mapping[str, Conversation] | None = None,
) -> bool:
    """Whether a worker's ``sys_watch_set`` or ``sys_reminder_set`` may run without its card.

    Only a chain a person started, whose one owner runs every session in the root's own
    mode concept, ``manual`` or ``read-only``, qualifies. Any gap or read error answers
    ``False``, so the card stays.

    :param worker_id: The worker session, started by an agent.
    :param worker_harness: The harness the worker runs, from its spec, or ``None``.
    :param conversation_store: The store the chain is read from.
    :param loaded_rows: Sessions the policy build already read for this request, by id.
    :returns: Whether the watch or reminder skips the card.
    """
    try:
        chain = _qualifying_chain(worker_id, worker_harness, conversation_store, loaded_rows)
    except Exception:
        _logger.warning("Could not check the session chain for a watcher; asking", exc_info=True)
        return False
    return chain is not None


def worker_scheduled_task_review(
    worker_id: str,
    worker_harness: str | None,
    conversation_store: ConversationStore,
    loaded_rows: Mapping[str, Conversation] | None = None,
) -> Literal["ask", "check", "check_updates"]:
    """The review of a worker's scheduled-task creates and updates: the strictest in its chain.

    Each session's own launch settings choose its review, as for a session a person
    started. The worker gets ``"ask"`` unless its chain lets its watches skip the card and
    no session in it asks or runs Claude SDK, whose mode the server cannot confirm. While
    ``worker_task_chain_review`` is off it always gets ``"ask"``, without reading the chain.

    :param worker_id: The worker session, started by an agent.
    :param worker_harness: The harness the worker runs, from its spec, or ``None``.
    :param conversation_store: The store the chain is read from.
    :param loaded_rows: Sessions the policy build already read for this request, by id.
    :returns: The review to apply, as :func:`scheduled_task_review` names them.
    """
    if not worker_task_chain_review_enabled():
        return "ask"
    try:
        chain = _qualifying_chain(worker_id, worker_harness, conversation_store, loaded_rows)
    except Exception:
        _logger.warning(
            "Could not check the session chain for a task change; asking", exc_info=True
        )
        return "ask"
    if chain is None:
        return "ask"
    reviews = {_launch_review(member, harness) for member, harness in chain}
    if not reviews <= {"check", "check_updates"}:
        return "ask"
    return "check" if "check" in reviews else "check_updates"


def scheduled_task_review(
    session: Conversation, harness: str | None
) -> Literal["ask", "check", "check_updates", "check_sdk_mode"]:
    """Select the built-in review from the launch settings of a session a person started.

    Editor-writable labels may restore review after a mode switch, never waive it.
    A harness with no reviewer or a mode that denies requests without asking keeps
    the existing create and reminder exceptions, but still reviews updates. Pi in its
    ``ask`` mode asks a person, so it keeps the full review.
    """
    harness = canonicalize_harness(harness)
    if started_by_an_agent(session) or harness is None:
        return "ask"
    return _launch_review(session, harness)


def _launch_review(
    session: Conversation, harness: str
) -> Literal["ask", "check", "check_updates", "check_sdk_mode"]:
    """The review *session*'s own launch settings choose, whoever started it."""
    if harness == "claude-sdk":
        return "check_sdk_mode"
    mode = _launch_permission_mode(session, harness)
    if harness in _HARNESSES_WITHOUT_APPROVAL and mode is None:
        return "check"
    reported = session.labels.get(_REPORTED_PERMISSION_MODE_LABEL_KEYS.get(harness, ""))
    if mode is None or (reported is not None and reported != mode):
        return "ask"
    if harness == "claude-native":
        from omnigent.harnesses.claude_native.bridge import (  # noqa: FlagLocalImports
            claude_effective_permission_mode,
        )

        # The runner relaunches a saved mode that the owner's memory does not back at
        # default, so only the mode it actually runs in can waive review.
        relaunch_mode = claude_effective_permission_mode(
            session.terminal_launch_args,
            session.labels.get(_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY),
        )
        if relaunch_mode != mode:
            return "ask"
    if harness == "claude-native" and mode in CLAUDE_PREAPPROVED_MODES:
        return "check_updates"
    # Genie's reviewer never sees Omnigent's tools, so its automatic mode keeps the review.
    automatic = PERMISSION_MODE_CONCEPTS.get(harness, {}).get(mode) == "automatic"
    if mode not in APPROVAL_SKIPPING_PERMISSION_MODES and (not automatic or harness == "genie"):
        return "ask"
    # Other adapters recognize flags by presence, without parsing conflicts or option values.
    if mode == "dontAsk" or (
        harness not in _INHERITED_MODE_HARNESSES
        and session.terminal_launch_args != PERMISSION_LAUNCH_ARGS[harness][mode]
    ):
        return "check"
    return "check_updates"


def owned_project_continuation(
    caller_id: str,
    target_id: object,
    *,
    owner: str | None,
    project_id: object,
    agent_id: object,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    loaded_caller: Conversation | None = None,
) -> bool:
    """Check a peer continuation using stored ownership, filing and launch settings.

    A task with no permission override runs with the target's own permissions.
    A writable mode label can veto this path, but cannot establish a safe launch.
    """
    from omnigent.server.routes._sessions.helpers import _resolve_harness
    from omnigent.server.scheduled.fire import session_approval_skipping_mode
    from omnigent.server.session_orchestration import require_owned_session

    if not isinstance(target_id, str) or not owner or permissions is None:
        return False
    try:
        # Only MCP eligibility supplies a caller. Each write check starts with a fresh cache.
        cache: dict[str, Conversation | None] = {}
        if loaded_caller is not None:
            cache[loaded_caller.id] = loaded_caller
        source = require_owned_session(
            caller_id,
            owner,
            conversations,
            permissions,
            label_keys=_CONTINUATION_LABEL_KEYS,
            conversation_cache=cache,
        )
        target = require_owned_session(
            target_id,
            owner,
            conversations,
            permissions,
            label_keys=_CONTINUATION_LABEL_KEYS,
            conversation_cache=cache,
        )
    except OmnigentError:
        return False
    if (
        source.parent_conversation_id is not None
        or target.parent_conversation_id is not None
        or not source.project_id
        or target.project_id != source.project_id
        or project_id not in (None, source.project_id)
        or target.agent_id != agent_id
    ):
        return False
    harness = canonicalize_harness(_resolve_harness(target))
    # The exemption trusts the target to ask on its own; Pi asks only through this server.
    if (
        harness is None
        or harness in _HARNESSES_WITHOUT_APPROVAL
        or session_approval_skipping_mode(target, harness=harness) is not None
    ):
        return False
    mode = _launch_permission_mode(target, harness)
    reported = target.labels.get(_REPORTED_PERMISSION_MODE_LABEL_KEYS.get(harness, ""))
    return (
        mode is not None
        and (reported is None or reported == mode)
        and mode not in APPROVAL_SKIPPING_PERMISSION_MODES
        and (
            harness in _INHERITED_MODE_HARNESSES
            or target.terminal_launch_args == PERMISSION_LAUNCH_ARGS[harness][mode]
        )
    )


def owned_task_update_allowed(
    task: ScheduledTask,
    fields: dict[str, Any],
    caller: str,
    *,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    loaded_caller: Conversation | None = None,
) -> bool:
    """Use the task's saved continuation when the client sends only the changed fields."""
    from omnigent.policies.builtins.safety import routine_task_update

    mode = fields.get("session_mode") or task.session_mode
    target = fields.get("session_id", task.session_id) if mode == "continue" else None
    peer = target is not None and target != caller
    if peer and not owned_project_continuation(
        caller,
        target,
        owner=task.user_id,
        project_id=task.project_id,
        agent_id=task.agent_id,
        conversations=conversations,
        permissions=permissions,
        loaded_caller=loaded_caller,
    ):
        return False
    return routine_task_update(task, fields, caller, verified_peer=peer)


def creator_session_launch_options(
    creator: Conversation,
    *,
    harness: str | None,
    creator_harness: str | None,
    on_users_host: bool,
) -> tuple[list[str] | None, dict[str, str]] | None:
    """The creator's permission mode for a session that *creator* starts.

    A session another session starts can do without asking what its creator can.
    ``None`` keeps the new session's agent default: the harness isn't Claude Code,
    Codex or Genie, the two run different harnesses, the creator's mode cannot be told,
    or it skips approval and the new session runs Genie or runs where the user never
    chose that mode, such as a managed sandbox the creator doesn't run in.

    :param creator: The session that starts the new one.
    :param harness: The new session's harness, e.g. ``"codex-native"``.
    :param creator_harness: The creator's harness.
    :param on_users_host: Whether the new session runs on the creator's host, or moves
        from a host the creator's user connected onto another one they connected.
    :returns: Launch args and labels, as :func:`permission_mode_launch_options` returns.
    """
    harness = canonicalize_harness(harness) or harness
    if (
        harness is None
        or harness not in _INHERITED_MODE_HARNESSES
        or harness != (canonicalize_harness(creator_harness) or creator_harness)
    ):
        return None
    mode = session_permission_mode(creator, harness)
    if (
        mode is None
        and harness == "claude-native"
        and creator.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY) == "unknown"
    ):
        # An unreadable Claude Code pane inherits the approval-asking default, not the
        # agent default that could be more permissive.
        mode = "default"
    if mode is None or (mode in APPROVAL_SKIPPING_PERMISSION_MODES and not on_users_host):
        return None
    if harness == "genie" and mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        # An agent-created Genie session asks instead (see genie_agent_created_launch_args).
        return None
    return permission_mode_launch_options(harness, mode)


# Legacy fire session -> task id until its run row is written. In-process only, like
# legacy timers themselves (see ``_IN_FLIGHT_TASKS`` in ``fire.py``).
_UNRECORDED_LEGACY_RUN_SESSIONS: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


def note_unrecorded_legacy_run_session(conversation_id: str, scheduled_task_id: str) -> None:
    """Count *conversation_id* as *scheduled_task_id*'s run until its run row exists."""
    _UNRECORDED_LEGACY_RUN_SESSIONS[conversation_id] = scheduled_task_id


def forget_unrecorded_legacy_run_session(conversation_id: str) -> None:
    """Stop counting a legacy run session once its run row is written."""
    _UNRECORDED_LEGACY_RUN_SESSIONS.pop(conversation_id, None)


def _is_automation_run_session(
    scheduled_task_store: Any, task: Any, source_session_id: str | None
) -> bool:
    """Whether *source_session_id* is where *task* runs now, not a fork or a finished run.

    A continue task runs in its kept session. A new-session run's session counts
    from before its prompt is sent until its run ends: a claimed run is already
    ``starting`` then, and a legacy fire is noted until its run row exists.
    """
    if not source_session_id:
        return False
    if task.continues_session and task.session_id == source_session_id:
        return True
    if _UNRECORDED_LEGACY_RUN_SESSIONS.get(source_session_id) == task.id:
        return True
    return bool(scheduled_task_store.has_active_run(task.id, source_session_id))


async def automation_running_in(
    scheduled_task_store: Any,
    scheduled_task_id: str | None,
    *,
    source_session_id: str | None,
    user_id: str | None,
) -> ScheduledTask | None:
    """The automation whose run is *source_session_id*, for a session that run creates.

    ``None`` when the creator is not one of the automation's runs (a fork keeps the
    origin label but not the run), or the automation is deleted or another user's.
    """
    if scheduled_task_store is None or not scheduled_task_id:
        return None
    task = await asyncio.to_thread(scheduled_task_store.get, scheduled_task_id)
    # ``get`` still returns soft-deleted rows, and deleting a task doesn't stop its run.
    if task is None or task.state == "deleted":
        return None
    if (task.user_id or RESERVED_USER_LOCAL) != (user_id or RESERVED_USER_LOCAL):
        return None
    if not await asyncio.to_thread(
        _is_automation_run_session, scheduled_task_store, task, source_session_id
    ):
        return None
    return task


async def automation_session_launch_options(
    scheduled_task_store: Any,
    scheduled_task_id: str | None,
    *,
    source_session_id: str | None,
    user_id: str | None,
    harness: str | None,
) -> tuple[list[str] | None, dict[str, str]] | None:
    """The automation's permission mode for a session that one of its runs creates.

    ``None`` applies no automation mode: the creator is not one of the
    automation's runs (a fork keeps the origin label but not the run), the automation
    is deleted, has no mode or belongs to another user, or the new session's harness
    has no such mode.
    """
    if harness is None:
        return None
    task = await automation_running_in(
        scheduled_task_store,
        scheduled_task_id,
        source_session_id=source_session_id,
        user_id=user_id,
    )
    if task is None or task.permission_mode is None:
        return None
    harness = canonicalize_harness(harness) or harness
    options = permission_mode_launch_options(harness, task.permission_mode)
    if options is None:
        _logger.info(
            "Automation %s permission mode %r does not apply to harness %r; "
            "the new session uses its agent default",
            task.id,
            task.permission_mode,
            harness,
        )
    return options


async def scheduled_agent_default_permission_mode(agent: Any, agent_cache: Any) -> str | None:
    """The mode a run with no task override launches with, or ``None`` for the harness default.

    Native harnesses start in their CLI's own default. SDK harnesses take
    ``executor.config.permission_mode`` from the spec; without one they run in
    ``auto``. ``None`` also when the agent cannot be loaded.
    """
    harness, executor = await _scheduled_agent_executor(agent, agent_cache)
    if harness is None or executor is None or is_native_harness(harness):
        return None
    configured = executor.config.get("permission_mode")
    return None if configured is None else str(configured)


async def inherited_approval_skipping_problem(agent: Any, agent_cache: Any) -> str | None:
    """Why a task without a permission mode may not run in its agent's default, or ``None``.

    An explicit task mode is shown in the automation's settings and its approval
    prompt; a mode inherited from the agent spec is not, so it may not skip approval.
    """
    mode = await scheduled_agent_default_permission_mode(agent, agent_cache)
    if mode not in APPROVAL_SKIPPING_PERMISSION_MODES:
        return None
    return INHERITED_APPROVAL_SKIPPING_MESSAGE.format(mode=mode)


async def validate_scheduled_permission_support(
    *,
    permission_mode: str | None,
    agent: Any,
    agent_cache: Any,
    continues_session: bool = False,
    one_time_session: Conversation | None = None,
    source: Conversation | None = None,
) -> str | None:
    """Reject modes belonging to a different harness, or an inherited approval-skipping mode.

    :param continues_session: Whether the task continues a session. Without a mode of its
        own, the task wakes that session in the session's mode, so nothing is inherited.
    :param one_time_session: A session that fire must wake and cannot replace.
    """
    if permission_mode is None:
        if continues_session:
            return None
        problem = await inherited_approval_skipping_problem(agent, agent_cache)
        if problem is not None:
            raise OmnigentError(problem, code=ErrorCode.INVALID_INPUT)
        if source is None:
            return None
    if one_time_session is not None:
        from omnigent.server.routes._sessions.helpers import _resolve_harness

        harness = await asyncio.to_thread(
            _resolve_harness, one_time_session, agent=agent, agent_cache=agent_cache
        )
    else:
        harness = await scheduled_agent_harness(agent, agent_cache)
    if source is not None:
        await role_source_launch_options(
            source, agent, permission_mode, agent_cache, harness_override=harness
        )
    if permission_mode is None:
        return harness
    if harness is None:
        raise OmnigentError(
            "Cannot resolve the agent's harness to validate permission_mode; try again later",
            code=ErrorCode.INVALID_INPUT,
        )
    if permission_mode not in PERMISSION_LAUNCH_ARGS.get(harness, {}):
        raise OmnigentError(
            f"permission_mode {permission_mode!r} is not supported for {harness!r}. "
            f"{_permission_mode_choices(harness)}",
            code=ErrorCode.INVALID_INPUT,
        )
    return harness
